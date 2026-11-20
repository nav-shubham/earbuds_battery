#!/usr/bin/env python3
"""
=============================================================================
Bluetooth Earbuds Battery Monitor for Windows
=============================================================================
Retrieves battery percentages for TWS earbuds (Left, Right, and Charging Case)
using Windows Runtime (WinRT) Bluetooth APIs and the HeyMelody / Oppo protocol.
Also falls back to standard Windows Bluetooth Hands-Free profile reporting.

Supported Devices:
- OnePlus Buds / Nord Buds series (Nord Buds, Buds Pro, Buds Z, etc.)
- Oppo Enco series
- Realme Buds Air series
- Other Bluetooth headsets / earbuds (reports overall system battery)
=============================================================================
"""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

try:
    import winrt.windows.devices.bluetooth as bt
    import winrt.windows.devices.bluetooth.rfcomm as rfcomm
    import winrt.windows.devices.enumeration as de
    import winrt.windows.networking.sockets as sockets
    import winrt.windows.storage.streams as streams
except ImportError:
    print("\n[!] Missing required WinRT dependencies.")
    print("Please install them using uv or pip:")
    print("    uv pip install winrt-windows-devices-bluetooth winrt-windows-devices-bluetooth-rfcomm winrt-windows-devices-enumeration winrt-windows-networking-sockets winrt-windows-storage-streams\n")
    sys.exit(1)


# =============================================================================
# CONSTANTS & PROTOCOL IDENTIFIERS
# =============================================================================

# Oppo / HeyMelody / OnePlus RFCOMM Service UUID
OPPO_RFCOMM_UUID = "{00001107-D102-11E1-9B23-00025B00A5A5}"

# Windows PnP Battery Percentage Property Key
WINDOWS_BATTERY_PKEY = "{104EA319-6EE2-4701-BD47-8DDBF425BBE5} 2"

# OPOv1 Protocol Packets
PACKET_HELLO = bytes.fromhex("AA 07 00 00 00 01 23 00 00 12")
PACKET_REGISTER = bytes.fromhex("AA 0C 00 00 00 85 41 05 00 00 B5 50 A0 69")
PACKET_BATTERY_QUERY = bytes.fromhex("AA 07 00 00 06 01 25 00 00")


# =============================================================================
# DEVICE DISCOVERY & FALLBACK QUERIES
# =============================================================================

async def get_paired_bluetooth_devices_winrt() -> List[Dict[str, Any]]:
    """Enumerate paired Bluetooth devices using fast native WinRT APIs."""
    devices = []
    try:
        selector = bt.BluetoothDevice.get_device_selector()
        dev_infos = await de.DeviceInformation.find_all_async_aqs_filter(selector)
        for d in dev_infos:
            try:
                bdev = await bt.BluetoothDevice.from_id_async(d.id)
                if not bdev:
                    continue
                mac_int = bdev.bluetooth_address
                if not mac_int:
                    continue
                mac_hex = f"{mac_int:012X}"
                mac_str = ":".join(mac_hex[i : i + 2] for i in range(0, 12, 2))
                is_connected = (bdev.connection_status == bt.BluetoothConnectionStatus.CONNECTED)
                devices.append({
                    "name": bdev.name or d.name or "Unknown Bluetooth Device",
                    "mac": mac_str,
                    "mac_int": mac_int,
                    "status": "OK" if is_connected else "Disconnected",
                    "instance_id": d.id,
                })
            except Exception:
                continue
    except Exception:
        pass
    return devices


