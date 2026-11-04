"""Check recovery when DHCP changes and LAN discovery cannot reach the ESP."""

import unittest
from unittest.mock import patch

from voice_hardware_assistant import (Frame, TRANSPORT_RESULT,
                                      refresh_wifi_host_from_usb)


class OneFrameReader:
    """Provide one board receipt without opening a serial device."""

    def __init__(self, payload: bytes) -> None:
        self.frame = Frame(TRANSPORT_RESULT, 0, payload)

    def next_frame(self) -> Frame:
        return self.frame


class WifiStatusRefreshTests(unittest.TestCase):
    def test_connected_board_replaces_stale_ip_hint(self) -> None:
        reader = OneFrameReader(b'{"ok":true,"status":{"connected":true,"ip":"10.200.130.204"}}')
        with patch("voice_hardware_assistant.write_port") as write, \
                patch("voice_hardware_assistant.remember_host", return_value=True) as remember:
            self.assertEqual(refresh_wifi_host_from_usb(reader, object()),
                             "10.200.130.204")
        write.assert_called_once_with(unittest.mock.ANY, b"W?\n")
        remember.assert_called_once_with("10.200.130.204")

    def test_disconnected_board_does_not_cache_ip(self) -> None:
        reader = OneFrameReader(b'{"ok":true,"status":{"connected":false,"ip":"0.0.0.0"}}')
        with patch("voice_hardware_assistant.write_port"), \
                patch("voice_hardware_assistant.remember_host") as remember:
            self.assertIsNone(refresh_wifi_host_from_usb(reader, object()))
        remember.assert_not_called()


if __name__ == "__main__":
    unittest.main()
