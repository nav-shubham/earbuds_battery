"""Linux Bluetooth backend using BlueZ (busctl), sdptool, and stdlib RFCOMM sockets."""

import asyncio
import json
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

if not hasattr(socket, "AF_BLUETOOTH"):
    print(
        "\n[!] This Python interpreter lacks socket.AF_BLUETOOTH support.\n"
        "Please run using the launcher script (which uses /usr/bin/python3):\n"
        "    sh run.sh\n",
        file=sys.stderr,
    )
    sys.exit(1)

OPPO_RFCOMM_UUID = "00001107-d102-11e1-9b23-00025b00a5a5"
CHANNEL_CACHE_PATH = Path.home() / ".cache" / "earbud-battery" / "channels.json"
RFCOMM_TIMEOUT = 5.0

# Keep the most recent BlueZ snapshot so system_battery() can reuse the same
# busctl output fetched during list_paired_devices() when available.
_last_battery_map: Dict[str, Optional[int]] = {}


def _prop(iface: Dict[str, Any], key: str, default: Any = None) -> Any:
    entry = iface.get(key)
    if isinstance(entry, dict) and "data" in entry:
        return entry["data"]
    return default


def _get_managed_objects() -> Dict[str, Any]:
    """Query BlueZ ObjectManager via busctl and return the managed objects map."""
    try:
        out = subprocess.check_output(
            [
                "busctl",
                "--system",
                "--json=short",
                "call",
                "org.bluez",
                "/",
                "org.freedesktop.DBus.ObjectManager",
                "GetManagedObjects",
            ],
            text=True,
            errors="ignore",
            timeout=10,
        )
        payload = json.loads(out)
        data = payload.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            return data[0]
    except Exception:
        pass
    return {}


def _list_paired_devices_sync() -> List[Dict[str, Any]]:
    objects = _get_managed_objects()
    devices: List[Dict[str, Any]] = []
    battery_map: Dict[str, Optional[int]] = {}

    for _path, ifaces in objects.items():
        if not isinstance(ifaces, dict):
            continue
        dev = ifaces.get("org.bluez.Device1")
        if not isinstance(dev, dict):
            continue

        address = _prop(dev, "Address")
        if not address:
            continue
        mac = str(address).upper()

        bat_iface = ifaces.get("org.bluez.Battery1")
        pct: Optional[int] = None
        if isinstance(bat_iface, dict):
            raw_pct = _prop(bat_iface, "Percentage")
            if isinstance(raw_pct, int):
                pct = raw_pct
        battery_map[mac] = pct

        paired = bool(_prop(dev, "Paired", False))
        if not paired:
            continue

        alias = _prop(dev, "Alias") or _prop(dev, "Name") or "Unknown Bluetooth Device"
        connected = bool(_prop(dev, "Connected", False))
        raw_uuids = _prop(dev, "UUIDs", []) or []
        uuids = [str(u).lower() for u in raw_uuids]

        devices.append({
            "name": str(alias),
            "mac": mac,
            "mac_int": int(mac.replace(":", ""), 16),
            "status": "OK" if connected else "Disconnected",
            "paired": paired,
            "connected": connected,
            "uuids": uuids,
        })

    _last_battery_map.clear()
    _last_battery_map.update(battery_map)
    return devices


async def list_paired_devices() -> List[Dict[str, Any]]:
    """Enumerate paired Bluetooth devices from BlueZ via busctl."""
    return await asyncio.to_thread(_list_paired_devices_sync)


def system_battery(address: str) -> Optional[int]:
    """Return BlueZ org.bluez.Battery1 Percentage for address, or None if absent."""
    mac = address.upper().replace("-", ":")
    if mac in _last_battery_map:
        return _last_battery_map[mac]

    objects = _get_managed_objects()
    for _path, ifaces in objects.items():
        if not isinstance(ifaces, dict):
            continue
        dev = ifaces.get("org.bluez.Device1")
        if not isinstance(dev, dict):
            continue
        dev_addr = str(_prop(dev, "Address", "")).upper()
        if dev_addr != mac:
            continue
        bat_iface = ifaces.get("org.bluez.Battery1")
        if isinstance(bat_iface, dict):
            raw_pct = _prop(bat_iface, "Percentage")
            if isinstance(raw_pct, int):
                return raw_pct
        return None
    return None


# =============================================================================
# CHANNEL CACHE & SDP DISCOVERY
# =============================================================================

def _load_channel_cache() -> Dict[str, int]:
    try:
        data = json.loads(CHANNEL_CACHE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                str(k).upper(): int(v)
                for k, v in data.items()
                if isinstance(v, int) and 1 <= v <= 30
            }
    except Exception:
        pass
    return {}


