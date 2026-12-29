#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-contained USB-I2C ctypes driver (CH341 / BES_USBIO_I2C_X64.dll).

Uses only Python's standard library so the `i2c-reg` skill works both inside
KK_Lab and completely standalone in any directory or repository.

DLL search order (all paths anchored relative to this file, independent of CWD):
  1. Explicit `dll_path` argument
  2. `I2C_REG_DLL` environment variable
  3. Bundled `<i2c-reg>/drivers/` (`BES_USBIO_I2C_X64.dll` + `CH341DLLA64.dll`)
  4. Optional fallback: ancestor `<repo>/lib/i2c/config/`
"""

from __future__ import annotations

import contextlib
import ctypes
import enum
import os
import struct
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, ClassVar


SKILL_ROOT = Path(__file__).resolve().parent.parent
BUNDLED_DRIVERS_DIR = SKILL_ROOT / "drivers"
BUNDLED_DRIVER_INSTALLER = BUNDLED_DRIVERS_DIR / "CH341_Driver.rar"

WIDTH_8X8 = 88


class I2CSpeedMode(enum.IntEnum):
    """I2C bus clock speed modes."""

    SPEED_20K = 0   # 20 kHz
    SPEED_100K = 1  # 100 kHz
    SPEED_400K = 2  # 400 kHz
    SPEED_750K = 3  # 750 kHz


class I2CWidthFlag(enum.IntEnum):
    """Native DLL address/data width flags."""

    BIT_8 = 0   # 8-bit reg addr, 16-bit data
    BIT_10 = 1  # 10/16-bit reg addr, 16-bit data
    BIT_32 = 2  # 32-bit reg addr, 32-bit data


class I2CStatus(enum.IntEnum):
    """Native DLL return status codes."""

    SUCCESS = 0
    ERROR_OPEN_DEVICE = -1
    ERROR_SET_STREAM = -2
    ERROR_STREAM_I2C = -3
    ERROR_WRITE_DATA = -4
    ERROR_INVALID_FLAG = -5
    ERROR_BUFFER_PREP = -6
    ERROR_PYTHON_EXCEPTION = -100


def driver_install_hints(installer_path: Path | None = None) -> list[str]:
    """Return actionable driver troubleshooting steps for new machines."""
    inst = installer_path or BUNDLED_DRIVER_INSTALLER
    inst_str = str(inst)
    return [
        "请确认 USB 转 IIC 适配器已插好，且已安装 CH341 USB-I2C 内核驱动（WCH CH341PAR 并口/EPP/I2C 驱动，非 CH341SER 串口驱动）。",
        f"首次使用请解压并安装本 Skill 自带驱动包：{inst_str}",
        "安装后请在 Windows 设备管理器确认出现 WCH CH341 EPP/I2C 设备（VID_1A86 & PID_5512），而非异常感叹号或仅串口模式（PID_5523）。",
        "请确认使用 64 位 Python（python -c \"import struct; print(struct.calcsize('P')*8)\" 应输出 64），且无其他上位机占用 CH341 设备。",
    ]


class I2CError(Exception):
    """Base USB-I2C error with optional structured driver diagnostic hints."""

    def __init__(
        self,
        status: I2CStatus,
        message: str = "",
        *,
        driver_check_required: bool = False,
        hints: list[str] | None = None,
    ):
        self.status = status
        self.message = message
        self.driver_check_required = driver_check_required
        self.hints = list(hints) if hints else []
        self.driver_installer = str(BUNDLED_DRIVER_INSTALLER) if BUNDLED_DRIVER_INSTALLER.is_file() else None
        full_msg = f"I2C Error: {status.name} ({status.value}). {message}".strip()
        super().__init__(full_msg)


class I2CDeviceError(I2CError):
    """Device open/configuration/driver failure."""


class I2COperationError(I2CError):
    """I2C bus transaction failure."""


class I2CParameterError(I2CError):
    """Invalid API parameter."""


class USBI2CDriver:
    """Thread-safe, self-contained ctypes wrapper around BES_USBIO_I2C_X64.dll."""

    _lock: ClassVar[threading.RLock] = threading.RLock()
    _DLL_NAMES: ClassVar[tuple[str, ...]] = ("BES_USBIO_I2C_X64.dll", "BES_USBIO_I2C.dll")

    @classmethod
    def candidate_dll_dirs(cls) -> list[Path]:
        dirs: list[Path] = []

        env_dll = os.environ.get("I2C_REG_DLL", "").strip()
        if env_dll:
            p = Path(env_dll).expanduser().resolve()
            dirs.append(p.parent if p.is_file() else p)

        # Primary self-contained bundled drivers directory
        dirs.append(BUNDLED_DRIVERS_DIR)

        # Optional PyInstaller frozen layout
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            dirs.append(Path(meipass) / "lib" / "i2c" / "config")

        # Fallback: ancestor KK_Lab repo lib/i2c/config
        for parent in SKILL_ROOT.parents:
            cand = parent / "lib" / "i2c" / "config"
            if cand.is_dir():
                dirs.append(cand)
                break

        unique: list[Path] = []
        seen: set[str] = set()
        for d in dirs:
            norm = str(d.resolve()) if d.exists() else str(d)
            if norm not in seen and d.is_dir():
                seen.add(norm)
                unique.append(d)
        return unique

    @classmethod
    def resolve_dll_path(cls, explicit_path: str | Path | None = None) -> Path | None:
        if explicit_path:
            p = Path(explicit_path).expanduser()
            if p.is_file():
                return p.resolve()
        env_dll = os.environ.get("I2C_REG_DLL", "").strip()
        if env_dll:
            p = Path(env_dll).expanduser()
            if p.is_file():
                return p.resolve()
        for d in cls.candidate_dll_dirs():
            for name in cls._DLL_NAMES:
                cand = d / name
                if cand.is_file():
                    return cand.resolve()
        return None

    @staticmethod
    @contextlib.contextmanager
    def _suppress_stdout():
        """Suppress C-layer stdout prints from DLL so JSON stdout stays clean."""
        devnull_fd = os.open(os.devnull, os.O_WRONLY)
        old_stdout_fd = os.dup(1)
        try:
            os.dup2(devnull_fd, 1)
            yield
        finally:
            os.dup2(old_stdout_fd, 1)
            os.close(old_stdout_fd)
            os.close(devnull_fd)

    def __init__(self, dll_path: str | Path | None = None, *, verbose: bool = False):
        self._verbose = verbose
        self._dll_dir_handles: list[Any] = []

        if os.name != "nt":
            raise I2CDeviceError(
                I2CStatus.ERROR_OPEN_DEVICE,
                f"USB-I2C DLL requires Windows (current OS: {os.name}). Use --mock for non-Windows dry-runs.",
                driver_check_required=True,
                hints=driver_install_hints(),
            )

        py_bits = struct.calcsize("P") * 8
        if py_bits != 64:
            raise I2CDeviceError(
                I2CStatus.ERROR_OPEN_DEVICE,
                f"BES_USBIO_I2C_X64.dll requires 64-bit Python, but running {py_bits}-bit Python.",
                driver_check_required=True,
                hints=driver_install_hints(),
            )

        resolved = self.resolve_dll_path(dll_path)
        if resolved is None:
            searched = ", ".join(str(d) for d in self.candidate_dll_dirs()) or "(none)"
            raise I2CDeviceError(
                I2CStatus.ERROR_OPEN_DEVICE,
                f"USB-I2C DLL not found ({', '.join(self._DLL_NAMES)}). Searched: {searched}",
                driver_check_required=True,
                hints=driver_install_hints(),
            )

        self.dll_path = resolved
        if hasattr(os, "add_dll_directory"):
            for d in [resolved.parent, *self.candidate_dll_dirs()]:
                if d.is_dir():
                    try:
                        self._dll_dir_handles.append(os.add_dll_directory(str(d)))
                    except OSError:
                        pass

        try:
            self._dll = ctypes.CDLL(str(resolved))
        except OSError as exc:
            raise I2CDeviceError(
                I2CStatus.ERROR_OPEN_DEVICE,
                f"Failed to load USB-I2C DLL ({resolved}): {exc}. "
                "Verify CH341DLLA64.dll is alongside BES_USBIO_I2C_X64.dll and CH341 driver is installed.",
                driver_check_required=True,
                hints=driver_install_hints(),
            ) from exc

        self._configure_prototypes()

    def _configure_prototypes(self) -> None:
        self._dll.BES_I2C_IO_Read.argtypes = [
            ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(ctypes.c_uint), ctypes.c_int,
        ]
        self._dll.BES_I2C_IO_Read.restype = ctypes.c_int

        self._dll.BES_I2C_IO_Write.argtypes = [
            ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ]
        self._dll.BES_I2C_IO_Write.restype = ctypes.c_int

        self._dll.BES_I2C_IO_ReadData.argtypes = [
            ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(ctypes.c_uint), ctypes.c_int,
        ]
        self._dll.BES_I2C_IO_ReadData.restype = ctypes.c_int

        self._dll.BES_I2C_IO_WriteData.argtypes = [
            ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ]
        self._dll.BES_I2C_IO_WriteData.restype = ctypes.c_int

    def _handle_status(self, status: int) -> None:
        if status == I2CStatus.SUCCESS:
            return
        try:
            st = I2CStatus(status)
        except ValueError:
            st = I2CStatus.ERROR_PYTHON_EXCEPTION

        if st in (I2CStatus.ERROR_OPEN_DEVICE, I2CStatus.ERROR_SET_STREAM):
            raise I2CDeviceError(
                st,
                "无法打开或初始化 USB 转 IIC 设备，请确认已连接 CH341 适配器且已安装驱动（drivers/CH341_Driver.rar）。",
                driver_check_required=True,
                hints=driver_install_hints(),
            )
        if st in (I2CStatus.ERROR_STREAM_I2C, I2CStatus.ERROR_WRITE_DATA, I2CStatus.ERROR_BUFFER_PREP):
            raise I2COperationError(
                st,
                "I2C 总线读写失败，请检查 DUT 供电、共地、SDA/SCL 接线与上拉、设备地址及驱动状态。",
                driver_check_required=False,
                hints=[
                    "确认 DUT 已上电且与 USB-I2C 适配器共地（GND），SDA/SCL 未反接且有上拉。",
                    "确认 7-bit 从机地址与位宽模式（8x8 / 8 / 10 / 32）正确；可尝试降速至 --speed 100k 或 20k。",
                    f"如适配器刚拔插或新机首次使用，请运行 doctor 检查并确认已安装 {BUNDLED_DRIVER_INSTALLER}。",
                ],
            )
        if st == I2CStatus.ERROR_INVALID_FLAG:
            raise I2CParameterError(st, "Invalid width flag passed to USB-I2C DLL.")
        raise I2CError(st, "Unexpected USB-I2C DLL error.")

    def read_raw(
        self,
        speed_mode: I2CSpeedMode,
        device_addr: int,
        reg_addr: int,
        width_flag: I2CWidthFlag,
        *,
        raw_stream: bool = False,
    ) -> int:
        out = ctypes.c_uint(0)
        fn = self._dll.BES_I2C_IO_ReadData if raw_stream else self._dll.BES_I2C_IO_Read
        with self._lock:
            ctx = contextlib.nullcontext() if self._verbose else self._suppress_stdout()
            with ctx:
                status = fn(
                    ctypes.c_uint(int(speed_mode)),
                    ctypes.c_uint(device_addr),
                    ctypes.c_uint(reg_addr),
                    ctypes.byref(out),
                    ctypes.c_int(int(width_flag)),
                )
            self._handle_status(status)
        return int(out.value)

    def write_raw(
        self,
        speed_mode: I2CSpeedMode,
        device_addr: int,
        reg_addr: int,
        write_data: int,
        width_flag: I2CWidthFlag,
        *,
        high_bit: int = -1,
        low_bit: int = -1,
        raw_stream: bool = False,
    ) -> None:
        fn = self._dll.BES_I2C_IO_WriteData if raw_stream else self._dll.BES_I2C_IO_Write
        with self._lock:
            ctx = contextlib.nullcontext() if self._verbose else self._suppress_stdout()
            with ctx:
                status = fn(
                    ctypes.c_uint(int(speed_mode)),
                    ctypes.c_uint(device_addr),
                    ctypes.c_uint(reg_addr),
                    ctypes.c_uint(write_data),
                    ctypes.c_int(int(width_flag)),
                    ctypes.c_int(high_bit),
                    ctypes.c_int(low_bit),
                )
            self._handle_status(status)

    def read(
        self,
        speed_mode: I2CSpeedMode,
        device_addr: int,
        reg_addr: int,
        width_flag: int | I2CWidthFlag,
        *,
        raw_stream: bool = False,
    ) -> int:
        if width_flag == WIDTH_8X8:
            val = self.read_raw(speed_mode, device_addr, reg_addr, I2CWidthFlag.BIT_8, raw_stream=raw_stream)
            return (val >> 8) & 0xFF
        return self.read_raw(speed_mode, device_addr, reg_addr, I2CWidthFlag(width_flag), raw_stream=raw_stream)

    def write(
        self,
        speed_mode: I2CSpeedMode,
        device_addr: int,
        reg_addr: int,
        write_data: int,
        width_flag: int | I2CWidthFlag,
        *,
        high_bit: int = -1,
        low_bit: int = -1,
        raw_stream: bool = False,
    ) -> None:
        if width_flag == WIDTH_8X8:
            if high_bit < 0 and low_bit < 0:
                cur_next = self.read(speed_mode, device_addr, reg_addr + 1, WIDTH_8X8, raw_stream=raw_stream)
                shifted = ((write_data & 0xFF) << 8) | (cur_next & 0xFF)
                self.write_raw(
                    speed_mode, device_addr, reg_addr, shifted, I2CWidthFlag.BIT_8,
                    high_bit=-1, low_bit=-1, raw_stream=raw_stream,
                )
            else:
                h_bit = high_bit + 8 if high_bit >= 0 else -1
                l_bit = low_bit + 8 if low_bit >= 0 else -1
                self.write_raw(
                    speed_mode, device_addr, reg_addr, write_data, I2CWidthFlag.BIT_8,
                    high_bit=h_bit, low_bit=l_bit, raw_stream=raw_stream,
                )
            return
        self.write_raw(
            speed_mode, device_addr, reg_addr, write_data, I2CWidthFlag(width_flag),
            high_bit=high_bit, low_bit=low_bit, raw_stream=raw_stream,
        )

    def close(self) -> None:
        for h in self._dll_dir_handles:
            try:
                h.close()
            except Exception:
                pass
        self._dll_dir_handles.clear()


def inspect_windows_ch341_devices() -> dict[str, Any]:
    """Query Windows PnP for WCH CH341 devices (VID_1A86 & PID_5512/5523)."""
    if os.name != "nt":
        return {"supported": False, "devices": [], "i2c_mode_found": False, "uart_mode_found": False}
    ps_cmd = (
        "Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | "
        "Where-Object { $_.InstanceId -match 'VID_1A86&PID_55(12|23)' } | "
        "Select-Object Status, Class, FriendlyName, InstanceId | ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5,
            check=False,
        )
        raw = proc.stdout.strip()
        if not raw:
            devices: list[dict[str, Any]] = []
        else:
            import json

            parsed = json.loads(raw)
            devices = parsed if isinstance(parsed, list) else [parsed]
    except Exception as exc:
        return {
            "supported": True,
            "query_error": str(exc),
            "devices": [],
            "i2c_mode_found": False,
            "uart_mode_found": False,
        }

    i2c_ok = any(
        "PID_5512" in str(d.get("InstanceId", "")).upper() and str(d.get("Status", "")).upper() == "OK"
        for d in devices
    )
    i2c_any = any("PID_5512" in str(d.get("InstanceId", "")).upper() for d in devices)
    uart_any = any("PID_5523" in str(d.get("InstanceId", "")).upper() for d in devices)
    return {
        "supported": True,
        "devices": devices,
        "i2c_mode_found": i2c_any,
        "i2c_driver_ok": i2c_ok,
        "uart_mode_found": uart_any,
    }


def run_environment_doctor(*, dll_path: str | Path | None = None, skip_usb_scan: bool = False) -> dict[str, Any]:
    """Check Python arch, bundled DLLs, DLL loadability, and CH341 USB driver state."""
    py_bits = struct.calcsize("P") * 8
    resolved_dll = USBI2CDriver.resolve_dll_path(dll_path)
    ch341_dll = (resolved_dll.parent / "CH341DLLA64.dll") if resolved_dll else (BUNDLED_DRIVERS_DIR / "CH341DLLA64.dll")
    installer_exists = BUNDLED_DRIVER_INSTALLER.is_file()

    dll_load_ok = False
    dll_load_error: str | None = None
    if os.name == "nt" and py_bits == 64 and resolved_dll is not None:
        try:
            drv = USBI2CDriver(dll_path=resolved_dll)
            drv.close()
            dll_load_ok = True
        except Exception as exc:
            dll_load_error = str(exc)

    usb_info = (
        {"supported": False, "skipped": True, "devices": [], "i2c_mode_found": False, "i2c_driver_ok": False}
        if skip_usb_scan
        else inspect_windows_ch341_devices()
    )

    issues: list[str] = []
    if os.name != "nt":
        issues.append(f"Current OS is {os.name}; CH341 USB-I2C DLL runs on Windows (use --mock elsewhere).")
    if py_bits != 64:
        issues.append(f"Python is {py_bits}-bit; 64-bit Python is required for BES_USBIO_I2C_X64.dll.")
    if resolved_dll is None:
        issues.append("BES_USBIO_I2C_X64.dll not found in drivers/ or fallback paths.")
    if not ch341_dll.is_file():
        issues.append(f"Companion CH341DLLA64.dll not found next to {resolved_dll or BUNDLED_DRIVERS_DIR}.")
    if resolved_dll is not None and not dll_load_ok and os.name == "nt" and py_bits == 64:
        issues.append(f"Failed to load DLL: {dll_load_error}")
    if not skip_usb_scan and usb_info.get("supported"):
        if usb_info.get("i2c_mode_found") and not usb_info.get("i2c_driver_ok"):
            issues.append("CH341 I2C/EPP device (PID_5512) detected, but Windows driver status is NOT OK. Install drivers/CH341_Driver.rar.")
        elif not usb_info.get("i2c_mode_found"):
            if usb_info.get("uart_mode_found"):
                issues.append(
                    "CH341 device detected in UART mode (PID_5523), not I2C/EPP mode (PID_5512). "
                    "Check adapter jumper/mode and install CH341PAR driver (drivers/CH341_Driver.rar)."
                )
            else:
                issues.append(
                    "No CH341 USB-I2C adapter (VID_1A86&PID_5512) detected. "
                    "Plug in the adapter and ensure CH341 driver (drivers/CH341_Driver.rar) is installed."
                )

    ready = (len(issues) == 0)
    return {
        "ready": ready,
        "skill_root": str(SKILL_ROOT),
        "python_executable": sys.executable,
        "python_bits": py_bits,
        "os": os.name,
        "dll_path": str(resolved_dll) if resolved_dll else None,
        "ch341_dll_present": ch341_dll.is_file(),
        "dll_load_ok": dll_load_ok,
        "dll_load_error": dll_load_error,
        "driver_installer": str(BUNDLED_DRIVER_INSTALLER) if installer_exists else None,
        "driver_installer_present": installer_exists,
        "usb_check": usb_info,
        "issues": issues,
        "hints": driver_install_hints() if not ready else [],
    }
