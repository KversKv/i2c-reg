# i2c-reg

A clean, **chip-agnostic**, self-contained AI Agent Skill, JSON-first CLI, and Python client for reading and writing arbitrary DUT registers over a **CH341 USB-I2C** bridge.

Zero external pip packages (pure Python standard library + bundled 64-bit Windows DLLs and USB driver installer). Designed both for direct generic I2C register debugging and as the low-level transport layer for chip-specific skills such as [bes-chip-debug](https://github.com/KversKv/bes-chip-debug).

---

## Features

- **Environment & Driver Doctor (`doctor`)**: Checks 64-bit Python, bundled DLL loading, and CH341 USB-I2C adapter connectivity with actionable diagnostics.
- **Flexible Register Widths**: `8x8` (`8R/8D` with automatic `reg+1` preservation), `8` (`8R/16D`), `10` / `16` (`10/16R/16D`), and `32` (`32R/32D`), at `20k` / `100k` / `400k` / `750k` Hz.
- **Safe Bitfield RMW**: `write --bits H:L` performs automatic Read-Modify-Write with readback verification and supports `--dry-run`.
- **Full Debug Toolkit**: `read`, `write`, `read-many`, `dump` (with JSON snapshot saving), `diff` (live vs snapshot or A/B snapshot diff), `poll` (with `--until-eq` / `--timeout-ms`), `probe`, and `exec` (register script runner).
- **Built-in Mock (`--mock`)**: Dry-run any workflow with optional `--mock-state <file.json>` persistence.

---

## Installation

### 1. First-Time Windows Setup (64-bit Python 3.9+)

1. Extract [drivers/CH341_Driver.rar](./drivers/CH341_Driver.rar) and install the WCH **CH341PAR** (EPP/I2C/SPI) driver (`VID_1A86` / `PID_5512`).
2. Clone the repository (no pip dependencies required):
   ```bash
   git clone https://github.com/KversKv/i2c-reg.git
   cd i2c-reg
   python scripts/i2c_reg_cli.py doctor
   ```

### 2. Use as an AI Agent Skill

```bash
git clone https://github.com/KversKv/i2c-reg.git .agents/skills/i2c-reg
```

---

## Quick Start (CLI)

Every command prints UTF-8 JSON to `stdout` (pass `--mock` to test without hardware):

```bash
# Environment & USB-I2C adapter check
python scripts/i2c_reg_cli.py doctor

# Read full register or bitfield slice
python scripts/i2c_reg_cli.py read --dev 0x17 --reg 0x0000 --width 10
python scripts/i2c_reg_cli.py read --dev 0x17 --reg 0x0000 --width 10 --bits 15:4

# Dry-run & commit safe bitfield RMW write (with readback verification)
python scripts/i2c_reg_cli.py write --dev 0x17 --reg 0x0010 --value 0x1 --bits 5:5 --width 10 --dry-run
python scripts/i2c_reg_cli.py write --dev 0x17 --reg 0x0010 --value 0x1 --bits 5:5 --width 10

# Snapshot dump, live diff, and polling
python scripts/i2c_reg_cli.py dump --dev 0x17 --start 0x0000 --count 32 --width 10 --save Results/before.json
python scripts/i2c_reg_cli.py diff --baseline Results/before.json
python scripts/i2c_reg_cli.py poll --dev 0x17 --reg 0x0010 --width 10 --samples 20 --interval-ms 25
```

See [SKILL.md](./SKILL.md) and [references/protocol_and_widths.md](./references/protocol_and_widths.md) for full documentation.

---

## License & Third-Party Binaries

- Source code and documentation in this repository are licensed under the [MIT License](./LICENSE) (c) 2026 KversKv.
- Bundled third-party binaries (`drivers/CH341DLLA64.dll`, `drivers/CH341_Driver.rar` by WCH; `drivers/BES_USBIO_I2C_X64.dll` by Bestechnic) remain the property of their respective copyright holders and are included for hardware interoperability.
