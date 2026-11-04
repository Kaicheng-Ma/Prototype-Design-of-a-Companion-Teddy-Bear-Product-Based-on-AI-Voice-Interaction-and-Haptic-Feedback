"""Check one bounded normal fan start without cloud calls or audio playback.

This is an electrical regression check: a board reset or lost transport is a
failure even if the command was initially acknowledged. Physical rotation
still requires an observer because the board has no tachometer.
"""

from __future__ import annotations

import argparse
import json
import threading
import time

import serial

from check_actuators import exchange
from probe_fan_once import play_test_tone
from socket_port import SocketPort
from voice_hardware_assistant import (AUDIO_DATA, AUDIO_START, FrameReader,
                                      ProtocolError, get_device_state, wait_for_hello,
                                      write_port)
from wifi_endpoint import remembered_host


def inspect_reboot(port_name: str) -> None:
    """Report the persisted boot cause after a dropped USB session."""
    time.sleep(2)
    try:
        with serial.Serial(port_name, 115200, timeout=0.2, write_timeout=3) as port:
            reader = FrameReader(port)
            wait_for_hello(reader, port)
            state = get_device_state(reader, port)
            print("AFTER_RECONNECT", json.dumps({
                "reset_reason": state.get("reset_reason"),
                "fan": state.get("fan"),
            }), flush=True)
    except (OSError, serial.SerialException, ProtocolError, RuntimeError) as exc:
        print("AFTER_RECONNECT_FAILED", str(exc), flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Bounded fan startup brownout check")
    parser.add_argument("--port", default="COM6")
    parser.add_argument("--transport", choices=("usb", "wifi"), default="usb")
    parser.add_argument("--seconds", type=float, default=5.0)
    parser.add_argument("--combined-load", action="store_true",
                        help="also stream microphone, play a short tone, and send heartbeats")
    args = parser.parse_args()
    if not 1.0 <= args.seconds <= (31.0 if args.combined_load else 10.0):
        parser.error("--seconds must be 1-10, or 1-31 with --combined-load")

    started = False
    failure: Exception | None = None
    if args.transport == "wifi":
        host = remembered_host()
        if host is None:
            raise RuntimeError("No verified ESP Wi-Fi address is cached")
        connection = SocketPort(host, connect_timeout=3)
    else:
        connection = serial.Serial(args.port, 115200, timeout=0.2, write_timeout=3)
    with connection as port:
        reader = FrameReader(port)
        wait_for_hello(reader, port)
        state = get_device_state(reader, port)
        print("BEFORE", json.dumps({
            "reset_reason": state.get("reset_reason"),
            "fan": state.get("fan"),
        }), flush=True)
        if not state["fan"]["hardware_enabled"]:
            raise RuntimeError("Normal fan control is disabled in the flashed firmware")
        if state["fan"]["power"]:
            raise RuntimeError("Fan is already running; stop it before this startup test")
        # Keep the OLED connected indicator honest even in a motor-only probe.
        write_port(port, b"K\n")
        if args.combined_load:
            # Reproduce the normal assistant's audio and heartbeat load without
            # calling Qwen, PocketSphinx, or Piper.
            write_port(port, b"B1\nS\nK\n")
            audio_deadline = time.monotonic() + 5
            while time.monotonic() < audio_deadline:
                frame = reader.next_frame()
                if frame is not None and frame.kind == AUDIO_START:
                    break
            else:
                raise RuntimeError("Microphone stream did not start")

        print("Fan starts in three seconds; watch the motor and OLED.", flush=True)
        time.sleep(3)
        tone_worker: threading.Thread | None = None
        tone_errors: list[str] = []
        try:
            receipt = exchange(reader, port, 2, {"cmd": "fan", "power": True})
            started = bool(receipt.get("ok"))
            print("START", json.dumps({
                "ok": receipt.get("ok"),
                "reset_reason": receipt["state"].get("reset_reason"),
                "fan": receipt["state"].get("fan"),
            }), flush=True)
            if not started:
                raise RuntimeError("Board rejected the normal fan request")
            if args.combined_load:
                tone_worker = threading.Thread(target=play_test_tone,
                                               args=(port, tone_errors), daemon=True)
                tone_worker.start()
            deadline = time.monotonic() + args.seconds
            next_heartbeat = time.monotonic() + 2
            audio_frames = 0
            while time.monotonic() < deadline:
                frame = reader.next_frame()
                if frame is not None and frame.kind == AUDIO_DATA:
                    audio_frames += 1
                if time.monotonic() >= next_heartbeat:
                    write_port(port, b"K\n")
                    next_heartbeat = time.monotonic() + 2
            if tone_worker is not None:
                tone_worker.join(timeout=2)
                if tone_worker.is_alive() or tone_errors:
                    raise RuntimeError("Speaker tone did not complete: " + str(tone_errors))
                write_port(port, b"X")
                print("COMBINED_AUDIO", json.dumps({"mic_frames": audio_frames,
                                                      "speaker_tone": "completed"}), flush=True)
                if audio_frames < args.seconds * 20:
                    raise RuntimeError("Too few microphone frames under combined load")
            check = exchange(reader, port, 3, {"cmd": "state"})
            print("AFTER_WAIT", json.dumps({
                "ok": check.get("ok"),
                "reset_reason": check["state"].get("reset_reason"),
                "fan": check["state"].get("fan"),
            }), flush=True)
            expect_running = args.seconds < 30
            if not check["ok"] or check["state"]["fan"]["power"] is not expect_running:
                raise RuntimeError("Unexpected fan state after bounded observation")
        except (OSError, serial.SerialException, ProtocolError, RuntimeError) as exc:
            failure = exc
            print("STARTUP_TEST_FAILED", repr(exc), flush=True)
        finally:
            if started:
                try:
                    stopped = exchange(reader, port, 4, {"cmd": "fan", "power": False})
                    print("OFF", json.dumps({
                        "ok": stopped.get("ok"), "fan": stopped["state"].get("fan")
                    }), flush=True)
                except (OSError, serial.SerialException, ProtocolError, RuntimeError) as exc:
                    print("OFF_UNCONFIRMED", repr(exc), flush=True)
                    failure = failure or exc
            if args.combined_load:
                try:
                    write_port(port, b"B0\nP\n")
                except (OSError, serial.SerialException) as exc:
                    print("AUDIO_STOP_UNCONFIRMED", repr(exc), flush=True)
                    failure = failure or exc

    if failure is not None:
        inspect_reboot(args.port)
        return 1
    print("TRANSPORT_AND_FAN_STATE_PASS; physical rotation requires observation", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
