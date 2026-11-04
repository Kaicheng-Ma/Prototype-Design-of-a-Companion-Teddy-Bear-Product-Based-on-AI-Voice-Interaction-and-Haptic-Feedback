"""Measure whether the PC's own English voice trips the current barge-in VAD.

This opens the ESP microphone stream and PC speaker without calling cloud APIs
or changing any hardware outputs. It reports detections instead of stopping
audio, so a false interruption can be identified without clipping the sample.
"""

from __future__ import annotations

import argparse
import audioop
import math
from pathlib import Path
import struct
import tempfile
import time

import serial

from pc_speech import PcSpeaker, synthesize_english
from voice_activity import SpeechDetector
from voice_hardware_assistant import (AUDIO_DATA, AUDIO_START, FrameReader,
                                      get_device_state, validated_pcm_frame,
                                      wait_for_hello)


SAMPLE_TEXT = (
    "Absolutely! I can help with that. The main light is now blue, and if you "
    "would like a softer atmosphere later, just ask me to lower the brightness. "
    "I am here whenever you need me."
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure false barge-in from PC playback")
    parser.add_argument("--port", default="COM6")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="voice-echo-check-") as directory:
        wav_path = synthesize_english(SAMPLE_TEXT, Path(directory) / "sample.wav")
        speaker = PcSpeaker()
        detector = SpeechDetector()
        with serial.Serial(args.port, 115200, timeout=0.2, write_timeout=3) as port:
            reader = FrameReader(port)
            wait_for_hello(reader, port)
            get_device_state(reader, port)
            port.write(b"S\n")
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                frame = reader.next_frame()
                if frame is not None and frame.kind == AUDIO_START:
                    break
            else:
                raise RuntimeError("ESP microphone stream did not start")
            sequence = 0
            speaker.start(wav_path)
            reference = struct.pack(f"<{len(speaker.reference)}h", *speaker.reference)
            print(f"Playing {len(speaker.reference) / 16000:.2f}s of English; "
                  "please stay quiet during this diagnostic.", flush=True)
            frames = echoed = starts = loud = 0
            first_start: float | None = None
            highest_rms = 0.0
            recorded: list[tuple[float, bytes, float]] = []
            started_at: list[float] = []
            try:
                while time.monotonic() < speaker.ends_at + 0.2:
                    frame = reader.next_frame()
                    if frame is None or frame.kind != AUDIO_DATA:
                        continue
                    pcm = validated_pcm_frame(frame, sequence)
                    sequence = (sequence + 1) & 0xFFFF
                    now = time.monotonic()
                    echo, minimum = speaker.echo_evidence(pcm, now)
                    event = detector.feed(pcm, suppress=echo, extra_minimum=minimum,
                                          start_frames=8 if speaker.playing else 3)
                    frames += 1
                    echoed += int(echo)
                    loud += int(event.rms >= event.threshold)
                    highest_rms = max(highest_rms, event.rms)
                    if event.rms >= 80:
                        recorded.append((now - speaker.started_at, pcm, event.rms))
                    if event.started and speaker.playing:
                        starts += 1
                        started_at.append(now - speaker.started_at)
                        if first_start is None:
                            first_start = now - speaker.started_at
            finally:
                port.write(b"P\n")
                speaker.finish()
            print(f"Frames={frames}, echo_matches={echoed}, loud_frames={loud}, "
                  f"false_speech_starts={starts}, first_start_s={first_start}, "
                  f"highest_rms={highest_rms:.0f}", flush=True)
            # The live echo detector samples delay in 20 ms jumps. Check a
            # finer, sample-aligned match offline to see whether it missed
            # the same playback that the microphone actually captured.
            best_score = 0.0
            best_delay = None
            strong_matches = 0
            medium_matches = 0
            scored_starts: list[tuple[float, float]] = []
            for elapsed, mic_pcm, mic_rms in recorded:
                expected = int(elapsed * 16000)
                begin = max(0, expected - 16000)
                end = min(len(reference) // 2, expected + 3200)
                if end - begin < 320:
                    continue
                window = reference[begin * 2:end * 2]
                offset, _ = audioop.findfit(window, mic_pcm)
                segment = window[offset * 2:(offset + 320) * 2]
                x = struct.unpack("<320h", mic_pcm)
                y = struct.unpack("<320h", segment)
                energy = sum(value * value for value in y)
                if not energy:
                    continue
                score = abs(sum(a * b for a, b in zip(x, y))) / math.sqrt(
                    sum(value * value for value in x) * energy)
                strong_matches += int(score >= 0.65)
                medium_matches += int(score >= 0.5)
                if any(abs(elapsed - start) < 0.03 for start in started_at):
                    scored_starts.append((elapsed, score))
                if score > best_score:
                    best_score = score
                    best_delay = (begin + offset - expected) / 16000
            print(f"Offline sample-aligned best correlation={best_score:.3f}, "
                  f"delay_s={best_delay}; inspected {len(recorded)} audible frames; "
                  f"matches>=0.65: {strong_matches}, >=0.5: {medium_matches}; "
                  f"scores_at_false_starts={scored_starts}.",
                  flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
