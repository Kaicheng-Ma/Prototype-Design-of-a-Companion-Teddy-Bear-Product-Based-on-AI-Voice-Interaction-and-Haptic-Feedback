"""Cloud-free ESP speaker check while the INMP441 microphone keeps streaming."""

from __future__ import annotations

import argparse
from pathlib import Path
import tempfile
import time

import serial

from esp_speech import EspSpeaker
from pc_speech import synthesize_english
from voice_hardware_assistant import (AUDIO_DATA, ERROR, FrameReader,
                                      wait_for_hello, write_port)


def main() -> int:
    parser = argparse.ArgumentParser(description="Test ESP32 speaker and live microphone")
    parser.add_argument("--port", default="COM6")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="esp-speaker-check-") as temporary:
        wav = synthesize_english("Hello! This voice is playing through the ESP speaker.",
                                 Path(temporary) / "speaker-check.wav")
        with serial.Serial(args.port, 115200, timeout=0.2, write_timeout=3) as port:
            reader = FrameReader(port)
            wait_for_hello(reader, port)
            write_port(port, b"S\n")
            speaker = EspSpeaker(lambda packet: write_port(port, packet))
            speaker.start(wav)
            frames = 0
            deadline = time.monotonic() + 9
            try:
                while time.monotonic() < deadline:
                    frame = reader.next_frame()
                    if frame is not None and frame.kind == AUDIO_DATA:
                        frames += 1
                    elif frame is not None and frame.kind == ERROR:
                        print("Device error:", frame.payload.decode("ascii", "replace"))
                    if not speaker.playing and frames >= 100:
                        break
            finally:
                speaker.stop()
            print(f"Speaker check finished; microphone frames received: {frames}")
            return 0 if frames >= 100 else 1


if __name__ == "__main__":
    raise SystemExit(main())
