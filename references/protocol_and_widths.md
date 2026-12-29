# I2C Register Protocol, Self-Contained Layout & Troubleshooting

## 1. Self-Contained Directory Layout

```text
i2c-reg/
├── SKILL.md
├── drivers/
│   ├── BES_USBIO_I2C_X64.dll     # 64-bit USB-I2C bridge DLL
│   ├── CH341DLLA64.dll           # 64-bit WCH CH341 companion DLL
│   └── CH341_Driver.rar          # Windows CH341 USB-I2C driver installer (first-time setup)
├── scripts/
│   ├── __init__.py
│   ├── i2c_driver.py             # Pure-stdlib ctypes driver + Windows PnP doctor
│   └── i2c_reg_cli.py            # JSON-first CLI + reusable I2CRegClient
└── references/
    └── protocol_and_widths.md    # This document
```

### DLL & Caller Path Resolution

- **DLL search priority** (all anchored relative to `scripts/i2c_driver.py`, independent of current working directory):
  1. Explicit `--dll <path>` argument
  2. `I2C_REG_DLL` environment variable
  3. Bundled `<i2c-reg>/drivers/` (`BES_USBIO_I2C_X64.dll` + `CH341DLLA64.dll`)
  4. Optional fallback: ancestor `<repo>/lib/i2c/config/`
- **Windows DLL dependency search**: `os.add_dll_directory(...)` is registered on `drivers/` before loading `BES_USBIO_I2C_X64.dll` so `CH341DLLA64.dll` resolves cleanly from any CWD.
- **Calling `i2c-reg` from another skill**: Place both skills under the same skills root (e.g. `.agents/skills/i2c-reg` and `.agents/skills/bes-chip-debug`) or set `I2C_REG_SKILL_DIR` to the `i2c-reg` folder path.
- **Stdout safety**: `USBI2CDriver` holds a class-level `RLock` and suppresses C-layer `stdout` via file-descriptor redirection (`verbose=False` default) so CLI JSON output is never corrupted.

## 2. Width Mode Details

| Mode (`--width`) | Driver Flag | Wire Format | Special Behavior |
|---|---|---|---|
| `8x8` | `WIDTH_8X8` (`88`) | 8-bit reg addr + 8-bit data | Uses DLL `BIT_8` (8R/16D) internally. Reads shift right by 8 (`(raw >> 8) & 0xFF`). Full writes read `reg+1` first and pack `((val << 8) | next_reg)` to prevent clobbering `reg+1`. Bitfield writes shift bit indices by `+8` for DLL-side RMW. |
| `8` | `I2CWidthFlag.BIT_8` (`0`) | 8-bit reg addr + 16-bit data | Direct DLL call. |
| `10` | `I2CWidthFlag.BIT_10` (`1`) | 10-bit (transmitted as 16-bit) reg addr + 16-bit data | Direct DLL call. |
| `32` | `I2CWidthFlag.BIT_32` (`2`) | 32-bit reg addr + 32-bit data | Direct DLL call; `dump` defaults to `--step 4`. |

### Standard Stream vs `--raw-stream`

- Default calls `BES_I2C_IO_Read` / `BES_I2C_IO_Write`.
- Passing `--raw-stream` routes to `BES_I2C_IO_ReadData` / `BES_I2C_IO_WriteData` (manual I2C command stream construction inside the DLL) if a target requires alternate framing.

## 3. DSL Syntax for `exec`

Lines in `--script` or `--ops` ignore `#` / `//` comments and optional leading `- ` list markers:

```text
READ <reg>
WRITE <reg> <value>
WRITE_BITS <reg> <high_bit> <low_bit> <value>
DELAY <milliseconds>
READ_RANGE <start_reg> <end_reg> [step]
```

## 4. Mock-State Testing Workflow

Use `--mock` with `--mock-state` to rehearse multi-step workflows without hardware:

```powershell
$PY  = "python"
$CLI = ".agents/skills/i2c-reg/scripts/i2c_reg_cli.py"
$ST  = "Results/mock_i2c_state.json"

& $PY $CLI write --mock --mock-state $ST --dev 0x17 --reg 0x0010 --value 0x1234 --width 10
& $PY $CLI write --mock --mock-state $ST --dev 0x17 --reg 0x0010 --value 0x5 --bits 7:4 --width 10
& $PY $CLI read  --mock --mock-state $ST --dev 0x17 --reg 0x0010 --width 10 --bits 7:4
```

## 5. Error Codes & Driver Troubleshooting

Run `i2c_reg_cli.py doctor` first whenever hardware access fails.

| Symptom / Status | Meaning | Common Cause & Fix |
|---|---|---|
| `ERROR_OPEN_DEVICE (-1)` | CH341 USB device could not be opened | USB-I2C cable unplugged, **CH341PAR driver not installed** (extract & install `drivers/CH341_Driver.rar`), adapter in UART mode (`PID_5523` instead of `PID_5512`), or another tool holds the adapter. |
| `ERROR_SET_STREAM (-2)` | Failed to configure I2C clock speed | Replug USB-I2C adapter; confirm driver installed from `drivers/CH341_Driver.rar`; try `--speed 100k`. |
| `ERROR_STREAM_I2C (-3)` / `ERROR_WRITE_DATA (-4)` | I2C bus transaction failed | Missing pull-ups, SDA/SCL swapped, wrong 7-bit address, or DUT unpowered. |
| Read returns `0x0000` / `0x00000000` | Bus stuck low or I2C interface disabled | Verify DUT power, GND reference, I2C pull-up rail, and SDA/SCL wiring. |
| Read returns `0xFFFF` / `0xFFFFFFFF` | No ACK / floating high bus | Wrong slave address, wrong width mode, or target domain is powered off / in deep sleep. |
| `OSError` / 32-bit Python error | 64-bit DLL load failure | Use 64-bit Python and verify both `drivers/BES_USBIO_I2C_X64.dll` and `drivers/CH341DLLA64.dll` are present. |
