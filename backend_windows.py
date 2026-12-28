"""Windows Bluetooth backend using WinRT APIs with PowerShell fallbacks."""

import asyncio
import json
import subprocess
import sys
from typing import Any, Dict, List, Optional

try:
    import winrt.windows.devices.bluetooth as bt
    import winrt.windows.devices.bluetooth.rfcomm as rfcomm  # noqa: F401
    import winrt.windows.devices.enumeration as de
    import winrt.windows.networking.sockets as sockets
    import winrt.windows.storage.streams as streams
except ImportError:
    print("\n[!] Missing required WinRT dependencies.")
    print("Please install them using uv or pip:")
    print(
        "    uv pip install winrt-windows-devices-bluetooth "
        "winrt-windows-devices-bluetooth-rfcomm "
        "winrt-windows-devices-enumeration "
        "winrt-windows-networking-sockets "
        "winrt-windows-storage-streams\n"
    )
    sys.exit(1)

# Oppo / HeyMelody / OnePlus RFCOMM Service UUID
OPPO_RFCOMM_UUID = "{00001107-D102-11E1-9B23-00025B00A5A5}"

# Windows PnP Battery Percentage Property Key
WINDOWS_BATTERY_PKEY = "{104EA319-6EE2-4701-BD47-8DDBF425BBE5} 2"


class WinRTRfcommConnection:
    """Async RFCOMM connection wrapper around a WinRT StreamSocket."""

    def __init__(self, sock: Any):
        self._socket = sock
        self._writer = streams.DataWriter(sock.output_stream)
        self._reader = streams.DataReader(sock.input_stream)
        self._reader.input_stream_options = streams.InputStreamOptions.PARTIAL
        self.hello_done = False

    async def send(self, data: bytes) -> None:
        self._writer.write_bytes(data)
        await self._writer.store_async()

    async def recv(self, size: int = 1024, timeout: float = 0.8) -> bytes:
        try:
            loaded = await asyncio.wait_for(self._reader.load_async(size), timeout=timeout)
        except Exception:
            return b""
        if loaded <= 0:
            return b""
        return bytes(self._reader.read_byte() for _ in range(loaded))

    async def close(self) -> None:
        if self._socket is not None:
            try:
                self._socket.close()
            except Exception:
                pass
            self._socket = None


async def _get_paired_bluetooth_devices_winrt() -> List[Dict[str, Any]]:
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
                is_connected = (
                    bdev.connection_status == bt.BluetoothConnectionStatus.CONNECTED
                )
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


def _get_paired_bluetooth_devices_powershell() -> List[Dict[str, Any]]:
    """Enumerate paired Bluetooth devices using PowerShell PnP query (fallback)."""
    ps_cmd = (
        "Get-PnpDevice -Class Bluetooth | "
        'Where-Object { $_.InstanceId -like "BTHENUM\\DEV_*" } | '
        "Select-Object FriendlyName, InstanceId, Status | "
        "ConvertTo-Json"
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


async def list_paired_devices() -> List[Dict[str, Any]]:
    """Get paired devices: tries fast WinRT first, falls back to PowerShell."""
    devices = await _get_paired_bluetooth_devices_winrt()
    if devices:
        return devices
    return await asyncio.to_thread(_get_paired_bluetooth_devices_powershell)


async def open_rfcomm(
    address: str,
    channel: Optional[int] = None,
    hello_packet: Optional[bytes] = None,
    is_hello_reply: Any = None,
    split_frames: Any = None,
) -> Optional[WinRTRfcommConnection]:
    """Open an RFCOMM connection to the Oppo/HeyMelody service via WinRT."""
    del channel, hello_packet, is_hello_reply, split_frames
    mac_int = int(address.replace(":", "").replace("-", ""), 16)
    sock = None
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

        sock = sockets.StreamSocket()
        await asyncio.wait_for(
            sock.connect_async(
                target_service.connection_host_name,
                target_service.connection_service_name,
            ),
            timeout=5.0,
        )
        return WinRTRfcommConnection(sock)
    except Exception:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        return None


def system_battery(address: str) -> Optional[int]:
    """Retrieve Windows Hands-Free profile battery percentage from PnP properties."""
    mac_clean = address.replace(":", "").replace("-", "").upper()
    ps_cmd = (
        f'Get-PnpDevice -InstanceId "BTHENUM\\*" | Where-Object {{ $_.InstanceId -like "*{mac_clean}*" }} | '
        f'ForEach-Object {{ Get-PnpDeviceProperty -InstanceId $_.InstanceId -KeyName "{WINDOWS_BATTERY_PKEY}" -ErrorAction SilentlyContinue }} | '
        "Where-Object { $_.Data -ne $null } | Select-Object -ExpandProperty Data -First 1"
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
