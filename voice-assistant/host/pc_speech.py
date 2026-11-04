"""Offline Piper English speech output with explicit barge-in stop.

Piper synthesizes a temporary WAV. winsound plays it asynchronously while the
ESP32 microphone remains live. Reference correlation suppresses likely
speaker echo; a nearby new voice can still trigger barge-in.
"""

from __future__ import annotations

import audioop
import math
import os
import sys
from pathlib import Path
import struct
import subprocess
import time
import wave
import winsound

from voice_activity import FRAME_BYTES, SAMPLE_RATE, frame_level


def synthesize_english(text: str, output: Path) -> Path:
    """Run the installed local Piper voice without any cloud TTS request."""
    python = Path(os.getenv("PIPER_PYTHON",
                                 str(Path(sys.executable))))
    model = Path(os.getenv("PIPER_MODEL",
                                str(Path(__file__).resolve().parents[1] / "models" / "en_US-lessac-medium.onnx")))
    if not python.is_file() or not model.is_file():
        raise RuntimeError("Piper English voice is missing; check PIPER_PYTHON and PIPER_MODEL")
    result = subprocess.run(
        [str(python), "-m", "piper", "-m", str(model), "-f", str(output)],
        input=text, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=35, check=False,
    )
    if result.returncode != 0 or not output.is_file():
        raise RuntimeError("Local Piper English speech synthesis failed")
    return output


def reference_pcm(path: Path) -> tuple[bytes, float]:
    """Convert the generated WAV to the microphone's 16 kHz mono format."""
    with wave.open(str(path), "rb") as audio:
        channels = audio.getnchannels()
        width = audio.getsampwidth()
        rate = audio.getframerate()
        duration = audio.getnframes() / rate
        data = audio.readframes(audio.getnframes())
    if channels not in (1, 2) or width not in (1, 2):
        raise RuntimeError("Windows voice produced an unsupported WAV")
    if width == 1:
        data = audioop.lin2lin(data, 1, 2)
    if channels == 2:
        data = audioop.tomono(data, 2, 0.5, 0.5)
    if rate != SAMPLE_RATE:
        data, _ = audioop.ratecv(data, 2, 1, rate, SAMPLE_RATE, None)
    return data, duration


class PcSpeaker:
    """Play one English response and distinguish probable playback echo."""

    def __init__(self) -> None:
        self.path: Path | None = None
        self.started_at = 0.0
        self.ends_at = 0.0
        self.reference: tuple[int, ...] = ()
        self.reference_pcm = b""
        self.echo_floor = 0.0
        self.last_echo_at = float("-inf")

    @property
    def playing(self) -> bool:
        return self.path is not None and time.monotonic() < self.ends_at

    def start(self, path: Path) -> None:
        """Start asynchronous playback so mic reads never pause for TTS."""
        self.stop()
        pcm, duration = reference_pcm(path)
        self.reference = struct.unpack(f"<{len(pcm) // 2}h", pcm)
        self.reference_pcm = pcm
        self.path = path
        self.echo_floor = 0.0
        self.last_echo_at = float("-inf")
        winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC |
                           winsound.SND_NODEFAULT)
        # Start the clock after Windows accepts playback. Live measurement on
        # this PC found about 0.75 s of speaker-to-microphone lag; allow a
        # larger tail before retiring echo protection and the WAV file.
        self.started_at = time.monotonic()
        self.ends_at = self.started_at + duration + 1.5

    def finish(self) -> None:
        """Retire a naturally completed reply without issuing a stop command.

        The WAV duration is only an estimate of speaker completion. Calling
        PlaySound(None, 0) at that time clipped the last spoken word on some
        Windows devices, so only an actual barge-in may stop playback.
        """
        if self.path is not None:
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass
        self.path = None
        self.reference = ()
        self.reference_pcm = b""
        self.echo_floor = 0.0
        self.last_echo_at = float("-inf")

    def stop(self) -> None:
        """Stop sound only for explicit interruption, replacement, or exit."""
        if self.path is not None:
            winsound.PlaySound(None, 0)
        self.finish()

    def echo_evidence(self, microphone_pcm: bytes, now: float) -> tuple[bool, float]:
        """Match speaker echo at sample precision across the observed USB delay.

        A former 20 ms search grid limited to 400 ms missed real playback
        arriving about 750 ms late, allowing the VAD to stop the TTS itself.
        `findfit` performs the broad alignment in C; the normalized score
        then rejects unrelated speech before any short echo hangover applies.
        """
        if not self.playing or len(microphone_pcm) != FRAME_BYTES:
            return False, 0.0
        mic = struct.unpack("<320h", microphone_pcm)
        mic_energy = sum(value * value for value in mic)
        if mic_energy == 0:
            return False, 180.0
        expected = int((now - self.started_at) * SAMPLE_RATE)
        first = max(0, expected - int(1.2 * SAMPLE_RATE))
        last = min(len(self.reference), expected + int(0.2 * SAMPLE_RATE) + 320)
        best = 0.0
        if last - first >= 320:
            window = self.reference_pcm[first * 2:last * 2]
            offset, _ = audioop.findfit(window, microphone_pcm)
            segment = self.reference[first + offset:first + offset + 320]
            energy = sum(value * value for value in segment)
            if energy:
                dot = sum(a * b for a, b in zip(mic, segment))
                best = abs(dot) / math.sqrt(mic_energy * energy)
        rms, _ = frame_level(microphone_pcm)
        echo = best >= 0.52
        if echo:
            self.echo_floor = max(rms, self.echo_floor * 0.95)
            self.last_echo_at = now
        # A few mic frames between good matches can still be echo. Suppress
        # only a short gap and let a sustained nearby voice break through.
        recent_echo = now - self.last_echo_at <= 0.08 and rms <= max(180.0, self.echo_floor * 1.2)
        return echo or recent_echo, 180.0
