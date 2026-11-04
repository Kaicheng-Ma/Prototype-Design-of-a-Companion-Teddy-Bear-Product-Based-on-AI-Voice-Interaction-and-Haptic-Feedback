"""Local, training-free speech segmentation for 20 ms ESP32 microphone frames.

Energy thresholds adapt to quiet background noise. This is deliberately a
small VAD rather than a speech classifier: captured utterances still go to
English ASR, which decides whether they contain intelligible speech.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
import statistics
import struct


FRAME_SAMPLES = 320
FRAME_BYTES = FRAME_SAMPLES * 2
SAMPLE_RATE = 16000


@dataclass(frozen=True)
class VadEvent:
    """One frame's acoustic evidence and optional utterance boundary."""

    rms: float
    peak: int
    threshold: float
    started: bool = False
    completed: bytes | None = None


def frame_level(pcm: bytes) -> tuple[float, int]:
    """Calculate PCM16 RMS and peak without optional Python packages."""
    if len(pcm) != FRAME_BYTES:
        raise ValueError("Expected exactly one 20 ms PCM frame")
    samples = struct.unpack("<320h", pcm)
    return math.sqrt(sum(value * value for value in samples) / FRAME_SAMPLES), max(
        abs(value) for value in samples
    )


class SpeechDetector:
    """Keep pre-roll, detect speech, and end a turn after a natural pause."""

    def __init__(
        self,
        *,
        minimum_rms: float = 80.0,
        noise_multiplier: float = 3.0,
        silence_ms: int = 650,
        maximum_seconds: int = 15,
    ) -> None:
        self.minimum_rms = minimum_rms
        self.noise_multiplier = noise_multiplier
        self.silence_frames = max(1, math.ceil(silence_ms / 20))
        self.maximum_frames = maximum_seconds * 50
        self.noise_floor = 20.0
        self.pre_roll: deque[bytes] = deque(maxlen=15)
        self.active_frames: list[bytes] = []
        self.active = False
        self.candidate_frames = 0
        self.voiced_frames = 0
        self.quiet_frames = 0

    def reset(self) -> None:
        """Drop a damaged stream while retaining the measured room noise."""
        self.pre_roll.clear()
        self.active_frames.clear()
        self.active = False
        self.candidate_frames = 0
        self.voiced_frames = 0
        self.quiet_frames = 0

    def feed(self, pcm: bytes, *, suppress: bool = False, extra_minimum: float = 0.0,
             start_frames: int = 3) -> VadEvent:
        """Consume one frame; require more evidence during speaker playback."""
        rms, peak = frame_level(pcm)
        threshold = max(self.minimum_rms, self.noise_floor * self.noise_multiplier,
                        extra_minimum)
        voiced = rms >= threshold and peak >= threshold * 1.5 and not suppress

        if not self.active:
            self.pre_roll.append(pcm)
            if voiced:
                self.candidate_frames += 1
            else:
                self.candidate_frames = 0
                # Learn only likely room noise, not a passing voice or a loud click.
                if rms < max(100.0, self.noise_floor * 2.0):
                    self.noise_floor = max(8.0, 0.97 * self.noise_floor + 0.03 * rms)
            if self.candidate_frames >= start_frames:
                self.active = True
                self.active_frames = list(self.pre_roll)
                self.voiced_frames = self.candidate_frames
                self.quiet_frames = 0
                self.candidate_frames = 0
                return VadEvent(rms, peak, threshold, started=True)
            return VadEvent(rms, peak, threshold)

        self.active_frames.append(pcm)
        if voiced:
            self.voiced_frames += 1
            self.quiet_frames = 0
        else:
            self.quiet_frames += 1

        if self.quiet_frames >= self.silence_frames or len(self.active_frames) >= self.maximum_frames:
            # Reject clicks, short bumps, and clips too small for useful ASR.
            valid = self.voiced_frames >= 8 and len(self.active_frames) >= 25
            completed = b"".join(self.active_frames) if valid else None
            self.reset()
            return VadEvent(rms, peak, threshold, completed=completed)
        return VadEvent(rms, peak, threshold)


class MotorNoiseGuard:
    """Keep actuator startup and steady motor hum from becoming a new turn.

    The first 1.25 seconds contain the full-duty startup kick. Afterwards a
    short, bounded background sample raises the VAD threshold only while the
    motor runs; nearby speech still has to exceed that measured background.
    """

    STARTUP_SECONDS = 1.25

    def __init__(self) -> None:
        self.active = False
        self.intensity = 0
        self.started_at = 0.0
        self.deadline = float("inf")
        self.background: deque[float] = deque(maxlen=25)

    def start(self, now: float, intensity: int, duration_ms: int = 0) -> None:
        if not self.active or intensity != self.intensity:
            self.started_at = now
            self.background.clear()
        self.active = True
        self.intensity = intensity
        self.deadline = now + duration_ms / 1000 if duration_ms else float("inf")

    def stop(self) -> None:
        self.active = False
        self.background.clear()

    def assess(self, pcm: bytes, now: float, *, learn: bool) -> tuple[bool, float]:
        """Return startup suppression and a measured motor-noise RMS floor."""
        if not self.active:
            return False, 0.0
        if now >= self.deadline:
            self.stop()
            return False, 0.0
        if now - self.started_at < self.STARTUP_SECONDS:
            return True, 0.0
        rms, _ = frame_level(pcm)
        if learn:
            self.background.append(rms)
        floor = statistics.median(self.background) if len(self.background) >= 10 else 0.0
        return False, floor * 1.55