def _save_channel_cache(cache: Dict[str, int]) -> None:
    try:
        CHANNEL_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        CHANNEL_CACHE_PATH.write_text(
            json.dumps(cache, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    except Exception:
        pass


def _cache_channel(mac: str, channel: int) -> None:
    cache = _load_channel_cache()
    cache[mac.upper()] = channel
    _save_channel_cache(cache)


def _discard_cached_channel(mac: str) -> None:
    cache = _load_channel_cache()
    if cache.pop(mac.upper(), None) is not None:
        _save_channel_cache(cache)


def _discover_channel_sdptool(mac: str) -> Optional[int]:
    """Use `sdptool records <MAC>` (if installed) to find the RFCOMM channel."""
    if not shutil.which("sdptool"):
        return None
    try:
        out = subprocess.check_output(
            ["sdptool", "records", mac],
            text=True,
            errors="ignore",
            timeout=15,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return None

    # Split SDP records by blank lines and match the record containing our UUID.
    for block in re.split(r"\n\s*\n", out):
        if OPPO_RFCOMM_UUID not in block.lower():
            continue
        match = re.search(r'"RFCOMM"[^\n]*\n\s*Channel:\s*(\d+)', block, re.IGNORECASE)
        if not match:
            match = re.search(r"\bChannel:\s*(\d+)", block, re.IGNORECASE)
        if match:
            ch = int(match.group(1))
            if 1 <= ch <= 30:
                return ch
    return None


# =============================================================================
# RFCOMM SOCKET CONNECTION
# =============================================================================

class LinuxRfcommConnection:
    """Async-friendly wrapper around a blocking stdlib RFCOMM socket."""

    def __init__(self, sock: socket.socket, channel: int, hello_done: bool = False):
        self._sock: Optional[socket.socket] = sock
        self.channel = channel
        self.hello_done = hello_done

    async def send(self, data: bytes) -> None:
        sock = self._sock
        if sock is None:
            raise OSError("Socket is closed")
        await asyncio.to_thread(sock.sendall, data)

    def _recv_sync(self, size: int, timeout: float) -> bytes:
        sock = self._sock
        if sock is None:
            return b""
        sock.settimeout(timeout)
        try:
            return sock.recv(size)
        except socket.timeout:
            return b""
        except OSError:
            return b""

    async def recv(self, size: int = 1024, timeout: float = 0.8) -> bytes:
        return await asyncio.to_thread(self._recv_sync, size, timeout)

    def _close_sync(self) -> None:
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    async def close(self) -> None:
        await asyncio.to_thread(self._close_sync)


def _try_connect_and_hello(
    mac: str,
    ch: int,
    hello_packet: Optional[bytes],
    is_hello_reply: Optional[Callable[[bytes], bool]],
    split_frames: Optional[Callable[[bytearray], List[bytes]]],
    verify_hello: bool,
    hello_timeout: float = 1.5,
) -> Optional[LinuxRfcommConnection]:
    """Connect to (mac, ch) and optionally verify a valid HELLO reply."""
    sock: Optional[socket.socket] = None
    keep_open = False
    try:
        sock = socket.socket(
            socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM
        )
        sock.settimeout(RFCOMM_TIMEOUT)
        sock.connect((mac, ch))

        hello_done = False
        if verify_hello and hello_packet and is_hello_reply and split_frames:
            sock.sendall(hello_packet)
            deadline = time.monotonic() + hello_timeout
            buf = bytearray()
            while time.monotonic() < deadline:
                remaining = max(0.1, deadline - time.monotonic())
                sock.settimeout(min(0.6, remaining))
                try:
                    chunk = sock.recv(1024)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                buf.extend(chunk)
                for frame in split_frames(buf):
                    if is_hello_reply(frame):
                        hello_done = True
                        break
                if hello_done:
                    break
            if not hello_done:
                return None

        sock.settimeout(RFCOMM_TIMEOUT)
        keep_open = True
        return LinuxRfcommConnection(sock, ch, hello_done=hello_done)
    except Exception:
        return None
    finally:
        if sock is not None and not keep_open:
            try:
                sock.close()
            except Exception:
                pass


def _open_rfcomm_sync(
    address: str,
    channel: Optional[int],
    hello_packet: Optional[bytes],
    is_hello_reply: Optional[Callable[[bytes], bool]],
    split_frames: Optional[Callable[[bytearray], List[bytes]]],
) -> Optional[LinuxRfcommConnection]:
    mac = address.upper().replace("-", ":")

    # 1. Explicit --channel N
    if channel is not None:
        conn = _try_connect_and_hello(
            mac,
            channel,
            hello_packet,
            is_hello_reply,
            split_frames,
            verify_hello=False,
        )
        if conn is not None:
            _cache_channel(mac, channel)
            return conn
        return None

    tried = set()

    # 2. Cached channel
    cached = _load_channel_cache().get(mac)
    if cached is not None:
        tried.add(cached)
        conn = _try_connect_and_hello(
            mac,
            cached,
            hello_packet,
            is_hello_reply,
            split_frames,
            verify_hello=True,
            hello_timeout=2.0,
        )
        if conn is not None:
            return conn
        # Cached channel failed; discard and rediscover.
        _discard_cached_channel(mac)

    # 3. sdptool records <MAC>
    sdp_ch = _discover_channel_sdptool(mac)
    if sdp_ch is not None and sdp_ch not in tried:
        tried.add(sdp_ch)
        conn = _try_connect_and_hello(
            mac,
            sdp_ch,
            hello_packet,
            is_hello_reply,
            split_frames,
            verify_hello=True,
            hello_timeout=2.0,
        )
        if conn is not None:
            _cache_channel(mac, sdp_ch)
            return conn

    # 4. Probe channels 1..30
    for ch in range(1, 31):
        if ch in tried:
            continue
        conn = _try_connect_and_hello(
            mac,
            ch,
            hello_packet,
            is_hello_reply,
            split_frames,
            verify_hello=True,
            hello_timeout=1.2,
        )
        if conn is not None:
            _cache_channel(mac, ch)
            return conn

    return None


async def open_rfcomm(
    address: str,
    channel: Optional[int] = None,
    hello_packet: Optional[bytes] = None,
    is_hello_reply: Optional[Callable[[bytes], bool]] = None,
    split_frames: Optional[Callable[[bytearray], List[bytes]]] = None,
) -> Optional[LinuxRfcommConnection]:
    """Open an RFCOMM connection using --channel, cache, sdptool, or probing 1-30."""
    return await asyncio.to_thread(
        _open_rfcomm_sync, address, channel, hello_packet, is_hello_reply, split_frames
    )
