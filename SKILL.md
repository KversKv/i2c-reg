---
name: i2c-reg
description: >-
  Clean, chip-agnostic, self-contained USB-I2C DUT register access skill for
  hardware/firmware debugging: environment/driver doctor, read, bitfield-slice,
  write (with RMW and readback verification), batch-read, range-dump with JSON
  snapshots, live register polling, snapshot diffing, address probing, and
  register sequence execution via bundled 64-bit CH341 / BES_USBIO_I2C_X64.dll
  and CH341_Driver.rar.
  Triggers: I2C, IIC, register read, register write, reg dump, bitfield RMW,
  register diff, register poll, CH341驱动, 读寄存器, 写寄存器, 寄存器调试, I2C读写.
metadata:
  author: KversK
---

# I2C Register Access Skill (`i2c-reg`)

Clean, **chip-agnostic**, **fully self-contained** CLI and Python client for reading and writing arbitrary DUT registers over a CH341 USB-I2C bridge.

The skill directory bundles its own pure-stdlib ctypes driver (`scripts/i2c_driver.py`), 64-bit DLLs (`drivers/BES_USBIO_I2C_X64.dll` + `drivers/CH341DLLA64.dll`), and the Windows USB driver installer (`drivers/CH341_Driver.rar`). It runs standalone in **any** repository/working directory with **zero external pip packages**.

This skill contains **zero chip-specific register maps or addresses** — it is the clean low-level transport layer designed both for direct generic I2C register debugging and to be called by chip-specific skills (such as `bes-chip-debug`).

## First-Time Machine Setup & Driver Check

1. **64-bit Python on Windows** (never `pythonw.exe`, never 32-bit Python).
2. **Install CH341 USB-I2C Driver (first time on a new PC)**: Extract [drivers/CH341_Driver.rar](drivers/CH341_Driver.rar) and install the WCH **CH341PAR** (EPP/I2C/SPI) driver (not UART `CH341SER`). After plugging in the adapter, Device Manager should show a WCH CH341 EPP/I2C device (`VID_1A86` / `PID_5512`).
3. **Run environment self-check**:
   ```powershell
   & $PY $CLI doctor
   ```
4. **Mandatory error handling for AI**: Whenever any command returns `ok: false` with `driver_check_required: true` (e.g. `ERROR_OPEN_DEVICE`, `ERROR_SET_STREAM`, or DLL load failure), **immediately inform the user to verify that the CH341 USB-I2C driver is installed** and point them to `drivers/CH341_Driver.rar` (returned in `driver_installer` and `hints`).

## Invocation & Path Resolution

Resolve the CLI path relative to wherever this skill is installed (works from **any** working directory):

```powershell
$PY  = "python"
$CLI = "scripts/i2c_reg_cli.py"
```

- Every subcommand emits machine-parseable UTF-8 JSON (`{"ok": true, ...}` or `{"ok": false, "error": "..."}`) to `stdout`; diagnostic logs go strictly to `stderr`.
- DLL lookup order (anchored to `i2c-reg/`, independent of CWD): `--dll` → `I2C_REG_DLL` env var → bundled `drivers/`.
- Pass `--mock` (optionally with `--mock-state <file.json>`) on any command to dry-run without hardware attached.
- All numeric flags (`--dev`, `--reg`, `--value`, `--start`, `--end`) accept hex (`0x...`), decimal, or binary (`0b...`).

## Width Modes & Speed Modes

| `--width` | Aliases | Reg Addr Width | Data Width | Default Dump Step | Notes |
|---|---|---|---|---|---|
| `8x8` | `8r8d`, `8R/8D` | 8-bit | 8-bit | `1` | Underlying 8R/16D; driver auto-protects `reg+1` on full writes |
| `8` | `8r16d`, `8R/16D` | 8-bit | 16-bit | `1` | Native DLL `BIT_8` |
| `10` | `16`, `16r16d`, `16R/16D` | 10/16-bit | 16-bit | `1` | Native DLL `BIT_10` |
| `32` | `32r32d`, `32R/32D` | 32-bit | 32-bit | `4` | Native DLL `BIT_32` |

`--speed`: `20k` | `100k` (default) | `400k` | `750k`.

## Hardware Safety Rules (Mandatory)

