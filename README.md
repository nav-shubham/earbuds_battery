> **Archived.** Replaced by the Rust version: [nav-shubham/earbuds-battery-rs](https://github.com/nav-shubham/earbuds-battery-rs).

# Bluetooth Earbud Battery Monitor (Windows)

A high-performance Python application built with `uv` that retrieves real-time battery percentages for Bluetooth earbuds:
- **Left Earbud %** (with charging indicator)
- **Right Earbud %** (with charging indicator)
- **Charging Case %** (with charging indicator)
- **Overall System Battery %** (standard Windows fallback)

Directly communicates with earbuds using Windows Runtime (WinRT) Bluetooth APIs and the HeyMelody / OPO communication protocol (used by OnePlus, Oppo, Realme, etc.).

---

## Quick Start (with `uv`)

Run directly with `uv` (it will use the project's `.venv` automatically):

```powershell
uv run earbud_battery.py
```

### Auto-Retry on Failure (Default: 10 Attempts)
If the earbuds are momentarily waking up, Bluetooth is connecting, or the query fails on the initial attempt, the script automatically retries up to **10 times** before exiting.

Customize the maximum retry count:
```powershell
uv run earbud_battery.py --retries 10
```

Customize retry delay (e.g., 0.5s):
```powershell
uv run earbud_battery.py --retries 10 --retry-delay 0.5
```

### Live Monitoring Mode (Auto-refresh)
Continuously monitors and refreshes battery levels every 5 seconds:
```powershell
uv run earbud_battery.py --watch
```

Change refresh interval (e.g. every 10 seconds):
```powershell
uv run earbud_battery.py --watch --interval 10
```

### JSON Output
Export raw JSON for scripts, taskbar widgets, or automated monitoring:
```powershell
uv run earbud_battery.py --json
```

Sample JSON:
```json
{
  "device_name": "OnePlus Nord Buds",
  "address": "8C:64:A2:46:B0:9F",
  "protocol": "heymelody",
  "left": {
    "percent": 100,
    "charging": false
  },
  "right": {
    "percent": 50,
    "charging": false
  },
  "case": {
    "percent": 90,
    "charging": false
  },
  "system_battery": 50
}
```

### List Paired Devices
```powershell
uv run earbud_battery.py --list
```

### Target a Specific MAC Address
```powershell
uv run earbud_battery.py --address 8C:64:A2:46:B0:9F
```

---

## How It Works

1. **Native WinRT Device Enumeration**: Instant paired device discovery (<0.2s) without launching slow external PowerShell processes. Falls back to PowerShell PnP query if necessary.
2. **Auto-Retry & Resilience**: Automatically retries device discovery and battery queries up to 10 times with safe socket cleanup between attempts.
3. **HeyMelody / OPO Protocol**: Connects via a WinRT `StreamSocket` to the RFCOMM service (`00001107-D102-11E1-9B23-00025B00A5A5`), performs the authentication handshake (`HELLO` + `REGISTER`), and queries Category `0x06` (Battery) to obtain individual Left, Right, and Case battery levels.
4. **Charging Case Status**: The charging case only broadcasts when communicating with the earbuds (e.g., when the case lid is open or earbuds are docked). If the case is closed/sleeping, the program informs you to open the lid or dock the buds to refresh the case battery.
5. **Universal Fallback**: For headsets without proprietary protocols (Sony, Bose, JBL, Jabra), it automatically falls back to Windows PnP Hands-Free profile reporting (`{104EA319-6EE2-4701-BD47-8DDBF425BBE5} 2`).

---

## Linux Support

### Requirements
- **BlueZ** (system Bluetooth stack)
- **`busctl`** (included with `systemd`)
- **System Python 3** (`/usr/bin/python3` with `socket.AF_BLUETOOTH` support — Python builds downloaded by `uv` may omit Bluetooth socket support)
- Optional: `sdptool` (used to look up the RFCOMM channel before probing channels 1–30)

### Usage
Run with the launcher script (uses `uvl` when available so Linux virtualenvs stay off the shared NTFS drive under `~/.local/share/pytool/venvs/earbuds_battery`, falling back to `.venv-linux` with `uv` if `uvl` is not installed):

```sh
sh run.sh
```

Supports all the same flags as Windows, plus `--channel`:
```sh
sh run.sh --list
sh run.sh --json
sh run.sh --watch --interval 5
sh run.sh --address 8C:64:A2:46:B0:9F
sh run.sh --channel 15
```

### Dual-Boot Note
If you dual-boot Windows and Linux, pairing the earbuds on one OS can break the pairing on the other because both OSes share the same adapter MAC address while generating different link keys. After switching OSes, either **re-pair** the earbuds or **sync the Bluetooth link keys** between Windows and Linux.
