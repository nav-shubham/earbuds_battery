# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "bleak>=0.22",
#   "winrt-runtime",
#   "winrt-Windows.Foundation",
#   "winrt-Windows.Foundation.Collections",
#   "winrt-Windows.Devices.Bluetooth",
#   "winrt-Windows.Devices.Bluetooth.Rfcomm",
#   "winrt-Windows.Devices.Enumeration",
#   "winrt-Windows.Networking",
#   "winrt-Windows.Networking.Sockets",
#   "winrt-Windows.Storage.Streams",
# ]
# ///
"""
Earbud probe - finds out HOW your earbuds expose battery info.

Usage (buds connected to the PC, and DISCONNECTED from your phone):
    uv run earbud_probe.py
    uv run earbud_probe.py --name nord --listen 15

Steps:
  1. Lists Windows Bluetooth devices + connection status
  2. Scans BLE (advertisements, then tries the standard Battery Service)
  3. Lists the Bluetooth (RFCOMM) services the buds offer, connects to the
     custom ones, prints whatever bytes they send, and tries to decode
     Fast Pair battery messages.

Paste the full output back to the chat if no battery is found.
"""

import argparse
import asyncio
import json
import subprocess
import sys
import time

BASE_SUFFIX = "-0000-1000-8000-00805f9b34fb"   # standard Bluetooth UUIDs
FAST_PAIR_UUID = "0000fe2c" + BASE_SUFFIX
BATTERY_SERVICE = "0000180f" + BASE_SUFFIX
BATTERY_LEVEL = "00002a19" + BASE_SUFFIX


def hr(title):
    print(f"\n{'=' * 8} {title} {'=' * 8}")


# ---------------------------------------------------------------- step 1
def step_windows_devices(name):
    hr("1. Windows Bluetooth devices")
    ps = ("ConvertTo-Json -Compress -InputObject @(Get-PnpDevice -Class Bluetooth "
          "-ErrorAction SilentlyContinue | Select-Object FriendlyName,Status,InstanceId)")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, text=True, timeout=60)
        items = json.loads(r.stdout.strip() or "[]")
    except Exception as e:  # noqa: BLE001
        print("Could not list devices:", e)
        return
    if isinstance(items, dict):
        items = [items]
    shown = [i for i in items if name.lower() in (i.get("FriendlyName") or "").lower()]
    if not shown:
        print(f"No device with '{name}' in its name. All devices:")
        shown = items
    for i in shown:
        print(f"- {i.get('FriendlyName')} | status={i.get('Status')} | {i.get('InstanceId')}")


# ---------------------------------------------------------------- step 2
async def step_ble(name, seconds):
    hr("2. BLE scan")
    try:
        from bleak import BleakClient, BleakScanner
    except ImportError:
        print("bleak not installed")
        return

    seen = {}

    def cb(dev, adv):
        seen[dev.address] = (dev, adv)

    try:
        async with BleakScanner(cb):
            await asyncio.sleep(seconds)
    except Exception as e:  # noqa: BLE001
        print("BLE scan failed (is Bluetooth on?):", e)
        return

    matches = []
    for addr, (dev, adv) in seen.items():
        nm = adv.local_name or dev.name or ""
        has_fp = FAST_PAIR_UUID in adv.service_data
        if name.lower() in nm.lower() or has_fp:
            matches.append(dev)
            print(f"\n{nm or '(unnamed)'} [{addr}] rssi={adv.rssi}")
            for cid, d in adv.manufacturer_data.items():
                print(f"  manufacturer 0x{cid:04X}: {bytes(d).hex()}")
            for u, d in adv.service_data.items():
                print(f"  service data {u}: {bytes(d).hex()}")
            if adv.service_uuids:
                print(f"  service uuids: {adv.service_uuids}")
    print(f"\n({len(seen)} BLE devices seen in total, {len(matches)} matched)")
    if not matches:
        print("Nothing matching. Classic-only earbuds often don't advertise over BLE while connected.")
        return

    for dev in matches:
        print(f"\nTrying GATT connection to {dev.name or dev.address} ...")
        try:
            async with BleakClient(dev, timeout=12) as c:
                for svc in c.services:
                    print(f"  service {svc.uuid}")
                    for ch in svc.characteristics:
                        print(f"    char {ch.uuid} props={ch.properties}")
                if BATTERY_SERVICE in [s.uuid for s in c.services]:
                    v = await c.read_gatt_char(BATTERY_LEVEL)
                    print(f"  >>> Standard BLE battery level: {v[0]}%")
        except Exception as e:  # noqa: BLE001
            print("  GATT connect failed:", e)


