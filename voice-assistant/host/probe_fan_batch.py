"""Run one bounded, cloud-free fan load test with several ESP peripherals.

The ESP caps the motor at 30 seconds independently of this host script. Each
stage is deliberately separated so a reset can be associated with its load.
Normal AI fan control remains locked during this diagnostic.
"""

from __future__ import annotations

import argparse
import json
import threading
import time

import serial

from check_actuators import exchange
from probe_fan_once import play_test_tone
from voice_hardware_assistant import (AUDIO_DATA, AUDIO_START, ERROR, HELLO,
                                      FrameReader, ProtocolError,
                                      get_device_state, wait_for_hello,
                                      write_port)


def require_ok(result: dict, stage: str) -> None:
    """Keep a rejected board command from looking like a passed load stage."""
    if not result["ok"]:
        raise ProtocolError(f"{stage}: {result.get('error', 'board rejected command')}")


def main() -> int:
    parser = argparse.ArgumentParser(description="One 30-second merged fan load check")
    parser.add_argument("--port", default="COM6")
    args = parser.parse_args()
    with serial.Serial(args.port, 115200, timeout=0.2, write_timeout=3) as port:
        reader = FrameReader(port)
        wait_for_hello(reader, port)
        initial = get_device_state(reader, port)
        if initial["fan"]["hardware_enabled"]:
            raise ProtocolError("Normal fan output is already enabled")
        if not initial["vibration"]["hardware_enabled"]:
            raise ProtocolError("Vibration module is not enabled")
        write_port(port, b"S\n")
        stream_deadline = time.monotonic() + 5
        while time.monotonic() < stream_deadline:
            frame = reader.next_frame()
            if frame is not None and frame.kind == AUDIO_START:
                break
        else:
            raise ProtocolError("Microphone stream did not start")

        # Drain USB microphone frames throughout the countdown and test. If
        # they back up, the board's main loop could miss an actuator deadline.
        audio_frames = 0

        def drain_until(deadline: float) -> None:
            nonlocal audio_frames
            while time.monotonic() < deadline:
                frame = reader.next_frame()
                if frame is None:
                    continue
                if frame.kind == AUDIO_DATA:
                    audio_frames += 1
                elif frame.kind == HELLO:
                    raise ProtocolError("ESP rebooted during batch test")
                elif frame.kind == ERROR:
                    raise ProtocolError("ESP reported: " +
                                        frame.payload.decode("utf-8", "replace"))

        print("Watch the motor, speaker, vibration and lights; starting in 3 seconds.",
              flush=True)
        drain_until(time.monotonic() + 3)
        tone_workers: list[threading.Thread] = []
        tone_errors: list[str] = []
        try:
            started = exchange(reader, port, 20, {"cmd": "fan_probe_batch"})
            require_ok(started, "fan start")
            if not started["state"]["fan"]["power"]:
                raise ProtocolError("Fan start receipt reports power=false")
            beginning = time.monotonic()
            print("0-6s: fan 50% plus live microphone", flush=True)
            drain_until(beginning + 6)

            print("6-9s: add ESP speaker tone", flush=True)
            tone = threading.Thread(target=play_test_tone,
                                    args=(port, tone_errors), daemon=True)
            tone.start()
            tone_workers.append(tone)
            drain_until(beginning + 10)
            write_port(port, b"X")

            print("10-15s: add 40% vibration for five seconds", flush=True)
            vibration = exchange(reader, port, 21,
                                 {"cmd": "vibration", "power": True,
                                  "intensity": 40, "duration_ms": 5000})
            require_ok(vibration, "vibration")
            drain_until(beginning + 17)
            vibration_done = exchange(reader, port, 22, {"cmd": "state"})
            require_ok(vibration_done, "vibration status")
            if vibration_done["state"]["vibration"]["power"]:
                raise ProtocolError("Timed vibration did not stop")

            print("17-24s: add both lights; speaker tone repeats at 20s", flush=True)
            require_ok(exchange(reader, port, 23,
                                {"cmd": "main", "power": True,
                                 "brightness": 25, "rgb": [0, 0, 255]}),
                       "main light")
            require_ok(exchange(reader, port, 24,
                                {"cmd": "secondary", "power": True}),
                       "secondary light")
            drain_until(beginning + 20)
            tone = threading.Thread(target=play_test_tone,
                                    args=(port, tone_errors), daemon=True)
            tone.start()
            tone_workers.append(tone)
            drain_until(beginning + 24)
            write_port(port, b"X")
            require_ok(exchange(reader, port, 25,
                                {"cmd": "main", "power": False}),
                       "main light off")
            require_ok(exchange(reader, port, 26,
                                {"cmd": "secondary", "power": False}),
                       "secondary light off")

            print("24-30s: fan only, waiting for board auto-OFF", flush=True)
            drain_until(beginning + 31)
            for worker in tone_workers:
                worker.join(timeout=1)
                if worker.is_alive():
                    raise ProtocolError("Speaker tone worker did not finish")
            if tone_errors:
                raise ProtocolError("Speaker transport failed: " + tone_errors[0])
            after = exchange(reader, port, 27, {"cmd": "state"})
            require_ok(after, "final state")
            print("Final:", json.dumps({
                "reset_reason": after["state"].get("reset_reason"),
                "fan": after["state"]["fan"],
                "vibration": after["state"]["vibration"],
                "mic_frames": audio_frames,
            }), flush=True)
            if after["state"]["fan"]["power"]:
                raise ProtocolError("Board did not auto-stop the fan")
            if audio_frames < 500:
                raise ProtocolError("Too few microphone frames during batch")
            return 0
        finally:
            # Keep all actuators off even when a stage fails. Brownout reboot
            # also initializes outputs off independently of these commands.
            for request_id, command in (
                (90, {"cmd": "fan", "power": False}),
                (91, {"cmd": "vibration", "power": False}),
                (92, {"cmd": "main", "power": False}),
                (93, {"cmd": "secondary", "power": False}),
            ):
                try:
                    exchange(reader, port, request_id, command)
                except (ProtocolError, serial.SerialException, OSError) as exc:
                    print(f"Cleanup {command['cmd']} could not be confirmed: {exc}",
                          flush=True)
            try:
                write_port(port, b"X")
                write_port(port, b"P\n")
            except (OSError, serial.SerialException):
                pass


if __name__ == "__main__":
    raise SystemExit(main())
