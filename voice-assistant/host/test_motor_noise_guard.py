"""Check that steady actuator noise does not consume the speech reply."""

import struct
import unittest

from voice_activity import MotorNoiseGuard, SpeechDetector


def frame(level: int) -> bytes:
    """Make a deterministic 20 ms oscillation with a known RMS magnitude."""
    peak = int(level * 1.42)
    return struct.pack("<320h", *(peak if index % 2 else 0
                                   for index in range(320)))


class MotorNoiseGuardTests(unittest.TestCase):
    def test_startup_and_steady_hum_do_not_start_a_turn(self) -> None:
        guard = MotorNoiseGuard()
        detector = SpeechDetector()
        guard.start(0.0, 100)
        starts = 0
        for index in range(125):
            now = index * 0.02
            pcm = frame(90)
            suppress, minimum = guard.assess(pcm, now, learn=True)
            starts += detector.feed(pcm, suppress=suppress,
                                    extra_minimum=minimum).started
        self.assertEqual(starts, 0)
        self.assertGreater(minimum, 100)

        # A nearer voice still rises above the measured motor background.
        for index in range(8):
            pcm = frame(400)
            suppress, minimum = guard.assess(pcm, 2.6 + index * 0.02,
                                             learn=False)
            starts += detector.feed(pcm, suppress=suppress,
                                    extra_minimum=minimum).started
        self.assertEqual(starts, 1)

    def test_timed_motor_guard_expires_without_an_off_receipt(self) -> None:
        guard = MotorNoiseGuard()
        guard.start(10.0, 40, duration_ms=800)
        self.assertTrue(guard.assess(frame(90), 10.2, learn=True)[0])
        self.assertEqual(guard.assess(frame(90), 10.9, learn=True), (False, 0.0))
        self.assertFalse(guard.active)


if __name__ == "__main__":
    unittest.main()
