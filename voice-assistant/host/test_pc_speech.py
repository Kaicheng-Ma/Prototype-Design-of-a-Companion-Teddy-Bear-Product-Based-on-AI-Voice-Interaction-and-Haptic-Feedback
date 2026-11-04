"""Guard the difference between natural completion and user interruption."""

from pathlib import Path
import random
import struct
import tempfile
import time
import unittest
from unittest.mock import patch

from pc_speech import PcSpeaker
from voice_activity import SpeechDetector


class PcSpeakerTests(unittest.TestCase):
    def test_sample_aligned_late_playback_echo_is_suppressed(self) -> None:
        rng = random.Random(7)
        samples = tuple(rng.randrange(-1500, 1501) for _ in range(32000))
        speaker = PcSpeaker()
        now = time.monotonic()
        speaker.path = Path("active-playback.wav")
        speaker.started_at = now - 1.0
        speaker.ends_at = now + 2.0
        speaker.reference = samples
        speaker.reference_pcm = struct.pack(f"<{len(samples)}h", *samples)
        # The microphone hears a sample 750 ms behind the playback clock;
        # the former +/-400 ms, 20 ms grid could not find this exact echo.
        mic = struct.pack("<320h", *samples[4000:4320])
        echo, _ = speaker.echo_evidence(mic, now)
        self.assertTrue(echo)

    def test_sustained_unrelated_voice_can_still_barge_in(self) -> None:
        rng = random.Random(11)
        samples = tuple(rng.randrange(-1500, 1501) for _ in range(32000))
        speaker = PcSpeaker()
        now = time.monotonic()
        speaker.path = Path("active-playback.wav")
        speaker.started_at = now - 1.0
        speaker.ends_at = now + 2.0
        speaker.reference = samples
        speaker.reference_pcm = struct.pack(f"<{len(samples)}h", *samples)
        detector = SpeechDetector()
        mic = struct.pack("<320h", *(1200 if index % 4 < 2 else -1200
                                       for index in range(320)))
        starts = []
        for index in range(12):
            echo, minimum = speaker.echo_evidence(mic, now + index * 0.02)
            event = detector.feed(mic, suppress=echo, extra_minimum=minimum,
                                  start_frames=8)
            starts.append(event.started)
        self.assertEqual(sum(starts), 1)

    def test_natural_completion_never_sends_windows_stop(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reply.wav"
            path.write_bytes(b"test")
            speaker = PcSpeaker()
            with patch("pc_speech.reference_pcm", return_value=(b"\0\0" * 16000, 1.0)), \
                 patch("pc_speech.winsound.PlaySound") as play, \
                 patch("pc_speech.time.monotonic", return_value=10.0):
                speaker.start(path)
                self.assertTrue(speaker.playing)
                speaker.finish()
            self.assertEqual(play.call_count, 1)
            self.assertIsNone(speaker.path)
            self.assertFalse(path.exists())

    def test_barge_in_still_stops_playback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reply.wav"
            path.write_bytes(b"test")
            speaker = PcSpeaker()
            with patch("pc_speech.reference_pcm", return_value=(b"\0\0" * 16000, 1.0)), \
                 patch("pc_speech.winsound.PlaySound") as play:
                speaker.start(path)
                speaker.stop()
            self.assertEqual(play.call_count, 2)
            play.assert_called_with(None, 0)
            self.assertIsNone(speaker.path)


if __name__ == "__main__":
    unittest.main()
