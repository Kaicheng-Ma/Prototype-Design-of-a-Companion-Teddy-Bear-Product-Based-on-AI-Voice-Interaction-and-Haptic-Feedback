"""Send literal RGB values directly to the ESP32, bypassing ASR and Qwen.

The board echoes its logical RGB state; a person must observe the actual LED
because this hardware has no optical color sensor.
"""

from __future__ import annotations

import argparse
import json
from queue import Empty, Queue
import sys
from threading import Thread
import time

import serial

from check_device import await_result
from voice_hardware_assistant import (AUDIO_START, FrameReader, ProtocolError,
                                      get_device_state, send_device_command,
                                      wait_for_hello)


def main() -> int:
    parser = argparse.ArgumentParser(description="Direct main LED color path check")
    parser.add_argument("--port", default="COM6")
    parser.add_argument("--color", choices=("BLUE", "GREEN", "RED"),
                        help="test just one color for visual identification")
    parser.add_argument("--repeats", type=int, default=1,
                        help="repeat the same literal color to check frame stability")
    parser.add_argument("--leave-on", action="store_true",
                        help="skip the explicit OFF command when leaving the serial session")
    parser.add_argument("--keep-open", action="store_true",
                        help="keep COM open and drain microphone audio; use with --leave-on for visual tests")
    parser.add_argument("--interactive", action="store_true",
                        help="accept BLUE, GREEN, RED, OFF and quit on stdin without reopening COM")
    parser.add_argument("--hold-seconds", type=float, default=3.0)
    args = parser.parse_args()
    if not 0 <= args.hold_seconds <= 30:
        parser.error("--hold-seconds must be between 0 and 30")
    if not 1 <= args.repeats <= 20:
        parser.error("--repeats must be between 1 and 20")
    if args.keep_open and not args.leave_on:
        parser.error("--keep-open requires --leave-on")
    if args.interactive and not args.keep_open:
        parser.error("--interactive requires --keep-open")
    with serial.Serial(args.port, 115200, timeout=0.2, write_timeout=3) as port:
        reader = FrameReader(port)
        wait_for_hello(reader, port)
        get_device_state(reader, port)
        # Match the real assistant: start and drain microphone frames while
        # testing colors, so the USB transport is in the same operating mode.
        port.write(b"S\n")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            frame = reader.next_frame()
            if frame is not None and frame.kind == AUDIO_START:
                break
        else:
            raise ProtocolError("Microphone stream did not start")
        try:
            colors = (
                ("BLUE", [0, 0, 255]),
                ("GREEN", [0, 255, 0]),
                ("RED", [255, 0, 0]),
            )
            if args.color:
                colors = tuple(item for item in colors if item[0] == args.color)
            for request_id, (name, rgb) in enumerate(colors * args.repeats, start=2):
                # Set an exact channel at fixed brightness, with no AI involved.
                command = {"cmd": "main", "power": True,
                           "brightness": 30, "rgb": rgb}
                send_device_command(port, request_id, command)
                result, _ = await_result(reader, request_id)
                echoed = result.get("state", {}).get("main_light", {})
                print(f"{name} #{request_id - 1}: sent {rgb}; board echoed " +
                      json.dumps(echoed), flush=True)
                if result["ok"] is not True or echoed.get("rgb") != rgb:
                    raise ProtocolError(f"Board rejected or changed {name} RGB")
                hold_until = time.monotonic() + args.hold_seconds
                while time.monotonic() < hold_until:
                    reader.next_frame()
            if args.keep_open:
                # Closing the USB serial port may reset the board and clear
                # the pixel, so keep this session active during observation.
                print("COM remains open; observe the main LED now.",
                      flush=True)
                commands: Queue[str] = Queue()
                if args.interactive:
                    # Read input on a separate thread while the main thread
                    # drains microphone frames to keep the USB stream healthy.
                    def read_commands() -> None:
                        for line in sys.stdin:
                            commands.put(line.strip().upper())
                    Thread(target=read_commands, daemon=True).start()
                    print("Enter BLUE, GREEN, RED, OFF, or quit.", flush=True)
                next_id = 2 + len(colors) * args.repeats
                try:
                    while True:
                        reader.next_frame()
                        try:
                            choice = commands.get_nowait()
                        except Empty:
                            continue
                        if choice == "QUIT":
                            break
                        palette = {"BLUE": [0, 0, 255], "GREEN": [0, 255, 0],
                                   "RED": [255, 0, 0]}
                        if choice != "OFF" and choice not in palette:
                            print("Use BLUE, GREEN, RED, OFF, or quit.", flush=True)
                            continue
                        request = ({"cmd": "main", "power": False} if choice == "OFF"
                                   else {"cmd": "main", "power": True,
                                         "brightness": 30, "rgb": palette[choice]})
                        send_device_command(port, next_id, request)
                        result, _ = await_result(reader, next_id)
                        print(f"{choice}: " + json.dumps(result), flush=True)
                        next_id += 1
                except KeyboardInterrupt:
                    pass
        finally:
            if args.leave_on:
                print("No automatic cleanup OFF sent; closing COM may reset the ESP32.",
                      flush=True)
            else:
                # Default cleanup commands the LED off twice after the test.
                for request_id in (100, 101):
                    send_device_command(port, request_id, {"cmd": "main", "power": False})
                    result, _ = await_result(reader, request_id)
                    if result["ok"] is not True or result["state"]["main_light"]["power"] is not False:
                        raise ProtocolError("Main LED OFF was not confirmed")
                print("Main LED OFF confirmed by board (visual state requires observation).", flush=True)
            port.write(b"P\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