def get_paired_bluetooth_devices_powershell() -> List[Dict[str, Any]]:
    """Enumerate paired Bluetooth devices using PowerShell PnP query (fallback)."""
    ps_cmd = (
        'Get-PnpDevice -Class Bluetooth | '
        'Where-Object { $_.InstanceId -like "BTHENUM\\DEV_*" } | '
        'Select-Object FriendlyName, InstanceId, Status | '
        'ConvertTo-Json'
    )
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            text=True,
            errors="ignore",
            timeout=10,
        )
        if not out.strip():
            return []

        data = json.loads(out)
        if isinstance(data, dict):
            data = [data]

        devices = []
        for d in data:
            name = d.get("FriendlyName") or "Unknown Bluetooth Device"
            inst = d.get("InstanceId") or ""
            if "DEV_" in inst:
                mac_raw = inst.split("DEV_")[1].split("\\")[0]
                if len(mac_raw) == 12:
                    mac = ":".join(mac_raw[i : i + 2] for i in range(0, 12, 2)).upper()
                    mac_int = int(mac_raw, 16)
                    devices.append({
                        "name": name,
                        "mac": mac,
                        "mac_int": mac_int,
                        "status": d.get("Status", "Unknown"),
                        "instance_id": inst,
                    })
        return devices
    except Exception:
        return []


async def get_paired_bluetooth_devices() -> List[Dict[str, Any]]:
    """Get paired devices: tries fast WinRT first, falls back to PowerShell."""
    devices = await get_paired_bluetooth_devices_winrt()
    if devices:
        return devices
    return await asyncio.to_thread(get_paired_bluetooth_devices_powershell)


def get_windows_system_battery(mac_raw: str) -> Optional[int]:
    """Retrieve Windows Hands-Free profile battery percentage from PnP properties."""
    mac_clean = mac_raw.replace(":", "").upper()
    ps_cmd = (
        f'Get-PnpDevice -InstanceId "BTHENUM\\*" | Where-Object {{ $_.InstanceId -like "*{mac_clean}*" }} | '
        f'ForEach-Object {{ Get-PnpDeviceProperty -InstanceId $_.InstanceId -KeyName "{WINDOWS_BATTERY_PKEY}" -ErrorAction SilentlyContinue }} | '
        f'Where-Object {{ $_.Data -ne $null }} | Select-Object -ExpandProperty Data -First 1'
    )
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            text=True,
            errors="ignore",
            timeout=8,
        ).strip()
        if out.isdigit():
            return int(out)
    except Exception:
        pass
    return None


