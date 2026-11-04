"""Protect physical output state from an automatic transport retry."""

import unittest

from voice_hardware_assistant import connection_setup_policy


class ConnectionLifecycleTests(unittest.TestCase):
    def test_first_attach_resets_outputs_and_sets_requested_mode(self) -> None:
        self.assertEqual(connection_setup_policy(False, False), (True, b"B1\n"))
        self.assertEqual(connection_setup_policy(False, True), (True, b"B0\n"))

    def test_reconnect_keeps_outputs_and_queries_existing_button_mode(self) -> None:
        self.assertEqual(connection_setup_policy(True, False), (False, b"B?\n"))
        self.assertEqual(connection_setup_policy(True, True), (False, b"B?\n"))


if __name__ == "__main__":
    unittest.main()
