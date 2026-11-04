"""Run one bounded L9110S motor pulse without unlocking normal fan commands.

The ESP firmware enforces the one-shot duration independently of this host.
This reports control acknowledgements, not a measured motor rotation or current.
"""

from __future__ import annotations

import argparse
import json
import math
import struct
import threading
import time

import serial

from check_actuators import exchange
from voice_hardware_assistant import (AUDIO_DATA, AUDIO_START, FrameReader,
                                      ProtocolError, get_device_state, wait_for_hello,
                                      write_port)


def play_test_tone(port: serial.Serial, errors: list[str]) -> None:
    """Feed a moderate three-second tone into I2S0 during the motor probe."""
    try:
        started = time.monotonic()
        for index in range(150):
            deadline = started + index * 0.02
            time.sleep(max(0.0, deadline - time.monotonic()))
            # Fixed 20 ms PCM frames match the normal ESP speaker transport.
            pcm = b"".join(struct.pack("<h", int(3500 * math.sin(
                2 * math.pi * 440 * (index * 320 + sample) / 16000)))
                for sample in range(320))
            packet = b"A" + pcm
            if write_port(port, packet) != len(packet):
                raise OSError("Incomplete speaker PCM packet")
    except (OSError, serial.SerialException) as exc:
        errors.append(str(exc))


def main() -> int:
    parser = argparse.ArgumentParser(description="One-shot bounded fan logic probe")
    parser.add_argument("--port", default="COM6")
    parser.add_argument("--low", action="store_true",
                        help="400 ms start kick followed by five seconds at 50 percent")
    parser.add_argument("--tone", action="store_true",
                        help="play a three-second ESP speaker tone during --low")
    args = parser.parse_args()
    if args.tone and not args.low:
        parser.error("--tone requires --low")
    with serial.Serial(args.port, 115200, timeout=0.2, write_timeout=3) as port:
        reader = FrameReader(port)
        print("Device:", wait_for_hello(reader, port), flush=True)
        initial = get_device_state(reader, port)
        if initial["fan"]["hardware_enabled"]:
            raise ProtocolError("Normal fan output is already enabled; probe is unnecessary")
        if args.low:
            # Keep the INMP441 I2S microphone and USB audio stream active while
            # checking whether the motor load causes a reset in merged firmware.
            port.write(b"S\n")
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                frame = reader.next_frame()
                if frame is not None and frame.kind == AUDIO_START:
                    break
            else:
                raise ProtocolError("Microphone stream did not start")
        print("Watching the motor: pulse begins in 3 seconds.", flush=True)
        if args.low:
            countdown_end = time.monotonic() + 3
            while time.monotonic() < countdown_end:
                reader.next_frame()
        else:
            time.sleep(3)
        try:
            started = exchange(reader, port, 2,
                               {"cmd": "fan_probe_low" if args.low else "fan_probe"})
            print("Probe:", json.dumps(started), flush=True)
            if not started["ok"] or not started["state"]["fan"]["power"]:
                raise ProtocolError("Fan probe was not accepted")
            tone_worker = None
            tone_errors: list[str] = []
            if args.tone:
                tone_worker = threading.Thread(target=play_test_tone,
                                               args=(port, tone_errors), daemon=True)
                tone_worker.start()
            if args.low:
                # Drain microphone frames so USB backpressure cannot delay the
                # board-side safety timer during the five-second motor phase.
                audio_frames = 0
                deadline = time.monotonic() + 6
                while time.monotonic() < deadline:
                    frame = reader.next_frame()
                    if frame is not None and frame.kind == AUDIO_DATA:
                        audio_frames += 1
                print("Microphone frames during probe:", audio_frames, flush=True)
                if audio_frames == 0:
                    raise ProtocolError("Microphone did not stream during motor probe")
                if tone_worker is not None:
                    tone_worker.join(timeout=1)
                    if tone_worker.is_alive():
                        raise ProtocolError("Speaker tone did not finish")
                    if tone_errors:
                        raise ProtocolError(f"Speaker transport failed: {tone_errors[0]}")
                    write_port(port, b"X")
            else:
                time.sleep(1)
            after = exchange(reader, port, 3, {"cmd": "state"})
            if not after["ok"] or after["state"]["fan"]["power"]:
                raise ProtocolError("Fan probe did not stop on the ESP")
            print("Board auto-OFF confirmed; physical rotation must be observed.", flush=True)
        finally:
            off = exchange(reader, port, 4, {"cmd": "fan", "power": False})
            if not off["ok"] or off["state"]["fan"]["power"]:
                raise ProtocolError("Final fan OFF was not confirmed")
            if args.low:
                port.write(b"P\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
