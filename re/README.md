# Huddly RE workspace

Headless IDA Pro 9.4 pipeline used to reverse the Huddly Windows stack from
the Camera Service MSI (findings: `../docs/huddly-windows-stack-re.md`).

## Setup (already done)

```bash
python3 -m venv .venv
.venv/bin/pip install ~/ida-pro-9.4/idalib/python/idapro-*.whl
.venv/bin/python ~/ida-pro-9.4/idalib/python/py-activate-idalib.py -d ~/ida-pro-9.4
```

## Usage

```bash
# full dump: imports, strings, functions, GUIDs, decompiled functions
.venv/bin/python ida_analyze.py binaries/<file> out/<name> [name-regex]

# one-off struct/table decoders
.venv/bin/python ida_ioctl_table.py    # huddlyipcam.sys IOCTL dispatch table
.venv/bin/python ida_dataranges.py     # KS data range GUIDs
```

- `binaries/` — MSI payloads renamed to real extensions
- `out/<name>/decomp/` — Hex-Rays output, one C file per function
- Interactive GUI: `~/ida-pro-9.4/ida` (open the same binary; outputs are
  plain text, no database sharing needed)