1. **Check driver/environment first on a new PC**: Run `doctor` before blaming DUT hardware.
2. **Read before write**: Always inspect the current register value before modifying it, and prefer `--bits H:L` (Read-Modify-Write) over full-register writes so unrelated bits are never clobbered.
3. **Dry-run risky writes**: Use `--dry-run` on `write` or `exec` first to inspect `before` and `expected_after` without touching the DUT.
4. **Never touch OTP / eFuse registers blindly**: Confirm with the user before writing any irreversible or power-critical register.
5. **Snapshot before multi-register experiments**: Run `dump --save Results/<name>.json` before modifying a block so you can `diff` and roll back. Keep saved JSON snapshots inside `Results/` (never commit temporary dumps into git-tracked paths).
6. **Never bypass `WIDTH_8X8`**: For 8-bit-address / 8-bit-data devices, always use `--width 8x8` (never raw `--width 8`), because raw 8R/16D writes overwrite `reg+1`.

## Quick Command Reference

1. **Check Python, bundled DLLs, and CH341 USB driver**:
   ```powershell
   & $PY $CLI doctor
   ```
2. **Read a register or bitfield**:
   ```powershell
   & $PY $CLI read --dev 0x50 --reg 0x00 --width 8x8
   & $PY $CLI read --dev 0x17 --reg 0x0000 --width 10
   & $PY $CLI read --dev 0x17 --reg 0x0000 --width 10 --bits 15:4
   ```
3. **Write a full register or bitfield (with automatic readback verification)**:
   ```powershell
   & $PY $CLI write --dev 0x17 --reg 0x0010 --value 0x1 --bits 5:5 --width 10 --dry-run
   & $PY $CLI write --dev 0x17 --reg 0x0010 --value 0x1 --bits 5:5 --width 10
   & $PY $CLI write --dev 0x50 --reg 0x02 --value 0x3A --width 8x8
   ```
4. **Read multiple discrete registers**:
   ```powershell
   & $PY $CLI read-many --dev 0x17 --regs 0x00,0x01,0x03,0x05 --width 10
   ```
5. **Dump a register range & save snapshot**:
   ```powershell
   & $PY $CLI dump --dev 0x17 --start 0x0000 --count 32 --width 10 --save Results/i2c_before.json
   & $PY $CLI dump --dev 0x11 --start 0x40080000 --count 16 --width 32
   ```
6. **Diff live registers against a snapshot (or two snapshots)**:
   ```powershell
   & $PY $CLI diff --baseline Results/i2c_before.json
   & $PY $CLI diff --baseline Results/i2c_before.json --target Results/i2c_after.json
   ```
7. **Poll a register / bitfield (observe toggling bits or wait for a condition)**:
   ```powershell
   & $PY $CLI poll --dev 0x17 --reg 0x0010 --width 10 --samples 20 --interval-ms 25
   & $PY $CLI poll --dev 0x17 --reg 0x01AF --bits 11:8 --width 10 --until-eq 0x0 --timeout-ms 1000
   ```
8. **Probe candidate 7-bit I2C addresses**:
   ```powershell
   & $PY $CLI probe --devs 0x11,0x17,0x27,0x31 --reg 0x00 --width 10
   ```
9. **Execute a short register sequence**:
   ```powershell
   & $PY $CLI exec --dev 0x17 --width 10 --ops "READ 0x0000" "DELAY 10" "WRITE_BITS 0x0010 3 0 0x5" --dry-run
   & $PY $CLI exec --dev 0x17 --width 10 --script path/to/seq.txt
   ```

## Python Reuse (for Higher-Level Chip Skills)

Resolve sibling `i2c-reg/scripts` relative to `__file__` (or `I2C_REG_SKILL_DIR`) so callers remain CWD-independent:

```python
import os, sys
from pathlib import Path

i2c_scripts = Path(os.environ.get("I2C_REG_SKILL_DIR", Path(__file__).resolve().parents[2] / "i2c-reg")) / "scripts"
sys.path.insert(0, str(i2c_scripts))
from i2c_reg_cli import I2CRegClient

with I2CRegClient(speed="100k") as i2c:
    r = i2c.read_reg(0x17, 0x0000, "10")
    i2c.write_reg(0x17, 0x0010, 0x1, "10", bits="5:5")
```

## Bundled Files & References

- Bundled 64-bit DLLs: `drivers/BES_USBIO_I2C_X64.dll`, `drivers/CH341DLLA64.dll`
- Bundled Windows USB driver installer: [drivers/CH341_Driver.rar](drivers/CH341_Driver.rar)
- Detailed width semantics, DLL error codes, mock-state workflow, and troubleshooting: [references/protocol_and_widths.md](references/protocol_and_widths.md)
