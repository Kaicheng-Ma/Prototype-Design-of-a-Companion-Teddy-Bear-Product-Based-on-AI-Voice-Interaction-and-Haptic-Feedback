"""Offline USB regression for the GPIO13 assistant switch protocol.

This exercises the same B commands used by the terminal and button status
events. It never calls Qwen or moves an actuator; close other COM6 owners.
"""

from __future__ import annotations

import argparse
import json
import time

import serial

from voice_hardware_assistant import (
    AUDIO_DATA, AUDIO_START, ASSISTANT_MODE, FrameReader, wait_for_hello,
)


def wait_mode(reader: FrameReader, expected: bool, timeout: float = 5) -> None:
    """Accept only the requested board state, ignoring stale audio frames."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        frame = reader.next_frame()
        if frame is not None and frame.kind == ASSISTANT_MODE:
            mode = json.loads(frame.payload)
            if mode.get("enabled") is expected:
                print("Mode:", mode)
                return
    raise TimeoutError(f"Board did not report assistant enabled={expected}")


def expect_audio(reader: FrameReader, seconds: float) -> int:
    """Check that resumed microphone packets arrive after AUDIO_START."""
    deadline = time.monotonic() + seconds
    started = False
    count = 0
    while time.monotonic() < deadline:
        frame = reader.next_frame()
        if frame is None:
            continue
        if frame.kind == AUDIO_START:
            started = True
        elif frame.kind == AUDIO_DATA and started:
            count += 1
    if count < 25:
        raise AssertionError(f"Expected live audio after ON, got {count} packets")
    return count


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", default="COM6")
    args = parser.parse_args()
    with serial.Serial(args.port, 115200, timeout=0.2, write_timeout=3) as port:
        reader = FrameReader(port)
        wait_for_hello(reader, port)
        # A warm OLED probe occurs after the first three seconds of boot.
        time.sleep(4)
        hello = wait_for_hello(reader, port)
        print("OLED:", "ready" if "oled=ready" in hello else "missing")
        port.write(b"B0\nS\n")
        wait_mode(reader, False)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            frame = reader.next_frame()
            if frame is not None and frame.kind == AUDIO_DATA:
                raise AssertionError("Audio streamed while assistant was OFF")
        port.write(b"B1\n")
        wait_mode(reader, True)
        print("Audio packets after ON:", expect_audio(reader, 2))
        port.write(b"B0\n")
        wait_mode(reader, False)
        port.write(b"B1\n")
        wait_mode(reader, True)
        print("Audio packets after second ON:", expect_audio(reader, 2))
        port.write(b"B0\nP\n")
        wait_mode(reader, False)
    print("PASS: OLED probe, OFF/ON audio gating, and second ON restart")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
