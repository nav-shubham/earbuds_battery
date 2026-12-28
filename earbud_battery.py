#!/usr/bin/env python3
"""
=============================================================================
Bluetooth Earbuds Battery Monitor
=============================================================================
Retrieves battery percentages for TWS earbuds (Left, Right, and Charging Case)
using the HeyMelody / Oppo (OPOv1) protocol over RFCOMM, with platform-native
fallbacks on Windows (WinRT/PowerShell) and Linux (BlueZ/busctl).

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
import socket
import sys
import time
from typing import Any, Dict, List, Optional


# =============================================================================
# CONSTANTS & PROTOCOL IDENTIFIERS
# =============================================================================

# Oppo / HeyMelody / OnePlus RFCOMM Service UUID
OPPO_RFCOMM_UUID = "00001107-d102-11e1-9b23-00025b00a5a5"

# OPOv1 Protocol Packets
PACKET_HELLO = bytes.fromhex("AA 07 00 00 00 01 23 00 00 12")
PACKET_REGISTER = bytes.fromhex("AA 0C 00 00 00 85 41 05 00 00 B5 50 A0 69")
PACKET_BATTERY_QUERY = bytes.fromhex("AA 07 00 00 06 01 25 00 00")

_IS_WINDOWS = sys.platform == "win32"
_PLATFORM_NAME = "Windows" if _IS_WINDOWS else "Linux"

_backend: Any = None


def get_backend() -> Any:
    """Lazily import and return the platform-specific Bluetooth backend."""
    global _backend
    if _backend is not None:
        return _backend

    if sys.platform == "win32":
        import backend_windows

        _backend = backend_windows
    elif sys.platform.startswith("linux"):
        if not hasattr(socket, "AF_BLUETOOTH"):
            print(
                "\n[!] This Python interpreter lacks socket.AF_BLUETOOTH support.\n"
                "Please run using the launcher script (which uses /usr/bin/python3):\n"
                "    sh run.sh\n",
                file=sys.stderr,
            )
            sys.exit(1)
        import backend_linux

        _backend = backend_linux
    else:
        print(f"\n[!] Unsupported platform: {sys.platform}\n", file=sys.stderr)
        sys.exit(1)

    return _backend


# =============================================================================
# DEVICE SELECTION
# =============================================================================

def select_target_device(
    devices: List[Dict[str, Any]], address_filter: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """Select the target Bluetooth device matching filter, UUID, or heuristics."""
    if not devices:
        return None

    if address_filter:
        search_mac = address_filter.upper().replace("-", ":")
        for dev in devices:
            if dev["mac"] == search_mac:
                return dev
        return None

    # Prefer a connected, paired device advertising the HeyMelody/OPO UUID.
    for dev in devices:
        is_connected = dev.get("connected", dev.get("status") == "OK")
        is_paired = dev.get("paired", True)
        uuids = [str(u).lower() for u in (dev.get("uuids") or [])]
        if is_connected and is_paired and OPPO_RFCOMM_UUID in uuids:
            return dev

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

def split_opo_frames(buf: bytearray) -> List[bytes]:
    """
    Extract complete OPOv1 frames from a mutable byte buffer.

    Frame layout:
      [0]    Start byte (0xAA)
      [1..2] Body length (little-endian uint16; total frame length = 2 + body_len)
      [3..]  Header/category/subcommand/seq/payload bytes
    Partial frames remain in ``buf`` for the next read.
    """
    frames: List[bytes] = []
    while True:
        start = buf.find(b"\xaa")
        if start == -1:
            buf.clear()
            break
        if start > 0:
            del buf[:start]
        if len(buf) < 4:
            break
        frame_len = 2 + (buf[1] | (buf[2] << 8))
        if frame_len < 7 or frame_len > 4096:
            del buf[:1]
            continue
        if len(buf) < frame_len:
            break
        frames.append(bytes(buf[:frame_len]))
        del buf[:frame_len]
    return frames


def is_hello_reply(frame: bytes) -> bool:
    """Return True if frame is a valid OPOv1 HELLO response."""
    return (
        len(frame) >= 7
        and frame[0] == 0xAA
        and frame[4] == 0x00
        and frame[5] == 0x81
        and frame[6] == 0x23
    )


def parse_opo_battery_payload(data: Any) -> Dict[str, Dict[str, Any]]:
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


async def query_heymelody_battery(
    address: str, channel: Optional[int] = None
) -> Optional[Dict[str, Any]]:
    """
    Connect to the earbud's oppointeraction RFCOMM service, perform the
    authentication handshake, and retrieve left, right, and case battery.
    """
    backend = get_backend()
    conn = None
    try:
        conn = await backend.open_rfcomm(
            address,
            channel=channel,
            hello_packet=PACKET_HELLO,
            is_hello_reply=is_hello_reply,
            split_frames=split_opo_frames,
        )
        if not conn:
            return None

        # 1. HELLO handshake (skip if Linux backend already verified it on this socket)
        if not getattr(conn, "hello_done", False):
            await conn.send(PACKET_HELLO)
            await asyncio.sleep(0.4)

        # 2. REGISTER authentication
        await conn.send(PACKET_REGISTER)
        await asyncio.sleep(0.4)

        # 3. BATTERY QUERY
        await conn.send(PACKET_BATTERY_QUERY)

        # Buffer incoming stream and split complete frames by protocol length field
        buffer = bytearray()
        deadline = time.monotonic() + 8.0
        for _ in range(10):
            if time.monotonic() >= deadline:
                break
            try:
                chunk = await conn.recv(1024, timeout=0.8)
            except Exception:
                chunk = b""
            if chunk:
                buffer.extend(chunk)
                for frame in split_opo_frames(buffer):
                    res = parse_opo_battery_payload(frame)
                    if res:
                        return res
            await asyncio.sleep(0.2)

        return None
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                await conn.close()
            except Exception:
                pass


# =============================================================================
# DATA AGGREGATION & FORMATTING
# =============================================================================

async def fetch_device_battery(
    device: Dict[str, Any], channel: Optional[int] = None
) -> Dict[str, Any]:
    """Retrieve all available battery information for a given device."""
    backend = get_backend()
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
    heymelody_res = await query_heymelody_battery(mac_str, channel=channel)
    if heymelody_res:
        result["protocol"] = "heymelody"
        if "left" in heymelody_res:
            result["left"] = heymelody_res["left"]
        if "right" in heymelody_res:
            result["right"] = heymelody_res["right"]
        if "case" in heymelody_res:
            result["case"] = heymelody_res["case"]

    # 2. Query OS Bluetooth battery fallback in a worker thread
    sys_bat = await asyncio.to_thread(backend.system_battery, mac_str)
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
        # and we still have retry attempts remaining, don't settle for generic OS battery early.
        name = (data.get("device_name") or "").lower()
        is_tws_target = any(k in name for k in ("buds", "nord", "oppo", "realme", "enco", "oneplus"))
        if is_tws_target and not is_final_attempt:
            return False
        return data.get("system_battery") is not None


if _IS_WINDOWS:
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
    print(
        f"  Protocol       : "
        f"{'HeyMelody / OPO (Detailed)' if protocol == 'heymelody' else f'Standard {_PLATFORM_NAME} Bluetooth'}"
    )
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
            print(f"  Active Overall : {data['system_battery']}% (Reported to {_PLATFORM_NAME})")

    else:
        sys_bat = data.get("system_battery")
        if sys_bat is not None:
            print(f"  Overall Battery: {render_bar(sys_bat)}")
        else:
            print(f"  Battery Level  : [ Not reported by {_PLATFORM_NAME} / Device asleep ]")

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
        "-c", "--channel",
        type=int,
        help="RFCOMM channel number (Linux only; overrides cache/sdptool/probing).",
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
    backend = get_backend()

    # 1. List devices mode
    if args.list:
        devices = await backend.list_paired_devices()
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

            devices = await backend.list_paired_devices()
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

            data = await fetch_device_battery(target_dev, channel=args.channel)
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
            if _IS_WINDOWS:
                print("    2. Check that the earbuds are connected in Windows Settings -> Bluetooth.")
            else:
                print("    2. Check that the earbuds are connected in Settings -> Bluetooth.")
        sys.exit(1)

    # 3. Watch mode
    else:
        devices = await backend.list_paired_devices()
        target_dev = select_target_device(devices, args.address) if devices else None

        for attempt in range(1, max_retries + 1):
            if target_dev:
                break
            if not args.json:
                print(f"[*] Locating Bluetooth device (attempt {attempt}/{max_retries})...")
            await asyncio.sleep(retry_delay)
            devices = await backend.list_paired_devices()
            target_dev = select_target_device(devices, args.address) if devices else None

        if not target_dev:
            print("[!] Could not find target Bluetooth device.")
            sys.exit(1)

        print(f"[*] Starting live monitor for {target_dev['name']} (Press Ctrl+C to stop)...")
        try:
            while True:
                data = await fetch_device_battery(target_dev, channel=args.channel)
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
