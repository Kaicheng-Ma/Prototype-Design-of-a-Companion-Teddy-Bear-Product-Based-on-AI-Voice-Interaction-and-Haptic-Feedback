"""Locate this project's ESP32 TCP service on the same local network.

The packet contains no secrets. Broadcast can be blocked by campus Wi-Fi,
VPN routing, or host firewalls; callers must retain explicit IP and USB paths.
"""

from __future__ import annotations

import socket
import time


DISCOVERY_PORT = 3334
DISCOVERY_REQUEST = b"VOICE_ASSISTANT_DISCOVER_V1"
DISCOVERY_REPLY = b"VOICE_ASSISTANT_HERE_V1"


def discover_wifi_host(timeout: float = 1.5) -> str | None:
    """Return a responding LAN IPv4 address without waiting indefinitely."""
    deadline = time.monotonic() + timeout
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            probe.bind(("", 0))
            for destination in ("255.255.255.255", "127.0.0.1"):
                try:
                    probe.sendto(DISCOVERY_REQUEST, (destination, DISCOVERY_PORT))
                except OSError:
                    continue
            while time.monotonic() < deadline:
                probe.settimeout(max(0.01, deadline - time.monotonic()))
                try:
                    data, address = probe.recvfrom(128)
                except socket.timeout:
                    break
                if data == DISCOVERY_REPLY:
                    return address[0]
    except OSError:
        return None
    return None
