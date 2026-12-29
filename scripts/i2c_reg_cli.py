#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Clean, chip-agnostic, self-contained USB-I2C DUT register CLI & Python client.

Uses the bundled ``i2c_driver.py`` + ``drivers/BES_USBIO_I2C_X64.dll`` &
``drivers/CH341DLLA64.dll`` (stdlib-only, zero external pip or repo
dependencies) with JSON-first stdout output (``{"ok": true, ...}`` or
``{"ok": false, "error": "..."}``) and stderr-only diagnostic logging.

Contains zero chip-specific register maps or device addresses; higher-level
chip debug skills should call this CLI or import ``I2CRegClient``.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from i2c_driver import (  # noqa: E402
    BUNDLED_DRIVER_INSTALLER,
    I2CDeviceError,
    I2CError,
    I2CSpeedMode,
    I2CWidthFlag,
    SKILL_ROOT,
    USBI2CDriver,
    WIDTH_8X8,
    driver_install_hints,
    run_environment_doctor,
)

logger = logging.getLogger("i2c_reg")


# ---------------------------------------------------------------------------
# Width & Speed Specifications (chip-agnostic)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class WidthSpec:
    """Normalized I2C register address / data width descriptor."""

    name: str          # Canonical label: "8x8", "8", "10", "32"
    label: str         # Human label: "8R/8D", "8R/16D", "16R/16D", "32R/32D"
    reg_bits: int      # Register address bit width (for formatting/masking)
    data_bits: int     # Data bit width (8, 16, or 32)
    default_step: int  # Default address step for range dumps
    driver_flag: int   # 88 (WIDTH_8X8), 0 (BIT_8), 1 (BIT_10), 2 (BIT_32)

    @property
    def data_mask(self) -> int:
        return (1 << self.data_bits) - 1

    @property
    def reg_mask(self) -> int:
        return (1 << self.reg_bits) - 1

    @property
    def reg_hex_digits(self) -> int:
        return max(2, (self.reg_bits + 3) // 4)

    @property
    def data_hex_digits(self) -> int:
        return max(2, (self.data_bits + 3) // 4)


WIDTH_SPECS: dict[str, WidthSpec] = {
    "8x8": WidthSpec("8x8", "8R/8D", 8, 8, 1, 88),
    "8": WidthSpec("8", "8R/16D", 8, 16, 1, 0),
    "10": WidthSpec("10", "16R/16D", 16, 16, 1, 1),
    "32": WidthSpec("32", "32R/32D", 32, 32, 4, 2),
}

_WIDTH_ALIASES: dict[str, str] = {
    "8x8": "8x8",
    "8r8d": "8x8",
    "8r/8d": "8x8",
    "88": "8x8",
    "width_8x8": "8x8",
    "8": "8",
    "bit_8": "8",
    "8r16d": "8",
    "8r/16d": "8",
    "10": "10",
    "16": "10",
    "bit_10": "10",
    "10r16d": "10",
    "10r/16d": "10",
    "16r16d": "10",
    "16r/16d": "10",
    "32": "32",
    "bit_32": "32",
    "32r32d": "32",
    "32r/32d": "32",
}

SPEED_SPECS: dict[str, tuple[int, str]] = {
    "20k": (0, "20 kHz"),
    "100k": (1, "100 kHz"),
    "400k": (2, "400 kHz"),
    "750k": (3, "750 kHz"),
}

_SPEED_ALIASES: dict[str, str] = {
    "0": "20k",
    "20": "20k",
    "20k": "20k",
    "20khz": "20k",
    "speed_20k": "20k",
    "1": "100k",
    "100": "100k",
    "100k": "100k",
    "100khz": "100k",
    "speed_100k": "100k",
    "2": "400k",
    "400": "400k",
    "400k": "400k",
    "400khz": "400k",
    "speed_400k": "400k",
    "3": "750k",
    "750": "750k",
    "750k": "750k",
    "750khz": "750k",
    "speed_750k": "750k",
}

_BITS_RANGE_RE = re.compile(r"^\s*(\d+)\s*(?::\s*(\d+)\s*)?$")


# ---------------------------------------------------------------------------
# Parsing & Formatting Helpers
# ---------------------------------------------------------------------------

def parse_int(text: str | int, *, name: str = "value") -> int:
    """Parse hex (0x...), binary (0b...), octal (0o...), or decimal int."""
    if isinstance(text, int) and not isinstance(text, bool):
        return text
    raw = str(text).strip()
    if not raw:
        raise ValueError(f"Empty integer for {name}")
    try:
        return int(raw, 0)
    except ValueError as exc:
        raise ValueError(f"Invalid integer for {name}: {text!r}") from exc


def parse_dev_addr(text: str | int) -> int:
    addr = parse_int(text, name="dev")
    if not 0 <= addr <= 0x7F:
        raise ValueError(f"7-bit I2C device address out of range (0x00..0x7F): {addr:#x}")
    return addr


def parse_width(value: str | int | WidthSpec) -> WidthSpec:
    if isinstance(value, WidthSpec):
        return value
    key = str(value).strip().lower()
    canonical = _WIDTH_ALIASES.get(key)
    if canonical is None:
        valid = ", ".join(sorted(WIDTH_SPECS.keys()))
        raise ValueError(f"Invalid width {value!r}; expected one of: {valid} (or 8R/8D, 8R/16D, 16R/16D, 32R/32D)")
    return WIDTH_SPECS[canonical]


def parse_speed(value: str | int) -> tuple[str, int, str]:
    key = str(value).strip().lower()
    canonical = _SPEED_ALIASES.get(key)
    if canonical is None:
        valid = ", ".join(SPEED_SPECS.keys())
        raise ValueError(f"Invalid speed {value!r}; expected one of: {valid}")
    code, label = SPEED_SPECS[canonical]
    return canonical, code, label


def parse_bits(spec: str | None, data_bits: int) -> tuple[int, int] | None:
    """Parse bitfield spec ``H:L`` or single bit ``B`` into ``(high, low)``."""
    if spec is None:
        return None
    m = _BITS_RANGE_RE.match(str(spec))
    if not m:
        raise ValueError(f"Invalid bitfield {spec!r}; expected 'H:L' (e.g. '7:4') or single bit 'B' (e.g. '3')")
    first = int(m.group(1))
    second = int(m.group(2)) if m.group(2) is not None else first
    high, low = (first, second) if first >= second else (second, first)
    if low < 0 or high >= data_bits:
        raise ValueError(
            f"Bitfield [{high}:{low}] out of range for {data_bits}-bit register (valid 0..{data_bits - 1})"
        )
    return high, low


def extract_bits(value: int, high: int, low: int) -> int:
    width = high - low + 1
    return (value >> low) & ((1 << width) - 1)


def replace_bits(orig: int, high: int, low: int, field_val: int, data_bits: int) -> int:
    width = high - low + 1
    field_mask = (1 << width) - 1
    if field_val < 0 or field_val > field_mask:
        raise ValueError(
            f"Bitfield value {field_val:#x} exceeds [{high}:{low}] ({width} bits, max {field_mask:#x})"
        )
    data_mask = (1 << data_bits) - 1
    return ((orig & ~(field_mask << low)) | ((field_val & field_mask) << low)) & data_mask


def fmt_hex(value: int, bits: int) -> str:
    digits = max(2, (bits + 3) // 4)
    mask = (1 << bits) - 1
    return f"0x{(int(value) & mask):0{digits}X}"


def fmt_bin(value: int, bits: int) -> str:
    mask = (1 << bits) - 1
    return format(int(value) & mask, f"0{bits}b")


def fmt_bin_grouped(value: int, bits: int) -> str:
    raw = fmt_bin(value, bits)
    return " ".join(raw[i:i + 4] for i in range(0, len(raw), 4))


def bit_positions(mask: int) -> list[int]:
    positions: list[int] = []
    idx = 0
    val = int(mask)
    while val > 0:
        if val & 1:
            positions.append(idx)
        val >>= 1
        idx += 1
    return positions


def is_suspicious_bus_value(value: int, data_bits: int) -> bool:
    """Return True if value is all-0 or all-1 (typical open/stuck I2C bus)."""
    mask = (1 << data_bits) - 1
    v = int(value) & mask
    return v == 0 or v == mask


def format_reg_record(
    dev: int,
    reg: int,
    value: int,
    width: WidthSpec,
    bits: tuple[int, int] | None = None,
) -> dict[str, Any]:
    val = int(value) & width.data_mask
    rec: dict[str, Any] = {
        "dev": f"0x{dev:02X}",
        "reg": fmt_hex(reg, width.reg_bits),
        "width": width.name,
        "width_label": width.label,
        "value": val,
        "hex": fmt_hex(val, width.data_bits),
        "dec": val,
        "bin": fmt_bin(val, width.data_bits),
        "bin_grouped": fmt_bin_grouped(val, width.data_bits),
    }
    if bits is not None:
        high, low = bits
        field_w = high - low + 1
        fval = extract_bits(val, high, low)
        rec["bits"] = {
            "spec": f"{high}:{low}" if high != low else str(low),
            "high": high,
            "low": low,
            "width": field_w,
            "value": fval,
            "hex": fmt_hex(fval, max(4, field_w)),
            "dec": fval,
            "bin": fmt_bin(fval, field_w),
        }
    return rec


# ---------------------------------------------------------------------------
# Mock Backend (hardware-free testing & dry-run workflows)
# ---------------------------------------------------------------------------

class MockI2CBackend:
    """In-memory I2C register bank with optional JSON file persistence.

    State JSON schema:
        {
          "0x17:10:0x0000": 6384,
          "0x11:32:0x40080000": "0x00501605"
        }
    Unmapped registers default to ``default_value`` (0xFFFF / 0xFFFFFFFF / 0xFF
    to mimic unpopulated I2C reads, or 0 if explicitly configured).
    """

    def __init__(self, state_path: str | Path | None = None, default_value: int | None = None):
        self._state_path = Path(state_path) if state_path else None
        self._default_value = default_value
        self._regs: dict[tuple[int, str, int], int] = {}
        if self._state_path and self._state_path.is_file():
            self._load_state(self._state_path)

    def _load_state(self, path: Path) -> None:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"Mock state file must be a JSON object: {path}")
        for key, raw_val in data.items():
            parts = str(key).split(":")
            if len(parts) != 3:
                raise ValueError(f"Invalid mock state key {key!r}; expected 'dev:width:reg'")
            dev = parse_dev_addr(parts[0])
            w = parse_width(parts[1])
            reg = parse_int(parts[2], name="reg")
            val = parse_int(raw_val, name=f"value[{key}]") & w.data_mask
            self._regs[(dev, w.name, reg)] = val

    def _save_state(self) -> None:
        if not self._state_path:
            return
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, str] = {}
        for (dev, wname, reg), val in sorted(self._regs.items()):
            w = WIDTH_SPECS[wname]
            k = f"0x{dev:02X}:{wname}:{fmt_hex(reg, w.reg_bits)}"
            payload[k] = fmt_hex(val, w.data_bits)
        self._state_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    def seed(self, dev: int, width: WidthSpec, reg: int, value: int) -> None:
        self._regs[(dev, width.name, reg)] = int(value) & width.data_mask

    def read(self, dev: int, reg: int, width: WidthSpec, *, raw_stream: bool = False) -> int:
        _ = raw_stream
        key = (dev, width.name, reg)
        if key in self._regs:
            return self._regs[key] & width.data_mask
        if self._default_value is not None:
            return self._default_value & width.data_mask
        return width.data_mask

    def write(
        self,
        dev: int,
        reg: int,
        value: int,
        width: WidthSpec,
        *,
        high_bit: int = -1,
        low_bit: int = -1,
        raw_stream: bool = False,
    ) -> None:
        _ = raw_stream
        if high_bit >= 0 or low_bit >= 0:
            if high_bit < 0 or low_bit < 0 or low_bit > high_bit or high_bit >= width.data_bits:
                raise ValueError(f"Invalid bit range [{high_bit}:{low_bit}] for {width.data_bits}-bit data")
            cur = self.read(dev, reg, width)
            new_val = replace_bits(cur, high_bit, low_bit, value, width.data_bits)
        else:
            if value < 0 or value > width.data_mask:
                raise ValueError(f"Value {value:#x} out of range for {width.data_bits}-bit data")
            new_val = int(value) & width.data_mask
        self._regs[(dev, width.name, reg)] = new_val
        self._save_state()

    def close(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Hardware Backend (self-contained i2c_driver.USBI2CDriver)
# ---------------------------------------------------------------------------

class HardwareI2CBackend:
    """Thin adapter around the bundled self-contained ``USBI2CDriver``."""

    def __init__(self, speed_code: int, dll_path: str | None = None, verbose_dll: bool = False):
        self._speed = I2CSpeedMode(speed_code)
        self._drv = USBI2CDriver(dll_path=dll_path, verbose=verbose_dll)

    @staticmethod
    def _to_driver_flag(width: WidthSpec) -> int | I2CWidthFlag:
        if width.name == "8x8":
            return WIDTH_8X8
        return I2CWidthFlag(width.driver_flag)

    def read(self, dev: int, reg: int, width: WidthSpec, *, raw_stream: bool = False) -> int:
        val = self._drv.read(self._speed, dev, reg, self._to_driver_flag(width), raw_stream=raw_stream)
        return int(val) & width.data_mask

    def write(
        self,
        dev: int,
        reg: int,
        value: int,
        width: WidthSpec,
        *,
        high_bit: int = -1,
        low_bit: int = -1,
        raw_stream: bool = False,
    ) -> None:
        self._drv.write(
            self._speed,
            dev,
            reg,
            value,
            self._to_driver_flag(width),
            high_bit=high_bit,
            low_bit=low_bit,
            raw_stream=raw_stream,
        )

    def close(self) -> None:
        self._drv.close()


# ---------------------------------------------------------------------------
# High-Level Chip-Agnostic Client (reused by CLI and higher-level skills)
# ---------------------------------------------------------------------------

class I2CRegClient:
    """High-level chip-agnostic I2C register access client."""

    def __init__(
        self,
        *,
        speed: str | int = "100k",
        mock: bool = False,
        mock_state: str | Path | None = None,
        mock_default: int | None = None,
        dll_path: str | None = None,
        verbose_dll: bool = False,
    ):
        self.speed_name, self.speed_code, self.speed_label = parse_speed(speed)
        self.mock = bool(mock)
        self._backend: MockI2CBackend | HardwareI2CBackend
        if self.mock:
            self._backend = MockI2CBackend(state_path=mock_state, default_value=mock_default)
        else:
            self._backend = HardwareI2CBackend(self.speed_code, dll_path=dll_path, verbose_dll=verbose_dll)

    @property
    def mock_backend(self) -> MockI2CBackend | None:
        return self._backend if isinstance(self._backend, MockI2CBackend) else None

    def close(self) -> None:
        self._backend.close()

    def __enter__(self) -> "I2CRegClient":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def read_reg(
        self,
        dev: int | str,
        reg: int | str,
        width: str | int | WidthSpec,
        *,
        bits: str | None = None,
        raw_stream: bool = False,
    ) -> dict[str, Any]:
        dev_i = parse_dev_addr(dev)
        w = parse_width(width)
        reg_i = parse_int(reg, name="reg")
        bit_range = parse_bits(bits, w.data_bits)
        val = self._backend.read(dev_i, reg_i, w, raw_stream=raw_stream)
        rec = format_reg_record(dev_i, reg_i, val, w, bit_range)
        rec["speed"] = self.speed_name
        rec["mock"] = self.mock
        return rec

    def write_reg(
        self,
        dev: int | str,
        reg: int | str,
        value: int | str,
        width: str | int | WidthSpec,
        *,
        bits: str | None = None,
        verify: bool = True,
        dry_run: bool = False,
        raw_stream: bool = False,
    ) -> dict[str, Any]:
        dev_i = parse_dev_addr(dev)
        w = parse_width(width)
        reg_i = parse_int(reg, name="reg")
        val_i = parse_int(value, name="value")
        bit_range = parse_bits(bits, w.data_bits)

        if bit_range is not None:
            high, low = bit_range
            field_w = high - low + 1
            field_max = (1 << field_w) - 1
            if val_i < 0 or val_i > field_max:
                raise ValueError(
                    f"Write value {val_i:#x} out of range for bitfield [{high}:{low}] (max {field_max:#x})"
                )
        else:
            if val_i < 0 or val_i > w.data_mask:
                raise ValueError(f"Write value {val_i:#x} out of range for {w.data_bits}-bit register")

        before_val: int | None = None
        if verify or dry_run or bit_range is not None:
            before_val = self._backend.read(dev_i, reg_i, w, raw_stream=raw_stream)

        if bit_range is not None:
            assert before_val is not None
            high, low = bit_range
            expected_after = replace_bits(before_val, high, low, val_i, w.data_bits)
        else:
            high, low = -1, -1
            expected_after = val_i & w.data_mask

        after_val: int | None = None
        verified: bool | None = None

        if not dry_run:
            self._backend.write(
                dev_i,
                reg_i,
                val_i,
                w,
                high_bit=high,
                low_bit=low,
                raw_stream=raw_stream,
            )
            if verify:
                after_val = self._backend.read(dev_i, reg_i, w, raw_stream=raw_stream)
                if bit_range is not None:
                    verified = extract_bits(after_val, high, low) == val_i
                else:
                    verified = after_val == expected_after

        result: dict[str, Any] = {
            "dev": f"0x{dev_i:02X}",
            "reg": fmt_hex(reg_i, w.reg_bits),
            "width": w.name,
            "width_label": w.label,
            "speed": self.speed_name,
            "mock": self.mock,
            "dry_run": dry_run,
            "written_value": val_i,
            "written_hex": fmt_hex(val_i, (high - low + 1) if bit_range else w.data_bits),
            "expected_after": fmt_hex(expected_after, w.data_bits),
        }
        if bit_range is not None:
            result["bits"] = f"{high}:{low}" if high != low else str(low)
        if before_val is not None:
            result["before"] = {
                "value": before_val,
                "hex": fmt_hex(before_val, w.data_bits),
                "bin_grouped": fmt_bin_grouped(before_val, w.data_bits),
            }
        if after_val is not None:
            xor_mask = (before_val ^ after_val) if before_val is not None else 0
            result["after"] = {
                "value": after_val,
                "hex": fmt_hex(after_val, w.data_bits),
                "bin_grouped": fmt_bin_grouped(after_val, w.data_bits),
            }
            result["verified"] = verified
            result["changed_bits"] = bit_positions(xor_mask)
        return result

    def read_many(
        self,
        dev: int | str,
        regs: list[int | str],
        width: str | int | WidthSpec,
        *,
        raw_stream: bool = False,
    ) -> dict[str, Any]:
        dev_i = parse_dev_addr(dev)
        w = parse_width(width)
        items: list[dict[str, Any]] = []
        for r in regs:
            reg_i = parse_int(r, name="reg")
            val = self._backend.read(dev_i, reg_i, w, raw_stream=raw_stream)
            items.append(format_reg_record(dev_i, reg_i, val, w))
        return {
            "dev": f"0x{dev_i:02X}",
            "width": w.name,
            "width_label": w.label,
            "speed": self.speed_name,
            "mock": self.mock,
            "count": len(items),
            "registers": items,
        }

    def dump_range(
        self,
        dev: int | str,
        start: int | str,
        width: str | int | WidthSpec,
        *,
        end: int | str | None = None,
        count: int | None = None,
        step: int | None = None,
        delay_ms: float = 0.0,
        save_path: str | Path | None = None,
        raw_stream: bool = False,
    ) -> dict[str, Any]:
        dev_i = parse_dev_addr(dev)
        w = parse_width(width)
        start_i = parse_int(start, name="start")
        step_i = w.default_step if step is None else int(step)
        if step_i <= 0:
            raise ValueError(f"step must be positive, got {step_i}")

        if end is not None and count is not None:
            raise ValueError("Specify either --end or --count, not both")
        if end is not None:
            end_i = parse_int(end, name="end")
            if end_i < start_i:
                raise ValueError(f"end ({end_i:#x}) must be >= start ({start_i:#x})")
            addrs = list(range(start_i, end_i + 1, step_i))
        elif count is not None:
            if count <= 0:
                raise ValueError(f"count must be positive, got {count}")
            addrs = [start_i + i * step_i for i in range(count)]
        else:
            addrs = [start_i + i * step_i for i in range(16)]

        if len(addrs) > 4096:
            raise ValueError(f"Refusing to dump {len(addrs)} registers at once (limit 4096)")

        items: list[dict[str, Any]] = []
        for idx, addr in enumerate(addrs):
            val = self._backend.read(dev_i, addr, w, raw_stream=raw_stream)
            items.append(
                {
                    "reg": fmt_hex(addr, w.reg_bits),
                    "reg_int": addr,
                    "value": val,
                    "hex": fmt_hex(val, w.data_bits),
                    "bin_grouped": fmt_bin_grouped(val, w.data_bits),
                }
            )
            if delay_ms > 0 and idx + 1 < len(addrs):
                time.sleep(delay_ms / 1000.0)

        payload: dict[str, Any] = {
            "schema": "i2c-reg-snapshot/v1",
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "dev": f"0x{dev_i:02X}",
            "width": w.name,
            "width_label": w.label,
            "speed": self.speed_name,
            "mock": self.mock,
            "start": fmt_hex(start_i, w.reg_bits),
            "end": fmt_hex(addrs[-1], w.reg_bits),
            "step": step_i,
            "count": len(items),
            "registers": items,
        }

        if save_path is not None:
            out = Path(save_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            payload["saved_to"] = str(out)
        return payload

    def poll_reg(
        self,
        dev: int | str,
        reg: int | str,
        width: str | int | WidthSpec,
        *,
        bits: str | None = None,
        interval_ms: float = 50.0,
        samples: int | None = None,
        timeout_ms: float | None = None,
        until_eq: int | str | None = None,
        until_neq: int | str | None = None,
        until_mask_set: int | str | None = None,
        until_mask_clr: int | str | None = None,
        raw_stream: bool = False,
    ) -> dict[str, Any]:
        dev_i = parse_dev_addr(dev)
        w = parse_width(width)
        reg_i = parse_int(reg, name="reg")
        bit_range = parse_bits(bits, w.data_bits)

        cond_eq = parse_int(until_eq, name="until_eq") if until_eq is not None else None
        cond_neq = parse_int(until_neq, name="until_neq") if until_neq is not None else None
        cond_mset = parse_int(until_mask_set, name="until_mask_set") if until_mask_set is not None else None
        cond_mclr = parse_int(until_mask_clr, name="until_mask_clr") if until_mask_clr is not None else None
        has_cond = any(c is not None for c in (cond_eq, cond_neq, cond_mset, cond_mclr))

        max_samples = samples if samples is not None else (None if timeout_ms is not None else 20)
        max_timeout_s = (timeout_ms / 1000.0) if timeout_ms is not None else (5.0 if has_cond and samples is None else None)

        def _matches(v: int) -> bool:
            if cond_eq is not None and v != cond_eq:
                return False
            if cond_neq is not None and v == cond_neq:
                return False
            if cond_mset is not None and (v & cond_mset) != cond_mset:
                return False
            if cond_mclr is not None and (v & cond_mclr) != 0:
                return False
            return has_cond

        t0 = time.perf_counter()
        vals: list[int] = []
        transitions: list[dict[str, Any]] = []
        or_bits = 0
        and_bits = (1 << ((bit_range[0] - bit_range[1] + 1) if bit_range else w.data_bits)) - 1
        matched = False
        last_v: int | None = None
        fmt_bits = (bit_range[0] - bit_range[1] + 1) if bit_range else w.data_bits

        while True:
            raw = self._backend.read(dev_i, reg_i, w, raw_stream=raw_stream)
            v = extract_bits(raw, bit_range[0], bit_range[1]) if bit_range else raw
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            vals.append(v)
            or_bits |= v
            and_bits &= v

            if last_v is None or v != last_v:
                transitions.append(
                    {
                        "sample_index": len(vals) - 1,
                        "t_ms": elapsed_ms,
                        "value": v,
                        "hex": fmt_hex(v, max(4, fmt_bits)),
                        "raw_hex": fmt_hex(raw, w.data_bits),
                    }
                )
                last_v = v

            if has_cond and _matches(v):
                matched = True
                break
            if max_samples is not None and len(vals) >= max_samples:
                break
            if max_timeout_s is not None and (time.perf_counter() - t0) >= max_timeout_s:
                break
            if interval_ms > 0:
                time.sleep(interval_ms / 1000.0)

        changing_mask = or_bits ^ and_bits
        return {
            "dev": f"0x{dev_i:02X}",
            "reg": fmt_hex(reg_i, w.reg_bits),
            "width": w.name,
            "bits": f"{bit_range[0]}:{bit_range[1]}" if bit_range else None,
            "speed": self.speed_name,
            "mock": self.mock,
            "condition_active": has_cond,
            "matched": matched if has_cond else None,
            "samples_collected": len(vals),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "first": {"value": vals[0], "hex": fmt_hex(vals[0], max(4, fmt_bits))},
            "last": {"value": vals[-1], "hex": fmt_hex(vals[-1], max(4, fmt_bits))},
            "min": min(vals),
            "max": max(vals),
            "distinct_count": len(set(vals)),
            "stable": len(set(vals)) == 1,
            "changing_bits_mask": fmt_hex(changing_mask, max(4, fmt_bits)),
            "changing_bits": bit_positions(changing_mask),
            "transitions": transitions,
        }

    def diff_snapshot(
        self,
        baseline_path: str | Path,
        *,
        target_path: str | Path | None = None,
        raw_stream: bool = False,
    ) -> dict[str, Any]:
        base_data = json.loads(Path(baseline_path).read_text(encoding="utf-8"))
        dev_i = parse_dev_addr(base_data["dev"])
        w = parse_width(base_data["width"])
        base_regs = base_data.get("registers", [])

        target_map: dict[int, int] = {}
        mode = "live"
        if target_path is not None:
            mode = "snapshot"
            tgt_data = json.loads(Path(target_path).read_text(encoding="utf-8"))
            for item in tgt_data.get("registers", []):
                r_int = parse_int(item.get("reg_int", item["reg"]), name="reg")
                target_map[r_int] = parse_int(item["value"], name="value") & w.data_mask
        else:
            for item in base_regs:
                r_int = parse_int(item.get("reg_int", item["reg"]), name="reg")
                target_map[r_int] = self._backend.read(dev_i, r_int, w, raw_stream=raw_stream)

        changes: list[dict[str, Any]] = []
        unchanged = 0
        for item in base_regs:
            r_int = parse_int(item.get("reg_int", item["reg"]), name="reg")
            before = parse_int(item["value"], name="value") & w.data_mask
            if r_int not in target_map:
                continue
            after = target_map[r_int]
            if before == after:
                unchanged += 1
                continue
            xor = before ^ after
            set_mask = (~before) & after & w.data_mask
            clr_mask = before & (~after) & w.data_mask
            changes.append(
                {
                    "reg": fmt_hex(r_int, w.reg_bits),
                    "before": fmt_hex(before, w.data_bits),
                    "after": fmt_hex(after, w.data_bits),
                    "xor": fmt_hex(xor, w.data_bits),
                    "set_bits": bit_positions(set_mask),
                    "cleared_bits": bit_positions(clr_mask),
                }
            )

        return {
            "mode": mode,
            "baseline": str(baseline_path),
            "target": str(target_path) if target_path else "live",
            "dev": f"0x{dev_i:02X}",
            "width": w.name,
            "speed": self.speed_name,
            "mock": self.mock,
            "total_compared": unchanged + len(changes),
            "unchanged_count": unchanged,
            "changed_count": len(changes),
            "changes": changes,
        }

    def probe_devs(
        self,
        devs: list[int | str],
        reg: int | str,
        width: str | int | WidthSpec,
        *,
        raw_stream: bool = False,
    ) -> dict[str, Any]:
        w = parse_width(width)
        reg_i = parse_int(reg, name="reg")
        results: list[dict[str, Any]] = []
        responsive: list[str] = []
        for d in devs:
            dev_i = parse_dev_addr(d)
            try:
                val = self._backend.read(dev_i, reg_i, w, raw_stream=raw_stream)
                suspicious = is_suspicious_bus_value(val, w.data_bits)
                entry = {
                    "dev": f"0x{dev_i:02X}",
                    "value": val,
                    "hex": fmt_hex(val, w.data_bits),
                    "valid_looking": not suspicious,
                    "error": None,
                }
                if not suspicious:
                    responsive.append(f"0x{dev_i:02X}")
            except Exception as exc:
                entry = {
                    "dev": f"0x{dev_i:02X}",
                    "value": None,
                    "hex": None,
                    "valid_looking": False,
                    "error": str(exc),
                }
            results.append(entry)
        return {
            "reg": fmt_hex(reg_i, w.reg_bits),
            "width": w.name,
            "speed": self.speed_name,
            "mock": self.mock,
            "probed_count": len(results),
            "responsive_devs": responsive,
            "results": results,
        }

    def exec_sequence(
        self,
        dev: int | str,
        width: str | int | WidthSpec,
        lines: list[str],
        *,
        dry_run: bool = False,
        verify: bool = True,
        raw_stream: bool = False,
    ) -> dict[str, Any]:
        """Execute a clean linear sequence of DSL lines:
        READ <reg> | WRITE <reg> <val> | WRITE_BITS <reg> <high> <low> <val> |
        DELAY <ms> | READ_RANGE <start> <end> [step]
        """
        dev_i = parse_dev_addr(dev)
        w = parse_width(width)
        trace: list[dict[str, Any]] = []

        for line_no, raw in enumerate(lines, start=1):
            text = raw.split("//", 1)[0].strip()
            if not text or text.startswith("#"):
                continue
            if text.startswith("- "):
                text = text[2:].strip()
            parts = text.split()
            if not parts:
                continue
            op = parts[0].upper()

            if op == "READ" and len(parts) >= 2:
                res = self.read_reg(dev_i, parts[1], w, raw_stream=raw_stream)
                trace.append({"line": line_no, "op": "READ", "reg": res["reg"], "hex": res["hex"], "value": res["value"]})
            elif op == "WRITE" and len(parts) >= 3:
                res = self.write_reg(dev_i, parts[1], parts[2], w, verify=verify, dry_run=dry_run, raw_stream=raw_stream)
                trace.append({"line": line_no, "op": "WRITE", **res})
            elif op == "WRITE_BITS" and len(parts) >= 5:
                high_s, low_s = parts[2], parts[3]
                res = self.write_reg(
                    dev_i,
                    parts[1],
                    parts[4],
                    w,
                    bits=f"{high_s}:{low_s}",
                    verify=verify,
                    dry_run=dry_run,
                    raw_stream=raw_stream,
                )
                trace.append({"line": line_no, "op": "WRITE_BITS", **res})
            elif op == "DELAY" and len(parts) >= 2:
                ms = float(parts[1])
                if not dry_run and ms > 0:
                    time.sleep(ms / 1000.0)
                trace.append({"line": line_no, "op": "DELAY", "ms": ms, "dry_run": dry_run})
            elif op == "READ_RANGE" and len(parts) >= 3:
                step_i = int(parts[3], 0) if len(parts) >= 4 else None
                res = self.dump_range(dev_i, parts[1], w, end=parts[2], step=step_i, raw_stream=raw_stream)
                trace.append(
                    {
                        "line": line_no,
                        "op": "READ_RANGE",
                        "start": res["start"],
                        "end": res["end"],
                        "count": res["count"],
                        "registers": res["registers"],
                    }
                )
            else:
                raise ValueError(f"Unsupported or malformed sequence command at line {line_no}: {raw!r}")

        return {
            "dev": f"0x{dev_i:02X}",
            "width": w.name,
            "speed": self.speed_name,
            "mock": self.mock,
            "dry_run": dry_run,
            "steps_executed": len(trace),
            "trace": trace,
        }


# ---------------------------------------------------------------------------
# CLI Wiring
# ---------------------------------------------------------------------------

def _configure_stderr_logging(verbose: bool) -> None:
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    level = logging.DEBUG if verbose else logging.WARNING
    root.setLevel(level)
    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter("[%(asctime)s] [%(name)s] [%(levelname)s] %(message)s", datefmt="%H:%M:%S"))
    root.addHandler(handler)


def _emit_json(payload: dict[str, Any], compact: bool = False) -> None:
    if compact:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    else:
        text = json.dumps(payload, ensure_ascii=False, indent=2)
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def _add_common_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--speed", default="100k", help="I2C clock speed: 20k | 100k (default) | 400k | 750k")
    p.add_argument("--dll", default=None, help="Optional explicit path to BES_USBIO_I2C_X64.dll")
    p.add_argument("--raw-stream", action="store_true", help="Use manual stream read_data/write_data API")
    p.add_argument("--mock", action="store_true", help="Dry-run against an in-memory mock I2C register bank")
    p.add_argument("--mock-state", default=None, help="JSON file to load/persist mock register values")
    p.add_argument("--compact", action="store_true", help="Emit single-line compact JSON")
    p.add_argument("--verbose", action="store_true", help="Enable verbose debug logs on stderr")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="i2c_reg_cli.py",
        description="Clean, chip-agnostic USB-I2C DUT register read/write/dump/poll/diff CLI (JSON stdout).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # read
    p_read = sub.add_parser("read", help="Read a single register (optionally extract a bitfield)")
    _add_common_flags(p_read)
    p_read.add_argument("--dev", required=True, help="7-bit I2C slave address (e.g. 0x17, 0x11, 0x50)")
    p_read.add_argument("--reg", required=True, help="Register address (e.g. 0x00, 0x40080000)")
    p_read.add_argument("--width", required=True, help="Width mode: 8x8 (8R/8D) | 8 (8R/16D) | 10 (16R/16D) | 32 (32R/32D)")
    p_read.add_argument("--bits", default=None, help="Optional bitfield slice 'H:L' or single bit 'B'")

    # write
    p_write = sub.add_parser("write", help="Write a full register or bitfield (RMW) with readback verification")
    _add_common_flags(p_write)
    p_write.add_argument("--dev", required=True, help="7-bit I2C slave address")
    p_write.add_argument("--reg", required=True, help="Register address")
    p_write.add_argument("--value", required=True, help="Value to write (hex 0x..., dec, or 0b...)")
    p_write.add_argument("--width", required=True, help="Width mode: 8x8 | 8 | 10 | 32")
    p_write.add_argument("--bits", default=None, help="Optional bitfield 'H:L' or 'B' for safe RMW write")
    p_write.add_argument("--no-verify", action="store_true", help="Skip post-write readback verification")
    p_write.add_argument("--dry-run", action="store_true", help="Read current register and preview write without writing")

    # read-many
    p_rm = sub.add_parser("read-many", help="Read a comma-separated list of registers")
    _add_common_flags(p_rm)
    p_rm.add_argument("--dev", required=True, help="7-bit I2C slave address")
    p_rm.add_argument("--regs", required=True, help="Comma-separated register addresses (e.g. 0x00,0x01,0x10)")
    p_rm.add_argument("--width", required=True, help="Width mode: 8x8 | 8 | 10 | 32")

    # dump
    p_dump = sub.add_parser("dump", help="Dump a contiguous range of registers (optionally save JSON snapshot)")
    _add_common_flags(p_dump)
    p_dump.add_argument("--dev", required=True, help="7-bit I2C slave address")
    p_dump.add_argument("--start", required=True, help="Start register address")
    p_dump.add_argument("--end", default=None, help="Inclusive end register address")
    p_dump.add_argument("--count", type=int, default=None, help="Number of registers to read (default 16)")
    p_dump.add_argument("--step", type=int, default=None, help="Address step (default: 4 for 32-bit, 1 otherwise)")
    p_dump.add_argument("--width", required=True, help="Width mode: 8x8 | 8 | 10 | 32")
    p_dump.add_argument("--delay-ms", type=float, default=0.0, help="Delay between consecutive reads in ms")
    p_dump.add_argument("--save", default=None, help="Optional path to save snapshot JSON (recommended: Results/...)")

    # poll
    p_poll = sub.add_parser("poll", help="Poll a register/bitfield for changes or wait until a condition matches")
    _add_common_flags(p_poll)
    p_poll.add_argument("--dev", required=True, help="7-bit I2C slave address")
    p_poll.add_argument("--reg", required=True, help="Register address")
    p_poll.add_argument("--width", required=True, help="Width mode: 8x8 | 8 | 10 | 32")
    p_poll.add_argument("--bits", default=None, help="Optional bitfield 'H:L' or 'B'")
    p_poll.add_argument("--interval-ms", type=float, default=50.0, help="Polling interval in ms (default 50)")
    p_poll.add_argument("--samples", type=int, default=None, help="Max sample count (default 20 if no timeout)")
    p_poll.add_argument("--timeout-ms", type=float, default=None, help="Max polling duration in ms")
    p_poll.add_argument("--until-eq", default=None, help="Stop when value == target")
    p_poll.add_argument("--until-neq", default=None, help="Stop when value != target")
    p_poll.add_argument("--until-mask-set", default=None, help="Stop when (value & mask) == mask")
    p_poll.add_argument("--until-mask-clr", default=None, help="Stop when (value & mask) == 0")

    # diff
    p_diff = sub.add_parser("diff", help="Compare live DUT registers or a second snapshot against a baseline snapshot")
    _add_common_flags(p_diff)
    p_diff.add_argument("--baseline", required=True, help="Baseline snapshot JSON produced by 'dump --save'")
    p_diff.add_argument("--target", default=None, help="Optional second snapshot JSON (omit to read live from DUT)")

    # probe
    p_probe = sub.add_parser("probe", help="Probe candidate 7-bit I2C addresses by reading a register")
    _add_common_flags(p_probe)
    p_probe.add_argument("--devs", default=None, help="Comma-separated 7-bit addresses (e.g. 0x11,0x17,0x27,0x31)")
    p_probe.add_argument("--start-dev", default=None, help="Range start 7-bit address (e.g. 0x08)")
    p_probe.add_argument("--end-dev", default=None, help="Range inclusive end 7-bit address (e.g. 0x77)")
    p_probe.add_argument("--reg", default="0x00", help="Register address to read per device (default 0x00)")
    p_probe.add_argument("--width", required=True, help="Width mode: 8x8 | 8 | 10 | 32")

    # exec
    p_exec = sub.add_parser("exec", help="Execute a sequence of READ/WRITE/WRITE_BITS/DELAY/READ_RANGE operations")
    _add_common_flags(p_exec)
    p_exec.add_argument("--dev", required=True, help="7-bit I2C slave address")
    p_exec.add_argument("--width", required=True, help="Width mode: 8x8 | 8 | 10 | 32")
    p_exec.add_argument("--script", default=None, help="Path to text DSL script file")
    p_exec.add_argument("--ops", nargs="*", default=None, help="Inline operations (e.g. 'READ 0x00' 'WRITE_BITS 0x01 3 0 0x5')")
    p_exec.add_argument("--no-verify", action="store_true", help="Skip post-write readback verification")
    p_exec.add_argument("--dry-run", action="store_true", help="Preview writes without modifying DUT registers")

    # doctor
    p_doc = sub.add_parser("doctor", help="Check 64-bit Python, bundled DLLs, and CH341 USB-I2C driver status")
    p_doc.add_argument("--dll", default=None, help="Optional explicit path to BES_USBIO_I2C_X64.dll")
    p_doc.add_argument("--mock", action="store_true", help="Skip live Windows USB device scan")
    p_doc.add_argument("--compact", action="store_true", help="Emit single-line compact JSON")
    p_doc.add_argument("--verbose", action="store_true", help="Enable verbose debug logs on stderr")

    return parser


def _dispatch(args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "doctor":
        return run_environment_doctor(dll_path=args.dll, skip_usb_scan=args.mock)

    with I2CRegClient(
        speed=args.speed,
        mock=args.mock,
        mock_state=args.mock_state,
        dll_path=args.dll,
    ) as client:
        cmd = args.command
        if cmd == "read":
            return client.read_reg(args.dev, args.reg, args.width, bits=args.bits, raw_stream=args.raw_stream)
        if cmd == "write":
            return client.write_reg(
                args.dev,
                args.reg,
                args.value,
                args.width,
                bits=args.bits,
                verify=not args.no_verify,
                dry_run=args.dry_run,
                raw_stream=args.raw_stream,
            )
        if cmd == "read-many":
            regs = [r.strip() for r in args.regs.split(",") if r.strip()]
            if not regs:
                raise ValueError("--regs must contain at least one register address")
            return client.read_many(args.dev, regs, args.width, raw_stream=args.raw_stream)
        if cmd == "dump":
            return client.dump_range(
                args.dev,
                args.start,
                args.width,
                end=args.end,
                count=args.count,
                step=args.step,
                delay_ms=args.delay_ms,
                save_path=args.save,
                raw_stream=args.raw_stream,
            )
        if cmd == "poll":
            return client.poll_reg(
                args.dev,
                args.reg,
                args.width,
                bits=args.bits,
                interval_ms=args.interval_ms,
                samples=args.samples,
                timeout_ms=args.timeout_ms,
                until_eq=args.until_eq,
                until_neq=args.until_neq,
                until_mask_set=args.until_mask_set,
                until_mask_clr=args.until_mask_clr,
                raw_stream=args.raw_stream,
            )
        if cmd == "diff":
            return client.diff_snapshot(args.baseline, target_path=args.target, raw_stream=args.raw_stream)
        if cmd == "probe":
            devs: list[int | str] = []
            if args.devs:
                devs = [d.strip() for d in args.devs.split(",") if d.strip()]
            elif args.start_dev is not None and args.end_dev is not None:
                s = parse_dev_addr(args.start_dev)
                e = parse_dev_addr(args.end_dev)
                if e < s:
                    raise ValueError("--end-dev must be >= --start-dev")
                devs = list(range(s, e + 1))
            else:
                raise ValueError("Provide either --devs or both --start-dev and --end-dev")
            return client.probe_devs(devs, args.reg, args.width, raw_stream=args.raw_stream)
        if cmd == "exec":
            lines: list[str] = []
            if args.script:
                lines.extend(Path(args.script).read_text(encoding="utf-8").splitlines())
            if args.ops:
                lines.extend(args.ops)
            if not lines:
                raise ValueError("Provide --script and/or --ops")
            return client.exec_sequence(
                args.dev,
                args.width,
                lines,
                dry_run=args.dry_run,
                verify=not args.no_verify,
                raw_stream=args.raw_stream,
            )
        raise ValueError(f"Unknown command: {cmd}")


def format_error_payload(exc: Exception) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": False,
        "error": str(exc),
        "error_type": type(exc).__name__,
    }
    if isinstance(exc, I2CError):
        payload["status"] = exc.status.name
        payload["driver_check_required"] = exc.driver_check_required
        if exc.driver_installer:
            payload["driver_installer"] = exc.driver_installer
        if exc.hints:
            payload["hints"] = exc.hints
    elif isinstance(exc, OSError):
        payload["driver_check_required"] = True
        if BUNDLED_DRIVER_INSTALLER.is_file():
            payload["driver_installer"] = str(BUNDLED_DRIVER_INSTALLER)
        payload["hints"] = driver_install_hints()
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_stderr_logging(args.verbose)
    try:
        data = _dispatch(args)
        _emit_json({"ok": True, **data}, compact=args.compact)
        return 0
    except Exception as exc:
        logger.debug("Command failed", exc_info=True)
        _emit_json(format_error_payload(exc), compact=args.compact)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
