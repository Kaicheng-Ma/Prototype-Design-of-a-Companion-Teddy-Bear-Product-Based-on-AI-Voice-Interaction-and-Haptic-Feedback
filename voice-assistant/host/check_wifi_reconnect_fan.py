"""Verify a same-process Wi-Fi reconnect does not stop a bounded fan run.

This exercises the real assistant's attach policy without Qwen: first attach,
normal fan ON, transport close, second attach, board-state check, fan OFF.
"""

from __future__ import annotations

from argparse import Namespace
import queue
import time

from check_actuators import exchange
from socket_port import SocketPort
from voice_hardware_assistant import (FrameReader, ProtocolError,
                                      get_device_state, run_serial, wait_for_hello)
from wifi_endpoint import remembered_host


def main() -> int:
    host = remembered_host()
    if host is None:
        raise ProtocolError("No verified ESP Wi-Fi address is cached")
    args = Namespace(base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
                     chat_model="qwen3.7-plus", vad_rms=95.0,
                     transport="wifi", wifi_host=host, port="COM6",
                     no_wake=True, capture_only=True, wake_test=False,
                     probe_seconds=2.0, start_paused=False, tts=False,
                     wake_threshold=1e-20, save_audio=None)
    lifecycle = {"initialized": False}
    commands: queue.SimpleQueue[str] = queue.SimpleQueue()
    if run_serial(args, None, lifecycle, commands) != 0 or not lifecycle["initialized"]:
        raise ProtocolError("First assistant session did not initialize")

    # Close the first TCP connection before starting the motor, as an actual
    # transport interruption would. The ESP's own 30-second cap remains active.
    with SocketPort(host, connect_timeout=3) as port:
        reader = FrameReader(port)
        wait_for_hello(reader, port)
        start = exchange(reader, port, 2, {"cmd": "fan", "power": True})
        if not start["ok"] or not start["state"]["fan"]["power"]:
            raise ProtocolError("Fan did not start before reconnect")
        print("Fan ON before reconnect", flush=True)

    try:
        time.sleep(0.4)
        if run_serial(args, None, lifecycle, commands) != 0:
            raise ProtocolError("Reconnected assistant session failed")
        time.sleep(0.4)
        with SocketPort(host, connect_timeout=3) as port:
            reader = FrameReader(port)
            wait_for_hello(reader, port)
            state = get_device_state(reader, port)
            print("State after reconnect:", state["fan"],
                  "reset_reason:", state.get("reset_reason"), flush=True)
            if not state["fan"]["power"]:
                raise ProtocolError("Reconnection incorrectly turned the fan off")
    finally:
        with SocketPort(host, connect_timeout=3) as port:
            reader = FrameReader(port)
            wait_for_hello(reader, port)
            off = exchange(reader, port, 3, {"cmd": "fan", "power": False})
            print("Fan OFF after check:", off["state"]["fan"], flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
