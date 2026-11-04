"""Check that the revised start gate rejects low-level short interference."""

import struct
import unittest

from voice_activity import SpeechDetector
from voice_hardware_assistant import DEFAULT_VAD_RMS


class VadThresholdTests(unittest.TestCase):
    def test_below_floor_and_three_frame_click_do_not_start(self) -> None:
        detector = SpeechDetector(minimum_rms=DEFAULT_VAD_RMS)
        low_noise = struct.pack("<320h", *([90, -90] * 160))
        voice = struct.pack("<320h", *([180, -180] * 160))
        self.assertEqual(DEFAULT_VAD_RMS, 95)
        for _ in range(10):
            self.assertFalse(detector.feed(low_noise, start_frames=4).started)
        for _ in range(3):
            self.assertFalse(detector.feed(voice, start_frames=4).started)
        self.assertTrue(detector.feed(voice, start_frames=4).started)


if __name__ == "__main__":
    unittest.main()