# ---------------------------------------------------------------- step 3
def decode_fast_pair(data: bytes):
    """Fast Pair message stream: group 0x03 (device info), code 0x01 (battery)."""
    k = data.find(b"\x03\x01\x00\x03")
    if k < 0 or len(data) < k + 7:
        return None
    out = {}
    for label, v in zip(("left", "right", "case"), data[k + 4:k + 7]):
        lvl, chg = v & 0x7F, bool(v & 0x80)
        out[label] = "unknown" if lvl == 0x7F else f"{lvl}%{' (charging)' if chg else ''}"
    return out


async def step_rfcomm(name, listen_s):
    hr("3. Bluetooth (RFCOMM) services")
    try:
        from winrt.windows.devices.bluetooth import BluetoothCacheMode, BluetoothDevice
        from winrt.windows.devices.enumeration import DeviceInformation
        from winrt.windows.networking.sockets import StreamSocket
        from winrt.windows.storage.streams import DataReader, InputStreamOptions
    except Exception as e:  # noqa: BLE001
        print("winrt packages not available:", e)
        return

    selector = BluetoothDevice.get_device_selector_from_pairing_state(True)
    infos = await DeviceInformation.find_all_async_aqs_filter(selector)
    targets = [i for i in infos if name.lower() in (i.name or "").lower()]
    if not targets:
        print(f"No paired device with '{name}' in its name.")
        print("Paired devices:", [i.name for i in infos])
        return

    for info in targets:
        dev = await BluetoothDevice.from_id_async(info.id)
        print(f"\n{info.name} | connection status: {dev.connection_status}")
        try:
            res = await dev.get_rfcomm_services_with_cache_mode_async(BluetoothCacheMode.UNCACHED)
        except (AttributeError, TypeError):
            res = await dev.get_rfcomm_services_async()
        print(f"  service lookup error: {res.error}")
        services = list(res.services)
        if not services:
            print("  No RFCOMM services reported (is the device connected?)")
            continue

        for svc in services:
            uuid = str(svc.service_id.uuid).lower()
            # Audio / hands-free / remote-control profiles are owned by Windows - skip those.
            # Serial Port (0x1101) and custom UUIDs are worth trying.
            audio_profiles = {0x1108, 0x110A, 0x110B, 0x110C, 0x110D, 0x110E, 0x110F,
                              0x111E, 0x111F, 0x1203}
            standard = uuid.endswith(BASE_SUFFIX) and int(uuid[:8], 16) in audio_profiles
            print(f"\n  service {uuid}{'  (audio profile - skipped)' if standard else ''}")
            if standard:
                continue

            sock = StreamSocket()
            try:
                await asyncio.wait_for(
                    sock.connect_async(svc.connection_host_name, svc.connection_service_name), 12)
            except Exception as e:  # noqa: BLE001
                print(f"    connect failed: {e!r}")
                continue

            print(f"    connected, listening {listen_s}s ...")
            reader = DataReader(sock.input_stream)
            reader.input_stream_options = InputStreamOptions.PARTIAL
            data = b""
            end = time.time() + listen_s
            while time.time() < end:
                try:
                    n = await asyncio.wait_for(reader.load_async(256), max(0.2, end - time.time()))
                except asyncio.TimeoutError:
                    break
                except Exception as e:  # noqa: BLE001
                    print(f"    read error: {e!r}")
                    break
                if not n:
                    break
                buf = bytearray(reader.unconsumed_buffer_length)
                reader.read_bytes(buf)
                data += bytes(buf)
                print(f"    rx: {bytes(buf).hex()}")
            if not data:
                print("    (no data received - this channel may need a request first)")
            else:
                fp = decode_fast_pair(data)
                if fp:
                    print(f"    >>> Fast Pair battery: left={fp['left']} right={fp['right']} case={fp['case']}")
            try:
                sock.close()
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------- main
async def amain(a):
    if sys.platform == "win32":
        step_windows_devices(a.name)
    if not a.skip_ble:
        await step_ble(a.name, a.seconds)
    if not a.skip_rfcomm:
        await step_rfcomm(a.name, a.listen)
    print("\nDone. Paste everything above into the chat if no battery % was found.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="nord", help="part of the device name (default: nord)")
    ap.add_argument("--seconds", type=int, default=15, help="BLE scan time")
    ap.add_argument("--listen", type=int, default=10, help="seconds to listen on each RFCOMM channel")
    ap.add_argument("--skip-ble", action="store_true")
    ap.add_argument("--skip-rfcomm", action="store_true")
    asyncio.run(amain(ap.parse_args()))


if __name__ == "__main__":
    main()
