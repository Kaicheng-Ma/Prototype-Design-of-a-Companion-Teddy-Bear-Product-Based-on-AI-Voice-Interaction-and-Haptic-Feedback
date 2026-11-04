"""Exercise the Wi-Fi-first LAN discovery exchange without real credentials."""

import socket
import threading
import unittest

from transport_discovery import (DISCOVERY_PORT, DISCOVERY_REPLY,
                                 DISCOVERY_REQUEST, discover_wifi_host)


class TransportDiscoveryTests(unittest.TestCase):
    def test_local_responder_is_discovered(self) -> None:
        ready = threading.Event()
        received: list[bytes] = []

        def responder() -> None:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
                server.bind(("127.0.0.1", DISCOVERY_PORT))
                server.settimeout(2)
                ready.set()
                data, address = server.recvfrom(128)
                received.append(data)
                server.sendto(DISCOVERY_REPLY, address)

        thread = threading.Thread(target=responder)
        thread.start()
        self.assertTrue(ready.wait(2))
        self.assertEqual(discover_wifi_host(timeout=1), "127.0.0.1")
        thread.join(timeout=2)
        self.assertEqual(received, [DISCOVERY_REQUEST])


if __name__ == "__main__":
    unittest.main()
