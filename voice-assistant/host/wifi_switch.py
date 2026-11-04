"""Provision or manage the ESP32's preferred Wi-Fi through USB once.

Put ESP_WIFI_SSID and ESP_WIFI_PASSWORD in untracked local_config.env or the
process environment. 'on' saves them in board NVS for later cable-free boots;
'off' stops only this boot, and 'forget' erases them. Never print passwords.
Close the voice assistant before opening COM6.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time

import serial

from voice_hardware_assistant import FrameReader, wait_for_hello
from wifi_endpoint import forget_host, remember_host

TRANSPORT_RESULT = 8


def local_settings() -> dict[str, str]:
    """Load only Wi-Fi settings from the private local environment file."""
    path = Path(__file__).with_name("local_config.env")
    values: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                if key.strip() in ("ESP_WIFI_SSID", "ESP_WIFI_PASSWORD"):
                    values[key.strip()] = value.strip().strip('"')
    return values


def request(port: serial.Serial, reader: FrameReader, command: bytes) -> dict:
    """Await a bounded transport receipt without interpreting microphone frames."""
    port.write(b"W" + command + b"\n")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        frame = reader.next_frame()
        if frame is not None and frame.kind == TRANSPORT_RESULT:
            result = json.loads(frame.payload)
            if not isinstance(result, dict) or not isinstance(result.get("status"), dict):
                raise ValueError("Malformed board transport status")
            return result
    raise TimeoutError("No Wi-Fi control receipt; verify experimental firmware")


def main() -> int:
    parser = argparse.ArgumentParser(description="ESP32 local Wi-Fi switch over USB")
    parser.add_argument("action", choices=("on", "off", "status", "forget"))
    parser.add_argument("--port", default="COM6")
    parser.add_argument("--wait-seconds", type=int, default=20,
                        help="seconds to wait for an IP after switching on")
    args = parser.parse_args()
    if not 0 <= args.wait_seconds <= 60:
        parser.error("--wait-seconds must be between 0 and 60")
    settings = local_settings()
    ssid = os.getenv("ESP_WIFI_SSID", settings.get("ESP_WIFI_SSID", ""))
    password = os.getenv("ESP_WIFI_PASSWORD", settings.get("ESP_WIFI_PASSWORD", ""))
    if args.action == "on" and (not ssid or not password or
                                 ssid == "YOUR_LOCAL_WIFI_NAME" or
                                 password == "YOUR_WIFI_PASSWORD"):
        print("Set ESP_WIFI_SSID and ESP_WIFI_PASSWORD in host/local_config.env "
              "or environment; do not paste them into chat.", file=sys.stderr)
        return 2
    try:
        with serial.Serial(args.port, 115200, timeout=0.2, write_timeout=3) as port:
            reader = FrameReader(port)
            wait_for_hello(reader, port)
            if args.action == "on":
                payload = json.dumps({"ssid": ssid, "password": password},
                                     separators=(",", ":")).encode("utf-8")
                if len(payload) >= 383:
                    raise ValueError("Wi-Fi settings exceed the board's input limit")
            else:
                payload = {"off": b"0", "status": b"?", "forget": b"!"}[args.action]
            result = request(port, reader, payload)
            if not result.get("ok"):
                print("Board rejected the Wi-Fi command; check provisioning values or NVS.",
                      file=sys.stderr)
                return 1
            if args.action == "on":
                for _ in range(args.wait_seconds):
                    status = result["status"]
                    if status.get("connected"):
                        break
                    time.sleep(1)
                    result = request(port, reader, b"?")
            # Campus networks may block UDP discovery while allowing TCP.
            # Cache only an IP confirmed by the ESP, never the password.
            status = result["status"]
            if args.action == "forget":
                forget_host()
            elif status.get("connected") and status.get("ip"):
                remember_host(str(status["ip"]))
            print(json.dumps(result["status"], ensure_ascii=False))
            if args.action == "on" and not result["status"].get("connected"):
                print(f"Wi-Fi was enabled but no IP arrived within {args.wait_seconds} seconds.",
                      file=sys.stderr)
                return 1
            return 0
    except (OSError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
        print("Wi-Fi switch failed:", exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
