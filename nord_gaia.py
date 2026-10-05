# /// script
# requires-python = ">=3.9"
# dependencies = [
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
Queries the GAIA control channel (Qualcomm) of OnePlus Nord Buds.

    uv run nord_gaia.py
    uv run nord_gaia.py --name nord --wait 2

Only read-only "get" commands are sent (API version, battery, RSSI, app
version). Buds must be connected to the PC and NOT to your phone.
Paste the full output in the chat if the numbers look odd.
"""

import argparse
import asyncio

GAIA_UUID = "00001107-d102-11e1-9b23-00025b00a5a5"
VENDORS = (0x001D, 0x000A)  # Qualcomm Technologies Intl, CSR

CMD_NAMES = {
    0x0300: "Get API version",
    0x0301: "Get RSSI",
    0x0302: "Get battery level",
    0x0304: "Get application version",
}
STATUS = {0: "success", 1: "not supported", 2: "not authenticated",
          3: "insufficient resources", 4: "authenticating", 5: "invalid parameter",
          6: "incorrect state", 7: "in progress"}


def build_v1(vendor, cmd):
    # SOF, version=1, flags=0, payload length=0, vendor id, command id
    return bytes([0xFF, 0x01, 0x00, 0x00, vendor >> 8, vendor & 0xFF, cmd >> 8, cmd & 0xFF])


def build_v3_api(vendor):
    # GAIA v3 "Core: get API version" (feature 0, command 0)
    return bytes([0xFF, 0x03, 0x00, 0x00, vendor >> 8, vendor & 0xFF, 0x00, 0x00])


def parse_frames(buf: bytes):
    frames, i = [], 0
    while i + 8 <= len(buf):
        if buf[i] != 0xFF:
            i += 1
            continue
        plen = buf[i + 3]
        total = 8 + plen + (1 if buf[i + 2] & 1 else 0)
        if i + total > len(buf):
            break
        frames.append(dict(
            ver=buf[i + 1], vendor=(buf[i + 4] << 8) | buf[i + 5],
            cmd=(buf[i + 6] << 8) | buf[i + 7], payload=buf[i + 8:i + 8 + plen]))
        i += total
    return frames


def describe(f):
    ack = bool(f["cmd"] & 0x8000)
    base = f["cmd"] & 0x7FFF
    name = CMD_NAMES.get(base, f"command 0x{base:04X}")
    p = f["payload"]
    line = f"  v{f['ver']} vendor=0x{f['vendor']:04X} {'ACK ' if ack else ''}{name} payload={p.hex()}"
    if ack and p:
        line += f"  -> status: {STATUS.get(p[0], p[0])}"
        if p[0] == 0 and base == 0x0302 and len(p) >= 3:
            mv = (p[1] << 8) | p[2]
            if 2500 <= mv <= 4500:
                rough = max(0, min(100, round((mv - 3300) / 9)))
                line += f"\n     >>> battery voltage: {mv} mV  (very rough estimate ~{rough}%)"
            else:
                line += f"\n     >>> battery value: {mv} (raw)"
        if p[0] == 0 and base == 0x0300 and len(p) >= 3:
            line += f"\n     >>> GAIA API version {p[1]}.{p[2]}"
    return line


async def main_async(a):
    from winrt.windows.devices.bluetooth import BluetoothCacheMode, BluetoothDevice
    from winrt.windows.devices.enumeration import DeviceInformation
    from winrt.windows.networking.sockets import StreamSocket
    from winrt.windows.storage.streams import DataReader, DataWriter, InputStreamOptions

    selector = BluetoothDevice.get_device_selector_from_pairing_state(True)
    infos = await DeviceInformation.find_all_async_aqs_filter(selector)
    targets = [i for i in infos if a.name.lower() in (i.name or "").lower()]
    if not targets:
        print("No paired device matching", a.name, "->", [i.name for i in infos])
        return

    dev = await BluetoothDevice.from_id_async(targets[0].id)
    try:
        res = await dev.get_rfcomm_services_with_cache_mode_async(BluetoothCacheMode.UNCACHED)
    except (AttributeError, TypeError):
        res = await dev.get_rfcomm_services_async()
    svc = next((s for s in res.services if str(s.service_id.uuid).lower() == GAIA_UUID), None)
    if svc is None:
        print("GAIA service not found. Are the buds connected to the PC (and not the phone)?")
        return

    sock = StreamSocket()
    await asyncio.wait_for(
        sock.connect_async(svc.connection_host_name, svc.connection_service_name), 12)
    print(f"Connected to {targets[0].name} (GAIA channel)\n")

    reader = DataReader(sock.input_stream)
    reader.input_stream_options = InputStreamOptions.PARTIAL
    writer = DataWriter(sock.output_stream)
    rx = bytearray()

    async def pump():
        try:
            while True:
                n = await reader.load_async(256)
                if not n:
                    break
                buf = bytearray(reader.unconsumed_buffer_length)
                reader.read_bytes(buf)
                rx.extend(buf)
                print(f"    rx: {bytes(buf).hex()}")
        except Exception:  # noqa: BLE001  (socket closed)
            pass

    task = asyncio.create_task(pump())

    packets = []
    for vendor in VENDORS:
        packets.append((f"v3 get API version, vendor 0x{vendor:04X}", build_v3_api(vendor)))
        for cmd in (0x0300, 0x0302, 0x0301, 0x0304):
            packets.append((f"v1 {CMD_NAMES[cmd]}, vendor 0x{vendor:04X}", build_v1(vendor, cmd)))

    for label, pkt in packets:
        print(f"tx: {label}: {pkt.hex()}")
        try:
            writer.write_bytes(pkt)
            await writer.store_async()
        except Exception as e:  # noqa: BLE001
            print("    send failed:", repr(e))
            break
        await asyncio.sleep(a.wait)

    sock.close()
    await asyncio.sleep(0.2)
    task.cancel()

    print("\n=== Decoded replies ===")
    frames = parse_frames(bytes(rx))
    if not frames:
        print("No GAIA frames received." if not rx else f"Unparsed data: {bytes(rx).hex()}")
    for f in frames:
        print(describe(f))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="nord")
    ap.add_argument("--wait", type=float, default=1.5, help="seconds to wait after each command")
    asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    main()