def select_target_device(devices: List[Dict[str, Any]], address_filter: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Select the target Bluetooth device matching filter or heuristics."""
    if not devices:
        return None

    if address_filter:
        search_mac = address_filter.upper().replace("-", ":")
        for dev in devices:
            if dev["mac"] == search_mac:
                return dev
        return None

    keywords = ["buds", "head", "oneplus", "nord", "oppo", "realme", "enco", "ear", "airpods"]
    # 1. Connected device with matching keyword
    for dev in devices:
        if dev["status"] == "OK" and any(k in dev["name"].lower() for k in keywords):
            return dev
    # 2. Any connected device
    for dev in devices:
        if dev["status"] == "OK":
            return dev
    # 3. Any device with matching keyword
    for dev in devices:
        if any(k in dev["name"].lower() for k in keywords):
            return dev
    # 4. First available
    return devices[0]


# =============================================================================
# HEYMELODY / OPO PROTOCOL ENGINE
# =============================================================================

def parse_opo_battery_payload(data: List[int]) -> Dict[str, Dict[str, Any]]:
    """
    Search for and parse OPOv1 category 0x06 (Battery) response packet in data stream.
    Each OPO packet begins with 0xAA. Category is at offset 4 of the packet.
    Payload format:
      [0..3] Header
      [4] Category = 0x06
      [5] Subcommand = 0x81 (Response)
      [6] Sequence ID
      [10] Number of component descriptors
      Pairs of [Component ID, Battery Byte]:
        Component 0x01: Left Earbud
        Component 0x02: Right Earbud
        Component 0x03: Charging Case
        Battery Byte: bit 7 (0x80) = charging flag; bits 0-6 = percentage (0-100)
    """
    if not data or len(data) < 11:
        return {}

    # Scan for 0xAA packet header
    for start in range(len(data) - 10):
        if data[start] != 0xAA or data[start + 4] != 0x06:
            continue

        parsed = {}
        component_names = {
            1: "left",
            2: "right",
            3: "case",
        }

        idx = start + 11
        while idx + 1 < len(data):
            comp_id = data[idx]
            val = data[idx + 1]

            charging = bool(val & 0x80)
            percent = val & 0x7F if val > 100 else val

            if comp_id in component_names:
                key = component_names[comp_id]
                parsed[key] = {
                    "percent": percent,
                    "charging": charging,
                }
            idx += 2

        if parsed:
            return parsed

    return {}


async def query_heymelody_battery(mac_int: int) -> Optional[Dict[str, Any]]:
    """
    Connect to the earbud's oppointeraction RFCOMM service, perform the
    authentication handshake, and retrieve left, right, and case battery.
    """
    socket = None
    try:
        device = await bt.BluetoothDevice.from_bluetooth_address_async(mac_int)
        if not device:
            return None

        rfcomm_services = await device.get_rfcomm_services_async()
        target_service = None
        for s in rfcomm_services.services:
            if s.service_id.as_string().upper() == OPPO_RFCOMM_UUID:
                target_service = s
                break

        if not target_service:
            return None

        socket = sockets.StreamSocket()
        await asyncio.wait_for(
            socket.connect_async(
                target_service.connection_host_name,
                target_service.connection_service_name,
            ),
            timeout=5.0,
        )

        writer = streams.DataWriter(socket.output_stream)
        reader = streams.DataReader(socket.input_stream)
        reader.input_stream_options = streams.InputStreamOptions.PARTIAL

        # 1. HELLO handshake
        writer.write_bytes(PACKET_HELLO)
        await writer.store_async()
        await asyncio.sleep(0.4)

        # 2. REGISTER authentication
        writer.write_bytes(PACKET_REGISTER)
        await writer.store_async()
        await asyncio.sleep(0.4)

        # 3. BATTERY QUERY
        writer.write_bytes(PACKET_BATTERY_QUERY)
        await writer.store_async()

        # Listen for response packets and accumulate stream
        accumulated: List[int] = []
        for _ in range(10):
            try:
                loaded = await asyncio.wait_for(reader.load_async(1024), timeout=0.8)
                if loaded > 0:
                    accumulated.extend(reader.read_byte() for _ in range(loaded))
                    res = parse_opo_battery_payload(accumulated)
                    if res:
                        return res
            except Exception:
                pass
            await asyncio.sleep(0.2)

        return None

    except Exception:
        return None
    finally:
        if socket:
            try:
                socket.close()
            except Exception:
                pass


# =============================================================================
# DATA AGGREGATION & FORMATTING
# =============================================================================

async def fetch_device_battery(device: Dict[str, Any]) -> Dict[str, Any]:
    """Retrieve all available battery information for a given device."""
    mac_int = device["mac_int"]
    mac_str = device["mac"]
    name = device["name"]

    result = {
        "device_name": name,
        "address": mac_str,
        "protocol": "standard",
        "left": None,
        "right": None,
        "case": None,
        "system_battery": None,
    }

    # 1. Try proprietary HeyMelody protocol for individual bud + case levels
    heymelody_res = await query_heymelody_battery(mac_int)
    if heymelody_res:
        result["protocol"] = "heymelody"
        if "left" in heymelody_res:
            result["left"] = heymelody_res["left"]
        if "right" in heymelody_res:
            result["right"] = heymelody_res["right"]
        if "case" in heymelody_res:
            result["case"] = heymelody_res["case"]

    # 2. Query Windows Hands-Free profile battery concurrently in thread
    sys_bat = await asyncio.to_thread(get_windows_system_battery, mac_str)
    result["system_battery"] = sys_bat

    return result


def is_battery_data_valid(data: Dict[str, Any], is_final_attempt: bool = False) -> bool:
    """Check if the battery report contains valid readings."""
    if not data:
        return False
    if data.get("protocol") == "heymelody":
        for part in ("left", "right", "case"):
            comp = data.get(part)
            if comp and comp.get("percent") is not None:
                return True
        return data.get("system_battery") is not None
    else:
        # If this is a TWS device (e.g., OnePlus Nord Buds, Oppo Enco, Realme)
        # and we still have retry attempts remaining, don't settle for generic Windows battery early.
        name = (data.get("device_name") or "").lower()
        is_tws_target = any(k in name for k in ("buds", "nord", "oppo", "realme", "enco", "oneplus"))
        if is_tws_target and not is_final_attempt:
            return False
        return data.get("system_battery") is not None


if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def render_bar(percent: Optional[int], charging: bool = False, width: int = 15) -> str:
    """Generate visual battery meter."""
    if percent is None:
        return "[    Offline    ]  --%"
    percent = max(0, min(100, percent))
    filled_len = int(round(width * percent / 100))
    bar = "#" * filled_len + "-" * (width - filled_len)
    chg_icon = " [Charging]" if charging else ""
    return f"[{bar}] {percent:>3}%{chg_icon}"


def display_battery_report(data: Dict[str, Any]):
    """Print formatted terminal report."""
    name = data["device_name"]
    mac = data["address"]
    protocol = data["protocol"]

    print("\n" + "=" * 65)
    print(f"  BLUETOOTH BATTERY MONITOR: {name}")
    print("=" * 65)
    print(f"  Device Address : {mac}")
    print(f"  Protocol       : {'HeyMelody / OPO (Detailed)' if protocol == 'heymelody' else 'Standard Windows Bluetooth'}")
    print("-" * 65)

    if protocol == "heymelody":
        # Left Bud
        l_info = data.get("left")
        if l_info:
            print(f"  Left Earbud    : {render_bar(l_info['percent'], l_info['charging'])}")
        else:
            print("  Left Earbud    : [ Not connected ]")

        # Right Bud
        r_info = data.get("right")
        if r_info:
            print(f"  Right Earbud   : {render_bar(r_info['percent'], r_info['charging'])}")
        else:
            print("  Right Earbud   : [ Not connected ]")

        # Charging Case
        c_info = data.get("case")
        if c_info:
            print(f"  Charging Case  : {render_bar(c_info['percent'], c_info['charging'])}")
        else:
            print("  Charging Case  : [ Sleeping / Lid Closed ]")
            print("                   * Tip: Open case lid or place buds inside to update case.")

        if data.get("system_battery") is not None:
            print(f"  Active Overall : {data['system_battery']}% (Reported to Windows)")

    else:
        sys_bat = data.get("system_battery")
        if sys_bat is not None:
            print(f"  Overall Battery: {render_bar(sys_bat)}")
        else:
            print("  Battery Level  : [ Not reported by Windows / Device asleep ]")

    print("=" * 65 + "\n")


# =============================================================================
# CLI PARSER & MAIN ENTRY POINT
# =============================================================================

def parse_args():
    parser = argparse.ArgumentParser(
        description="Query battery percentages for Bluetooth earbuds (Left, Right, Case).",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument(
        "-a", "--address",
        type=str,
        help="Target specific Bluetooth MAC address (e.g., 8C:64:A2:46:B0:9F).",
    )
    parser.add_argument(
        "-w", "--watch",
        action="store_true",
        help="Continuously monitor and refresh battery percentage.",
    )
    parser.add_argument(
        "-i", "--interval",
        type=int,
        default=5,
        help="Refresh interval in seconds for --watch mode (default: 5).",
    )
    parser.add_argument(
        "-r", "--retries",
        type=int,
        default=10,
        help="Maximum retry attempts if connection or battery query fails (default: 10).",
    )
    parser.add_argument(
        "--retry-delay",
        type=float,
        default=1.0,
        help="Delay in seconds between retry attempts (default: 1.0).",
    )
    parser.add_argument(
        "-j", "--json",
        action="store_true",
        help="Output raw JSON format.",
    )
    parser.add_argument(
        "-l", "--list",
        action="store_true",
        help="List all paired Bluetooth devices and exit.",
    )
    return parser.parse_args()


async def main():
    args = parse_args()

    # 1. List devices mode
    if args.list:
        devices = await get_paired_bluetooth_devices()
        print("\nPaired Bluetooth Devices:")
        print("-" * 55)
        for dev in devices:
            print(f"  - {dev['name']:<28} | MAC: {dev['mac']} [{dev['status']}]")
        print("-" * 55 + "\n")
        return

    max_retries = max(1, args.retries)
    retry_delay = max(0.1, args.retry_delay)

    # 2. Single query mode with auto-retry
    if not args.watch:
        last_data = None
        last_err = ""

        for attempt in range(1, max_retries + 1):
            if not args.json and max_retries > 1:
                print(f"[*] Querying battery status (attempt {attempt}/{max_retries})...")
            elif args.json and max_retries > 1:
                sys.stderr.write(f"[*] Querying battery status (attempt {attempt}/{max_retries})...\n")
                sys.stderr.flush()

            devices = await get_paired_bluetooth_devices()
            if not devices:
                last_err = "No paired Bluetooth audio devices found."
                if attempt < max_retries:
                    msg = f"    [-] {last_err} Retrying in {retry_delay:.1f}s...\n"
                    if not args.json:
                        sys.stdout.write(msg)
                        sys.stdout.flush()
                    else:
                        sys.stderr.write(msg)
                        sys.stderr.flush()
                    await asyncio.sleep(retry_delay)
                continue

            target_dev = select_target_device(devices, args.address)
            if not target_dev:
                last_err = (
                    f"Device with MAC address '{args.address}' not found in paired devices."
                    if args.address else "No suitable Bluetooth device found."
                )
                if attempt < max_retries:
                    msg = f"    [-] {last_err} Retrying in {retry_delay:.1f}s...\n"
                    if not args.json:
                        sys.stdout.write(msg)
                        sys.stdout.flush()
                    else:
                        sys.stderr.write(msg)
                        sys.stderr.flush()
                    await asyncio.sleep(retry_delay)
                continue

            data = await fetch_device_battery(target_dev)
            last_data = data

            if is_battery_data_valid(data, is_final_attempt=(attempt == max_retries)):
                if args.json:
                    print(json.dumps(data, indent=2))
                else:
                    display_battery_report(data)
                return

            last_err = f"No battery readings returned by {target_dev['name']}."
            if attempt < max_retries:
                msg = f"    [-] {last_err} Retrying in {retry_delay:.1f}s...\n"
                if not args.json:
                    sys.stdout.write(msg)
                    sys.stdout.flush()
                else:
                    sys.stderr.write(msg)
                    sys.stderr.flush()
                await asyncio.sleep(retry_delay)

        # All retries exhausted
        if args.json:
            print(json.dumps(last_data or {"error": last_err}, indent=2))
        else:
            if last_data:
                display_battery_report(last_data)
            print(f"[!] Failed to retrieve battery information after {max_retries} attempts.")
            print(f"    Reason: {last_err}")
            print("    Tips:")
            print("    1. Ensure earbuds are taken out of the case or case lid is open.")
            print("    2. Check that the earbuds are connected in Windows Settings -> Bluetooth.")
        sys.exit(1)

    # 3. Watch mode
    else:
        devices = await get_paired_bluetooth_devices()
        target_dev = select_target_device(devices, args.address) if devices else None

        for attempt in range(1, max_retries + 1):
            if target_dev:
                break
            if not args.json:
                print(f"[*] Locating Bluetooth device (attempt {attempt}/{max_retries})...")
            await asyncio.sleep(retry_delay)
            devices = await get_paired_bluetooth_devices()
            target_dev = select_target_device(devices, args.address) if devices else None

        if not target_dev:
            print("[!] Could not find target Bluetooth device.")
            sys.exit(1)

        print(f"[*] Starting live monitor for {target_dev['name']} (Press Ctrl+C to stop)...")
        try:
            while True:
                data = await fetch_device_battery(target_dev)
                if args.json:
                    print(json.dumps(data))
                else:
                    if os.name == "nt":
                        os.system("cls")
                    display_battery_report(data)
                    print(f"Refreshing every {args.interval}s. Press Ctrl+C to exit.")
                await asyncio.sleep(args.interval)
        except KeyboardInterrupt:
            print("\nMonitoring stopped.")


if __name__ == "__main__":
    asyncio.run(main())
