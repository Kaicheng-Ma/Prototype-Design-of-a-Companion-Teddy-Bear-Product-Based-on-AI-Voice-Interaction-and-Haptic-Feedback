"""Verify the post-AI fan control and spoken reply without a cloud request.

The sample JSON stands in for Qwen's response; it does not test ASR or model
reasoning. The real parser, action mapping, firmware, local Piper TTS, ESP I2S
speaker, and live microphone transport are exercised together over USB or Wi-Fi.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import tempfile
import time

import serial

from check_actuators import exchange
from component_pool import (board_state_matches_action, completed_action_reply,
                            parse_plan, to_device_command)
from esp_speech import EspSpeaker
from pc_speech import synthesize_english
from socket_port import SocketPort
from voice_hardware_assistant import (AUDIO_DATA, AUDIO_START, FrameReader,
                                      ProtocolError, get_device_state,
                                      wait_for_hello, write_port)
from wifi_endpoint import remembered_host


def main() -> int:
    parser = argparse.ArgumentParser(description="Cloud-free fan reply integration")
    parser.add_argument("--port", default="COM6")
    parser.add_argument("--transport", choices=("usb", "wifi"), default="usb")
    args = parser.parse_args()
    # Deliberately request an unverified speed to check the host and board caps.
    sample = {"mode": "act", "response": "Sure, I'll turn on the fan.",
              "actions": [{"component": "fan", "power": True, "speed": 80}]}
    plan = parse_plan(json.dumps(sample))
    action = plan.actions[0]
    command = to_device_command(action)
    if command.get("speed") != 40:
        raise ProtocolError("Host did not clamp the fan request")

    with tempfile.TemporaryDirectory(prefix="fan-offline-check-") as temporary:
        # Piper can take seconds; prepare speech before opening the transport so the
        # microphone stream is never left unread during synthesis.
        expected_reply = completed_action_reply(plan, [{"ok": True}])
        wav = synthesize_english(expected_reply, Path(temporary) / "fan-reply.wav")
        if args.transport == "wifi":
            host = remembered_host()
            if host is None:
                raise ProtocolError("No verified ESP Wi-Fi address is cached")
            connection = SocketPort(host, connect_timeout=3)
        else:
            connection = serial.Serial(args.port, 115200, timeout=0.2, write_timeout=3)
        with connection as port:
            reader = FrameReader(port)
            wait_for_hello(reader, port)
            state = get_device_state(reader, port)
            print("Reset reason before fan reply:", state.get("reset_reason"), flush=True)
            if not state["fan"]["hardware_enabled"]:
                raise ProtocolError("Fan is still disabled in the flashed firmware")
            # Match the live assistant's enabled mode and keep its OLED link
            # heartbeat alive while streaming and playing the reply.
            write_port(port, b"B1\nS\nK\n")
            stream_deadline = time.monotonic() + 5
            while time.monotonic() < stream_deadline:
                frame = reader.next_frame()
                if frame is not None and frame.kind == AUDIO_START:
                    break
            else:
                raise ProtocolError("Microphone stream did not start")

            speaker = EspSpeaker(lambda data: write_port(port, data))
            next_heartbeat = time.monotonic() + 2
            def keep_link_alive() -> None:
                nonlocal next_heartbeat
                if time.monotonic() >= next_heartbeat:
                    write_port(port, b"K\n")
                    next_heartbeat = time.monotonic() + 2
            try:
                started = exchange(reader, port, 2, command)
                started["requested_cmd"] = "fan"
                if not board_state_matches_action(action, started):
                    raise ProtocolError("Fan result did not match the applied 40% limit")
                fan_started_at = time.monotonic()
                reply = completed_action_reply(plan, [started])
                if reply != expected_reply or "30 seconds" not in reply:
                    raise ProtocolError("Spoken reply did not match the bounded fan state")
                speaker.start(wav)
                audio_frames = 0
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    frame = reader.next_frame()
                    keep_link_alive()
                    if frame is not None and frame.kind == AUDIO_DATA:
                        audio_frames += 1
                    if not speaker.playing and audio_frames >= 100:
                        break
                if audio_frames < 100 or speaker.playing:
                    raise ProtocolError(f"Microphone stopped during fan reply: {audio_frames} frames")
                print("Simulated Qwen action:", action, flush=True)
                print("Actual device command:", command, flush=True)
                print("Board fan state:", started["state"]["fan"], flush=True)
                print("English reply:", reply, flush=True)
                print("Microphone frames during reply:", audio_frames, flush=True)
                # Keep reading USB audio until the board performs the promised
                # 30-second stop. An earlier test harness sent OFF after TTS,
                # which made its spoken duration sound inconsistent.
                while time.monotonic() < fan_started_at + 31:
                    reader.next_frame()
                    keep_link_alive()
                ended = exchange(reader, port, 4, {"cmd": "state"})
                if not ended["ok"] or ended["state"]["fan"]["power"]:
                    raise ProtocolError("Fan did not auto-stop after spoken reply")
                print("Reset reason after fan reply:", ended["state"].get("reset_reason"),
                      flush=True)
                print("Board 30-second auto-OFF confirmed", flush=True)
            finally:
                speaker.stop()
                try:
                    stopped = exchange(reader, port, 3,
                                       {"cmd": "fan", "power": False})
                    if not stopped["ok"] or stopped["state"]["fan"]["power"]:
                        raise ProtocolError("Final fan OFF was not confirmed")
                    print("Final fan OFF confirmed", flush=True)
                finally:
                    write_port(port, b"P\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
