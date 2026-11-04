"""Small socket adapter for the assistant's existing framed USB byte stream."""

from __future__ import annotations

import socket


class SocketPort:
    """Present read/write/in_waiting like pyserial without changing the protocol."""

    def __init__(self, host: str, port: int = 3333,
                 connect_timeout: float = 7) -> None:
        self.socket = socket.create_connection((host, port), timeout=connect_timeout)
        self.socket.settimeout(0.2)

    @property
    def in_waiting(self) -> int:
        # Receive full TCP chunks; one-byte socket reads cannot sustain 50 fps.
        # A bounded read blocks for at most 200 ms, just as the USB port does.
        return 4096

    def read(self, count: int) -> bytes:
        try:
            payload = self.socket.recv(max(1, count))
        except socket.timeout:
            return b""
        if not payload:
            raise ConnectionError("ESP32 Wi-Fi connection closed")
        return payload

    def write(self, payload: bytes) -> int:
        self.socket.sendall(payload)
        return len(payload)

    def close(self) -> None:
        self.socket.close()

    def __enter__(self) -> "SocketPort":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
