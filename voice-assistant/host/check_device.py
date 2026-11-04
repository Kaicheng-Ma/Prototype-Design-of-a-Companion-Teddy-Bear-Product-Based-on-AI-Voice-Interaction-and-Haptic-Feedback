"""Exercise the merged board protocol without making cloud calls.

The test changes only the two verified lights and restores them. It never
sends a fan command, so an automatic check cannot start or stop the motor.
"""

from __future__ import annotations

import argparse
import json
import time

import serial

from voice_hardware_assistant import (AUDIO_DATA, AUDIO_START, CONTROL_RESULT,
                                      FrameReader, ProtocolError, get_device_state,
                                      parse_control_result, send_device_command,
                                      wait_for_hello)


def await_result(reader: FrameReader, request_id: int) -> tuple[dict, int]:
    """Count live microphone frames while waiting for a control receipt."""
    deadline = time.monotonic() + 6
    audio_frames = 0
    while time.monotonic() < deadline:
        frame = reader.next_frame()
        if frame is None:
            continue
        if frame.kind == AUDIO_DATA:
            audio_frames += 1
        if frame.kind == CONTROL_RESULT:
            result = parse_control_result(frame)
            if result["id"] == request_id:
                return result, audio_frames
    raise ProtocolError(f"No control response for request {request_id}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Safe merged-firmware device check")
    parser.add_argument("--port", default="COM6")
    args = parser.parse_args()
    with serial.Serial(args.port, 115200, timeout=0.2, write_timeout=3) as port:
        reader = FrameReader(port)
        wait_for_hello(reader, port)
        original = get_device_state(reader, port)
        print("Initial state:", json.dumps(original))
        port.write(b"S\n")
        try:
            # Wait for actual audio before testing a concurrent command.
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                frame = reader.next_frame()
                if frame is not None and frame.kind == AUDIO_START:
                    break
            else:
                raise ProtocolError("Microphone stream did not start")
            commands = [
                (2, {"cmd": "main", "power": True, "brightness": 25, "rgb": [255, 140, 60]}, True),
                (3, {"cmd": "secondary", "power": True}, True),
                (5, {"cmd": "secondary", "power": False}, True),
                (6, {"cmd": "main", "power": False}, True),
            ]
            total_audio = 0
            for request_id, command, expected_ok in commands:
                send_device_command(port, request_id, command)
                result, count = await_result(reader, request_id)
                total_audio += count
                print(command["cmd"], result["ok"], result.get("message", result.get("error")),
                      "audio_frames", count)
                if result["ok"] is not expected_ok:
                    raise ProtocolError(f"Unexpected board result for {command['cmd']}")
            if total_audio == 0:
                raise ProtocolError("Audio did not continue during control commands")
            return 0
        finally:
            # Restore the two verified LEDs even when a test assertion fails.
            port.write(b"P\n")
            restore = [
                (100, {"cmd": "main", **original["main_light"]}),
                (101, {"cmd": "secondary", "power": original["secondary_light"]["power"]}),
            ]
            for request_id, command in restore:
                try:
                    send_device_command(port, request_id, command)
                    await_result(reader, request_id)
                except (ProtocolError, serial.SerialException):
                    print("Warning: could not confirm light restoration")


if __name__ == "__main__":
    raise SystemExit(main())
