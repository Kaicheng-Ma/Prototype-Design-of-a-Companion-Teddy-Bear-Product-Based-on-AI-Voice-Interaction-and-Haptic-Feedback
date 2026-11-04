"""Verify normal fan ON reaches the board's 30-second automatic OFF.

The host does not issue OFF until after checking the timer. This distinguishes
the board's safety timeout from earlier scripts that explicitly stopped the
fan when a spoken reply finished. No cloud request or speaker is used.
"""

from __future__ import annotations

import argparse
import json
import time

import serial

from check_actuators import exchange
from voice_hardware_assistant import FrameReader, ProtocolError, get_device_state, wait_for_hello


def main() -> int:
    parser = argparse.ArgumentParser(description="Normal fan auto-OFF check")
    parser.add_argument("--port", default="COM6")
    args = parser.parse_args()
    with serial.Serial(args.port, 115200, timeout=0.2, write_timeout=3) as port:
        reader = FrameReader(port)
        wait_for_hello(reader, port)
        initial = get_device_state(reader, port)
        if not initial["fan"]["hardware_enabled"]:
            raise ProtocolError("Normal fan control is not enabled")
        print("Normal fan ON begins in three seconds; no early OFF will be sent.",
              flush=True)
        time.sleep(3)
        try:
            started = exchange(reader, port, 2,
                               {"cmd": "fan", "power": True, "speed": 100})
            if (not started["ok"] or not started["state"]["fan"]["power"] or
                    started["state"]["fan"]["speed"] != 40):
                raise ProtocolError("Normal fan ON was not clamped to 40%")
            began = time.monotonic()
            print("Fan running at fixed 40%; watching the board timer.", flush=True)
            # Read idle HELLO frames while waiting so USB backpressure cannot
            # delay the firmware poll loop that enforces the motor deadline.
            while time.monotonic() - began < 31:
                reader.next_frame()
            ended = exchange(reader, port, 3, {"cmd": "state"})
            if not ended["ok"] or ended["state"]["fan"]["power"]:
                raise ProtocolError("Fan did not auto-stop at 30 seconds")
            print("Board auto-OFF:", json.dumps(ended["state"]["fan"]),
                  "elapsed_s=", round(time.monotonic() - began, 1), flush=True)
        finally:
            stopped = exchange(reader, port, 4, {"cmd": "fan", "power": False})
            if not stopped["ok"] or stopped["state"]["fan"]["power"]:
                raise ProtocolError("Final fan OFF was not confirmed")
            print("Final fan OFF confirmed", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
