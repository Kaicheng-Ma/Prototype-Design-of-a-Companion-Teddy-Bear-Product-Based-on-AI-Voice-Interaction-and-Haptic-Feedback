"""Loopback check for the Wi-Fi byte-stream adapter and existing frame reader."""

import socket
import struct
import threading
import unittest
import zlib

from socket_port import SocketPort
from voice_hardware_assistant import FrameReader, HELLO


def cobs(payload: bytes) -> bytes:
    """Encode a synthetic board HELLO for an end-to-end local socket check."""
    output = bytearray(b"\x00")
    marker = 0
    code = 1
    for value in payload:
        if value == 0 or code == 255:
            output[marker] = code
            marker = len(output)
            output.append(0)
            code = 1
        if value:
            output.append(value)
            code += 1
    output[marker] = code
    return bytes(output) + b"\x00"


class SocketPortTests(unittest.TestCase):
    def test_existing_frame_reader_receives_tcp_hello(self) -> None:
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port_number = listener.getsockname()[1]
        received = []

        def board() -> None:
            with listener:
                connection, _ = listener.accept()
                with connection:
                    received.append(connection.recv(4))
                    header = struct.pack("<BBHH", 2, HELLO, 0, 4) + b"TEST"
                    frame = cobs(header + struct.pack("<I", zlib.crc32(header)))
                    connection.sendall(frame[:3])
                    connection.sendall(frame[3:])

        thread = threading.Thread(target=board)
        thread.start()
        with SocketPort("127.0.0.1", port_number) as connection:
            self.assertEqual(connection.write(b"H\n"), 2)
            frame = FrameReader(connection).next_frame()
            self.assertIsNotNone(frame)
            self.assertEqual((frame.kind, frame.payload), (HELLO, b"TEST"))
        thread.join(timeout=3)
        self.assertEqual(received, [b"H\n"])


if __name__ == "__main__":
    unittest.main()
