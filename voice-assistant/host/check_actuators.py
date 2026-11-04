"""Check the bounded fan profile and timed/latched vibration control.

Both motor outputs are always commanded OFF in finally, including failures.
"""

from __future__ import annotations

import argparse
import json
import time

import serial

from voice_hardware_assistant import (CONTROL_RESULT, FrameReader, ProtocolError,
                                      get_device_state, parse_control_result,
                                      send_device_command, wait_for_hello)


def exchange(reader: FrameReader, port: serial.Serial, request_id: int,
             command: dict) -> dict:
    """Wait for the matching board receipt while discarding concurrent audio."""
    send_device_command(port, request_id, command)
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        frame = reader.next_frame()
        if frame is not None and frame.kind == CONTROL_RESULT:
            result = parse_control_result(frame)
            if result["id"] == request_id:
                return result
    raise ProtocolError(f"No receipt for {command['cmd']}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Short and bounded actuator check")
    parser.add_argument("--port", default="COM6")
    args = parser.parse_args()
    with serial.Serial(args.port, 115200, timeout=0.2, write_timeout=3) as port:
        reader = FrameReader(port)
        wait_for_hello(reader, port)
        state = get_device_state(reader, port)
        print("Initial:", json.dumps({"fan": state["fan"], "vibration": state["vibration"]}))
        if not state["fan"]["hardware_enabled"] or not state["vibration"]["hardware_enabled"]:
            raise ProtocolError("Unexpected actuator hardware capability flags")
        try:
            # A deliberately high request must be clamped by the board to its
            # Use the bounded 40% profile verified under Wi-Fi/audio load.
            fan = exchange(reader, port, 2, {"cmd": "fan", "power": True, "speed": 100})
            if (not fan["ok"] or not fan["state"]["fan"]["power"] or
                    fan["state"]["fan"]["speed"] != 40):
                raise ProtocolError("Fan ON did not apply the fixed 40% limit")
            print("Fan ON accepted at fixed 40%")
            time.sleep(2)
            fan_off = exchange(reader, port, 8, {"cmd": "fan", "power": False})
            if not fan_off["ok"] or fan_off["state"]["fan"]["power"]:
                raise ProtocolError("Fan OFF was not confirmed")
            print("Fan OFF confirmed")
            pulse = exchange(reader, port, 3,
                             {"cmd": "vibration", "power": True,
                              "intensity": 65, "duration_ms": 600})
            if not pulse["ok"] or pulse["state"]["vibration"]["intensity"] != 65:
                raise ProtocolError("Vibration ON was not acknowledged")
            print("Vibration pulse ON acknowledged")
            # No host OFF is sent here: the firmware itself must end the pulse.
            time.sleep(0.9)
            state_after = exchange(reader, port, 4, {"cmd": "state"})
            if (not state_after["ok"] or
                    state_after["state"]["vibration"]["power"]):
                raise ProtocolError("Vibration did not stop automatically")
            print("Vibration auto-OFF confirmed by board state")
            continuous = exchange(reader, port, 5,
                                  {"cmd": "vibration", "power": True,
                                   "intensity": 45})
            if (not continuous["ok"] or
                    not continuous["state"]["vibration"]["power"] or
                    continuous["state"]["vibration"]["duration_ms"] != 0):
                raise ProtocolError("Continuous vibration was not accepted")
            time.sleep(0.9)
            still_on = exchange(reader, port, 6, {"cmd": "state"})
            if not still_on["ok"] or not still_on["state"]["vibration"]["power"]:
                raise ProtocolError("Continuous vibration stopped without OFF")
            print("Continuous vibration remains ON until explicit OFF")
        finally:
            try:
                fan_final = exchange(reader, port, 9, {"cmd": "fan", "power": False})
                if not fan_final["ok"] or fan_final["state"]["fan"]["power"]:
                    raise ProtocolError("Final fan OFF was not confirmed")
            finally:
                off = exchange(reader, port, 7, {"cmd": "vibration", "power": False})
                if not off["ok"] or off["state"]["vibration"]["power"]:
                    raise ProtocolError("Vibration OFF was not confirmed")
                print("Vibration OFF confirmed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
