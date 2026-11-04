"""English voice and contextual hardware control over USB or local TCP.

The board streams microphone PCM; a local Hi ESP detector gates cloud calls. Voice
activity detection separates turns, so the user never presses BOOT. Cloud ASR and Qwen run in a
worker while the microphone stays live; new speech interrupts ESP playback and
supersedes stale replies. The board confirms each AI-selected hardware action.
Only six successful turns remain in memory. The PC discovers an already
provisioned Wi-Fi board first, then falls back to the USB framed protocol.
"""

from __future__ import annotations

import argparse
import base64
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
import io
import json
import math
import os
import queue
from pathlib import Path
import shutil
import struct
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
import wave
import zlib

from pc_speech import synthesize_english
from socket_port import SocketPort
from transport_discovery import discover_wifi_host
from wifi_endpoint import remember_host, remembered_host, valid_host
from esp_speech import EspSpeaker
from offline_wake import OfflineWake
from wake_session import WakeSession
from voice_activity import FRAME_BYTES, MotorNoiseGuard, SpeechDetector, frame_level
from component_pool import (Plan, PlanConsistencyError, PlanError, action_outcome_text,
                            board_state_matches_action, completed_action_reply,
                            make_planner_messages, normalize_requested_main_color,
                            normalize_requested_vibration_duration,
                            parse_plan, to_device_command,
                            validate_light_off_plan)

try:
    import serial
except ImportError as exc:
    raise SystemExit("pyserial is missing. Use the bundled ESP-IDF Python environment.") from exc


VERSION = 2
HELLO = 1
AUDIO_START = 2
AUDIO_DATA = 3
AUDIO_END = 4
ERROR = 5
CONTROL_RESULT = 6
WAKE_DETECTED = 7
TRANSPORT_RESULT = 8
ASSISTANT_MODE = 9
MAX_FRAME_BYTES = 2048
MAX_RECORD_SECONDS = 15
DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_CHAT_MODEL = "qwen3.7-plus"
# Raise the quiet-room floor slightly; four consecutive frames reject brief
# knocks without taking away the user's --vad-rms tuning control.
DEFAULT_VAD_RMS = 95.0
class ProtocolError(Exception):
    """A received frame or audio turn failed transport validation."""


class ApiFailure(Exception):
    """A cloud API call failed without exposing the request or API key."""


@dataclass(frozen=True)
class Frame:
    kind: int
    sequence: int
    payload: bytes


def cobs_decode(encoded: bytes) -> bytes:
    """Reverse COBS encoding and reject malformed or truncated code blocks."""
    if not encoded or b"\x00" in encoded:
        raise ProtocolError("Invalid COBS frame")
    result = bytearray()
    position = 0
    while position < len(encoded):
        code = encoded[position]
        position += 1
        end = position + code - 1
        if code == 0 or end > len(encoded):
            raise ProtocolError("Truncated COBS frame")
        result.extend(encoded[position:end])
        position = end
        if code < 255 and position < len(encoded):
            result.append(0)
    return bytes(result)


def decode_frame(encoded: bytes) -> Frame:
    """Validate protocol version, declared length, and IEEE CRC32."""
    raw = cobs_decode(encoded)
    if len(raw) < 10:
        raise ProtocolError("Frame is shorter than its header")
    version, kind, sequence, length = struct.unpack_from("<BBHH", raw)
    if version != VERSION or len(raw) != 6 + length + 4:
        raise ProtocolError("Unexpected protocol version or payload length")
    actual_crc = struct.unpack_from("<I", raw, 6 + length)[0]
    if zlib.crc32(raw[: 6 + length]) != actual_crc:
        raise ProtocolError("Audio frame CRC mismatch")
    return Frame(kind, sequence, raw[6 : 6 + length])


def validated_pcm_frame(frame: Frame, expected_sequence: int) -> bytes:
    """Reject a missing USB packet before speech segmentation sees the audio."""
    if frame.kind != AUDIO_DATA or frame.sequence != expected_sequence or len(frame.payload) != FRAME_BYTES:
        raise ProtocolError("Missing or malformed continuous microphone frame")
    return frame.payload


class FrameReader:
    """Reassemble delimiter-separated USB chunks without assuming read sizes."""

    def __init__(self, port: serial.Serial) -> None:
        self.port = port
        self.pending = bytearray()

    def next_frame(self, *, strict: bool = False) -> Frame | None:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            marker = self.pending.find(0)
            if marker >= 0:
                if marker > MAX_FRAME_BYTES:
                    del self.pending[: marker + 1]
                    if strict:
                        raise ProtocolError("Oversized USB frame")
                    continue
                encoded = bytes(self.pending[:marker])
                del self.pending[: marker + 1]
                try:
                    return decode_frame(encoded)
                except ProtocolError:
                    if strict:
                        raise
                    # ROM and bootloader text before HELLO is not a protocol frame.
                    continue
            chunk = self.port.read(self.port.in_waiting or 1)
            if chunk:
                self.pending.extend(chunk)
                # A single USB read may contain several valid short frames.
                if len(self.pending) > MAX_FRAME_BYTES and 0 not in self.pending:
                    self.pending.clear()
                    if strict:
                        raise ProtocolError("Oversized or unsynchronized audio frame")
        return None


def pcm_to_wav(pcm: bytes) -> bytes:
    """Wrap verified 16-bit mono samples in a standard WAV file for ASR."""
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(pcm)
    return output.getvalue()


def audio_statistics(pcm: bytes) -> tuple[float, int]:
    """Give quick signal evidence without saving a user's speech by default."""
    count = len(pcm) // 2
    if count == 0:
        return 0.0, 0
    samples = struct.unpack(f"<{count}h", pcm)
    rms = math.sqrt(sum(sample * sample for sample in samples) / count)
    peak = max(abs(sample) for sample in samples)
    return rms, peak


def response_text(data: dict[str, Any]) -> str:
    """Extract non-streaming Qwen or ASR text while rejecting empty replies."""
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ApiFailure("The cloud response did not contain a message") from exc
    if isinstance(content, str):
        answer = content.strip()
    elif isinstance(content, list):
        answer = " ".join(
            item.get("text", "") for item in content if isinstance(item, dict)
        ).strip()
    else:
        answer = ""
    if not answer:
        raise ApiFailure("The cloud response contained no usable English text")
    return answer


def post_chat(base_url: str, key: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Use the documented DashScope-compatible HTTPS endpoint without extra SDKs."""
    endpoint = base_url.rstrip("/") + "/chat/completions"
    request = Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=75) as response:
            result = json.load(response)
    except HTTPError as exc:
        # Do not echo request data, headers, or credentials in terminal logs.
        raise ApiFailure(f"Cloud API returned HTTP {exc.code}; check region, model access, and key") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise ApiFailure("Cloud API could not be reached; check the PC network connection") from exc
    if not isinstance(result, dict):
        raise ApiFailure("Cloud API returned an invalid response")
    return result


def transcribe(wav_data: bytes, base_url: str, key: str, model: str) -> str:
    """Send a Base64 WAV as English audio to Qwen's non-real-time ASR."""
    if len(wav_data) > 7_000_000:
        raise ApiFailure("The recorded WAV is too large for this ASR request")
    data_uri = "data:audio/wav;base64," + base64.b64encode(wav_data).decode("ascii")
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "input_audio", "input_audio": {"data": data_uri}}
        ]}],
        "stream": False,
        "asr_options": {"language": "en", "enable_itn": False},
    }
    return response_text(post_chat(base_url, key, payload))


def chat_request(model: str, messages: list[dict[str, str]]) -> dict[str, Any]:
    """Disable Qwen hybrid-model reasoning for faster conversational replies."""
    return {"model": model, "messages": messages, "stream": False,
            "enable_thinking": False}


class Conversation:
    """Keep six user/assistant pairs, including clarification, for context."""

    def __init__(self, base_url: str, key: str, model: str) -> None:
        self.base_url = base_url
        self.key = key
        self.model = model
        self.history: deque[dict[str, str]] = deque(maxlen=12)

    def answer(self, user_text: str, state: dict[str, Any] | None = None) -> str:
        # Text-only mode previews plans; it never sends a device command.
        plan = plan_turn(self.base_url, self.key, self.model, list(self.history),
                         user_text, state or {})
        answer = plan.response
        if plan.actions:
            answer += " (Hardware preview only; no device command was sent.)"
        self.history.append({"role": "user", "content": user_text})
        self.history.append({"role": "assistant", "content": answer})
        return answer


def plan_turn(base_url: str, key: str, model: str, history: list[dict[str, str]],
              user_text: str, state: dict[str, Any]) -> Plan:
    """Validate Qwen's plan and retry one malformed or inconsistent reply."""
    messages = make_planner_messages(history, user_text, state)
    for attempt in range(2):
        raw = response_text(post_chat(base_url, key, chat_request(model, messages)))
        try:
            plan = parse_plan(raw)
            validate_light_off_plan(user_text, plan)
            # Repair explicit duration words after the model selected vibration.
            return normalize_requested_vibration_duration(
                user_text, normalize_requested_main_color(user_text, plan))
        except PlanError as exc:
            if attempt:
                raise
            # A second model pass can repair malformed JSON or an action that
            # contradicts the spoken reply, without touching the board.
            messages.insert(2, {"role": "system", "content":
                            "Correct the previous response: " + str(exc) +
                            ". Re-read the latest user request and device state. "
                            "For ordinary conversation use respond with no actions; "
                            "clarify only an unresolved hardware-control ambiguity. "
                            "Every main-light action needs explicit power. For OFF, use only power=false; "
                            "for color or brightness, use power=true. Return one valid JSON plan only."})
    raise PlanError("The model did not return a valid plan after retry")


def save_wav(directory: Path, wav_data: bytes) -> Path:
    """Persist diagnostic audio only when the user explicitly supplies a folder."""
    directory.mkdir(parents=True, exist_ok=True)
    filename = "voice-hardware-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".wav"
    target = directory / filename
    target.write_bytes(wav_data)
    return target


SERIAL_WRITE_LOCK = threading.Lock()


def write_port(port: serial.Serial | None, data: bytes) -> int:
    """Keep binary speech packets and control commands separate on COM6."""
    if port is None:
        raise RuntimeError("ESP32 serial port is not open")
    with SERIAL_WRITE_LOCK:
        return port.write(data)


def wait_for_hello(reader: FrameReader, port: serial.Serial) -> str:
    """Accept a buffered stream HELLO or request one without dropping bytes."""
    write_port(port, b"H\n")
    deadline = time.monotonic() + 7
    while time.monotonic() < deadline:
        frame = reader.next_frame()
        if frame is not None and frame.kind == HELLO:
            message = frame.payload.decode("ascii", errors="replace")
            if "VOICE_HARDWARE_READY" not in message:
                raise ProtocolError("The board is not running merged voice/hardware firmware")
            if "speaker-i2s" not in message:
                raise ProtocolError("Flash the merged firmware with ESP speaker support first")
            print("Device:", message)
            return message
    raise ProtocolError("No merged-firmware HELLO; check COM port and flashed firmware")


def refresh_wifi_host_from_usb(reader: FrameReader, port: serial.Serial) -> str | None:
    """Recover a changed DHCP address when LAN broadcast discovery is blocked.

    This optional status query runs before audio streaming starts. A missing or
    malformed receipt leaves the working USB session alone; credentials are
    neither requested nor logged.
    """
    write_port(port, b"W?\n")
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        frame = reader.next_frame()
        if frame is None or frame.kind != TRANSPORT_RESULT:
            continue
        try:
            result = json.loads(frame.payload)
            status = result["status"]
            address = valid_host(status["ip"]) if status["connected"] is True else None
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None
        if address and remember_host(address):
            return address
        return None
    return None


def send_device_command(port: serial.Serial, request_id: int,
                        command: dict[str, Any]) -> None:
    """Send one bounded control line on the live audio connection."""
    payload = json.dumps({"id": request_id, **command}, separators=(",", ":")).encode("ascii")
    if len(payload) >= 384:
        raise ProtocolError("Hardware command exceeds the firmware input limit")
    write_port(port, b"C" + payload + b"\n")


def parse_control_result(frame: Frame) -> dict[str, Any]:
    """Require a well-formed ID and success flag before trusting device state."""
    try:
        result = json.loads(frame.payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError("Malformed hardware response") from exc
    if (not isinstance(result, dict) or type(result.get("id")) is not int or
            type(result.get("ok")) is not bool or not isinstance(result.get("state"), dict)):
        raise ProtocolError("Incomplete hardware response")
    return result


def get_device_state(reader: FrameReader, port: serial.Serial) -> dict[str, Any]:
    """Read the real device capabilities before any AI-planned action."""
    send_device_command(port, 1, {"cmd": "state"})
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        frame = reader.next_frame()
        if frame is not None and frame.kind == CONTROL_RESULT:
            result = parse_control_result(frame)
            if result["id"] == 1 and result["ok"]:
                return result["state"]
    raise ProtocolError("No hardware state response from merged firmware")


def reset_device_outputs(reader: FrameReader, port: serial.Serial,
                         first_id: int = 2) -> tuple[dict[str, Any], int]:
    """Physically command all outputs OFF when the PC assistant attaches.

    Repeating the WS2812 zero frame also covers a missed first LED update.
    The returned state is the board's acknowledgement, not optical feedback.
    """
    actions = (
        {"component": "main_light", "power": False},
        {"component": "main_light", "power": False},
        {"component": "secondary_light", "power": False},
        {"component": "fan", "power": False},
        {"component": "vibration", "power": False},
    )
    state: dict[str, Any] = {}
    request_id = first_id - 1
    for action in actions:
        request_id += 1
        send_device_command(port, request_id, to_device_command(action))
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            frame = reader.next_frame()
            if frame is None or frame.kind != CONTROL_RESULT:
                continue
            result = parse_control_result(frame)
            if result["id"] != request_id:
                continue
            if not board_state_matches_action(action, result):
                raise ProtocolError(f"Startup reset failed for {action['component']}: " +
                                    str(result.get("error", "board state did not match")))
            state = result["state"]
            break
        else:
            raise ProtocolError(f"Startup reset timed out for {action['component']}")
    return state, request_id


def connection_setup_policy(initialized: bool, start_paused: bool) -> tuple[bool, bytes]:
    """Reset hardware once per host launch, then preserve it on link recovery.

    A temporary TCP disconnect must not turn a bounded fan run off by replaying
    the startup reset or the --start-paused command. Query the ESP button mode
    on reconnect so the host follows the board's actual physical state.
    """
    if initialized:
        return False, b"B?\n"
    return True, b"B0\n" if start_paused else b"B1\n"


def read_terminal_commands(target: queue.SimpleQueue[str]) -> None:
    """Read text commands once across Wi-Fi retries, not once per connection."""
    while True:
        try:
            line = input().strip().lower()
        except (EOFError, OSError):
            return
        if line in ("/on", "/off", "/status"):
            target.put(line)


def cloud_turn(wav_data: bytes, base_url: str, key: str, asr_model: str,
               chat_model: str, history: list[dict[str, str]],
               state: dict[str, Any]) -> tuple[str, Plan]:
    """Transcribe and reason in a worker while the microphone stays live."""
    transcript = transcribe(wav_data, base_url, key, asr_model)
    try:
        plan = plan_turn(base_url, key, chat_model, history, transcript, state)
    except PlanError:
        # A malformed model reply never triggers hardware. Do not frame an
        # ordinary chat request as missing a component or force clarification.
        plan = Plan("respond", "Sorry, I lost the thread for a moment. I'm here with you.", ())
    return transcript, plan


def run_serial(args: argparse.Namespace, key: str | None,
               session_lifecycle: dict[str, bool] | None = None,
               terminal_commands: queue.SimpleQueue[str] | None = None) -> int:
    """Keep one selected transport live through VAD and interruptible speech."""
    if session_lifecycle is None:
        session_lifecycle = {"initialized": False}
    if terminal_commands is None:
        terminal_commands = queue.SimpleQueue()
        threading.Thread(target=read_terminal_commands,
                         args=(terminal_commands,), daemon=True).start()
    conversation = Conversation(args.base_url, key, args.chat_model) if key else None
    detector = SpeechDetector(minimum_rms=args.vad_rms)
    motor_noise = MotorNoiseGuard()
    # The writer binds after COM6 opens; all outgoing operations share a lock.
    speaker = EspSpeaker(lambda data: write_port(serial_port, data))
    workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="voice_hardware")
    pending: dict[Future[Any], tuple[str, int]] = {}
    temporary_audio = Path(tempfile.mkdtemp(prefix="voice-hardware-tts-"))
    generation = 0
    expected_sequence = 0
    stream_started = False
    frames_seen = 0
    max_rms = 0.0
    last_data_at = time.monotonic()
    started_at = 0.0
    device_state: dict[str, Any] = {}
    serial_port: serial.Serial | None = None
    assistant_enabled = False
    active_plan: dict[str, Any] | None = None
    motor_tts_ticket: int | None = None
    next_request_id = 1
    wake_session = WakeSession(required=False)
    pc_wake: OfflineWake | None = None
    last_heartbeat = 0.0
    wifi_promotion = threading.Event()
    stop_wifi_monitor = threading.Event()

    def monitor_wifi_after_usb_fallback() -> None:
        """Recheck Wi-Fi without blocking 20 ms USB audio handling."""
        while not stop_wifi_monitor.wait(5):
            cached = remembered_host()
            if cached:
                try:
                    with SocketPort(cached, connect_timeout=0.6):
                        wifi_promotion.set()
                        return
                except OSError:
                    pass
            if discover_wifi_host(timeout=0.6):
                wifi_promotion.set()
                return

    def set_face(state: bytes) -> None:
        """Send a tiny optional OLED cue; audio and hardware control stay primary."""
        if serial_port is not None:
            write_port(serial_port, b"E" + state)

    def say(transcript: str, answer: str, ticket: int) -> None:
        """Record the reply or clarification and queue optional English speech."""
        print("Assistant:", answer, flush=True)
        assert conversation is not None
        conversation.history.append({"role": "user", "content": transcript})
        conversation.history.append({"role": "assistant", "content": answer})
        wake_session.reply_finished(time.monotonic())
        if args.tts and ticket == generation:
            output = temporary_audio / f"reply-{ticket}.wav"
            pending[workers.submit(synthesize_english, answer, output)] = ("tts", ticket)
        else:
            set_face(b"I")

    def send_next_action(*, repeat: bool = False) -> None:
        """Send only one validated action at a time and await its board receipt."""
        nonlocal next_request_id, motor_tts_ticket
        assert active_plan is not None and serial_port is not None
        action = active_plan["plan"].actions[active_plan["index"]]
        if not repeat:
            # An OFF request re-sends the WS2812 zero frame before speaking.
            active_plan["repeat_left"] = 2 if action["component"] == "main_light" and \
                action["power"] is False else 1
        command = to_device_command(action)
        if command["cmd"] == "vibration" and command["power"] is True:
            # Arm before the board receipt: motor startup noise can arrive in
            # microphone frames before the control ACK reaches the host.
            motor_noise.start(time.monotonic(), command.get("intensity", device_state.get(
                "vibration", {}).get("intensity", 50)),
                              command.get("duration_ms", 0))
            motor_tts_ticket = active_plan["ticket"] if args.tts else None
        next_request_id += 1
        active_plan["waiting_id"] = next_request_id
        active_plan["requested_cmd"] = command["cmd"]
        active_plan["sent_at"] = time.monotonic()
        send_device_command(serial_port, next_request_id, command)
        print("Hardware request:", command, flush=True)

    def finish_actions() -> None:
        """Use the natural AI reply only after every board action succeeds."""
        nonlocal active_plan, motor_tts_ticket
        assert active_plan is not None
        batch = active_plan
        active_plan = None
        outcome = action_outcome_text(batch["results"])
        answer = completed_action_reply(batch["plan"], batch["results"])
        if batch["cancelled"]:
            if motor_tts_ticket == batch["ticket"]:
                motor_tts_ticket = None
            print("Earlier hardware outcome:", outcome, flush=True)
            return
        say(batch["transcript"], answer, batch["ticket"])

    def collect_finished() -> None:
        """Apply only responses for the latest spoken turn."""
        nonlocal pending, active_plan, motor_tts_ticket
        for future, (kind, ticket) in list(pending.items()):
            if not future.done():
                continue
            if kind == "cloud" and active_plan is not None:
                # Finish or cancel the prior physical request before a new plan.
                continue
            del pending[future]
            try:
                result = future.result()
            except Exception as exc:
                if kind == "tts" and motor_tts_ticket == ticket:
                    motor_tts_ticket = None
                # Background API and TTS failures must not stop live microphone reads.
                if ticket == generation:
                    detail = str(exc) if isinstance(exc, (ApiFailure, PlanError, RuntimeError,
                                                          OSError, TimeoutError)) else type(exc).__name__
                    print(f"{kind.upper()} failed: {detail}", flush=True)
                continue
            if ticket != generation:
                if kind == "tts":
                    print("Discarded superseded speech reply after a newer detected turn.",
                          flush=True)
                    if motor_tts_ticket == ticket:
                        motor_tts_ticket = None
                    Path(result).unlink(missing_ok=True)
                continue
            if kind == "cloud":
                transcript, plan = result
                print("You (ASR):", transcript, flush=True)
                if not plan.actions:
                    say(transcript, plan.response, ticket)
                else:
                    active_plan = {"ticket": ticket, "transcript": transcript,
                                   "plan": plan, "index": 0, "results": [],
                                   "cancelled": False}
                    send_next_action()
            elif kind == "tts":
                try:
                    speaker.start(Path(result))
                    set_face(b"S")
                    if motor_tts_ticket == ticket:
                        motor_tts_ticket = None
                    print("Speaking English; you can interrupt by talking.", flush=True)
                except (OSError, RuntimeError) as exc:
                    if motor_tts_ticket == ticket:
                        motor_tts_ticket = None
                    print("TTS playback failed:", exc, flush=True)

    try:
        # The same parser, speaker packets, wake logic, and controls run over
        # either byte stream. A verified last IP bypasses blocked UDP broadcast;
        # stale addresses fail quickly before discovery and USB fallback.
        active_transport = args.transport
        connection = None
        if args.transport in ("wifi", "auto"):
            candidates = [args.wifi_host] if args.wifi_host else []
            if not candidates:
                cached = remembered_host()
                if cached:
                    candidates.append(cached)
                discovered = discover_wifi_host(timeout=1.5)
                if discovered and discovered not in candidates:
                    candidates.append(discovered)
            for host in candidates:
                try:
                    connection = SocketPort(host, connect_timeout=2 if args.transport == "auto" else 7)
                    active_transport = "wifi"
                    print("Transport: Wi-Fi", host, flush=True)
                    break
                except OSError as exc:
                    if args.transport == "wifi":
                        raise
                    print("Wi-Fi service unavailable at", host + "; trying next path:",
                          type(exc).__name__,
                          flush=True)
            if connection is None and args.transport == "wifi":
                raise ProtocolError("No ESP32 LAN endpoint; specify --wifi-host")
        if connection is None:
            try:
                connection = serial.Serial(args.port, 115200, timeout=0.2,
                                           write_timeout=3)
            except (OSError, serial.SerialException) as exc:
                if args.transport == "auto":
                    # Report both failed paths: a missing COM port is expected
                    # when the board has moved to independent power.
                    raise ProtocolError(
                        f"ESP Wi-Fi was not discovered, and USB {args.port} is "
                        "unavailable. Provision a real 2.4 GHz network over "
                        "USB first; if the board has an IP, use --wifi-host "
                        "<ESP_IP> to bypass blocked LAN discovery."
                    ) from exc
                raise
            active_transport = "usb"
            print("Transport: USB", args.port, flush=True)
            if args.transport == "auto":
                threading.Thread(target=monitor_wifi_after_usb_fallback,
                                 daemon=True).start()
        with connection as port:
            serial_port = port
            reader = FrameReader(port)
            hello = wait_for_hello(reader, port)
            if active_transport == "usb" and args.transport == "auto" \
                    and "wifi-optional" in hello:
                address = refresh_wifi_host_from_usb(reader, port)
                if address:
                    print("ESP Wi-Fi address refreshed over USB:", address,
                          flush=True)
            require_wake = not args.no_wake and (not args.capture_only or args.wake_test)
            # Prefer ESP-SR when a working firmware advertises it; otherwise
            # spot the same phrase offline on the PC from the live mic stream.
            if require_wake and "wake=hi-esp" not in hello:
                pc_wake = OfflineWake(threshold=args.wake_threshold)
            wake_session = WakeSession(required=require_wake)
            device_state = get_device_state(reader, port)
            reset_outputs, mode_command = connection_setup_policy(
                session_lifecycle["initialized"], args.start_paused)
            if reset_outputs:
                print("Hardware state before reset:", json.dumps(device_state), flush=True)
                device_state, next_request_id = reset_device_outputs(reader, port)
                print("Hardware outputs reset to OFF:", json.dumps(device_state), flush=True)
            else:
                # The ESP itself caps fan runtime. A transport retry must not
                # silently issue fan OFF or reset lights and vibration.
                print("Reconnected; hardware state preserved:",
                      json.dumps(device_state), flush=True)
            write_port(port, mode_command)
            mode_deadline = time.monotonic() + 5
            while time.monotonic() < mode_deadline:
                mode_frame = reader.next_frame()
                if mode_frame is not None and mode_frame.kind == ASSISTANT_MODE:
                    assistant_enabled = bool(json.loads(mode_frame.payload)["enabled"])
                    break
            else:
                raise ProtocolError("No assistant button/mode response from board")
            session_lifecycle["initialized"] = True
            write_port(port, b"S\n")
            if assistant_enabled:
                set_face(b"I")
            print("Assistant mode:", "ON" if assistant_enabled else "PAUSED",
                  "(button or /on /off /status)", flush=True)
            if not assistant_enabled:
                print("Paused: press GPIO13 button or type /on, then say 'Hi ESP' to wake.",
                      flush=True)
            elif args.wake_test:
                print("WAKE TEST ONLY: say 'Hi ESP'. AI chat and hardware control are disabled. "
                      "Restart without --wake-test for the full assistant; Ctrl+C exits.",
                      flush=True)
            elif require_wake:
                location = "ESP32" if pc_wake is None else "PC"
                print(f"Say 'Hi ESP' to wake me ({location} offline detection). "
                      "Follow-up turns stay open for 25 seconds; Ctrl+C exits.", flush=True)
            else:
                print("Listening automatically. Speak English and pause to finish; Ctrl+C exits.",
                      flush=True)
            started_at = time.monotonic()
            while True:
                if wifi_promotion.is_set():
                    print("Wi-Fi appeared; switching from USB to preferred LAN link.",
                          flush=True)
                    return 3
                if time.monotonic() - last_heartbeat >= 2:
                    # Unlike USB cable enumeration, this proves an assistant
                    # process actually owns the current connection.
                    write_port(port, b"K\n")
                    last_heartbeat = time.monotonic()
                while not terminal_commands.empty():
                    request = terminal_commands.get_nowait()
                    write_port(port, {"/on": b"B1\n", "/off": b"B0\n",
                                      "/status": b"B?\n"}[request])
                if assistant_enabled:
                    collect_finished()
                if active_plan is not None and time.monotonic() - active_plan["sent_at"] > 6:
                    if active_plan["requested_cmd"] == "vibration":
                        motor_noise.stop()
                        if motor_tts_ticket == active_plan["ticket"]:
                            motor_tts_ticket = None
                    active_plan["results"].append({"ok": False, "requested_cmd": active_plan["requested_cmd"],
                                                   "error": "no confirmation arrived from the board"})
                    finish_actions()
                if speaker.path is not None and not speaker.playing:
                    # Natural completion leaves the board sending digital silence.
                    speaker.finish()
                    wake_session.reply_finished(time.monotonic())
                    set_face(b"I")
                if args.probe_seconds and time.monotonic() - started_at >= args.probe_seconds:
                    print(f"Stream probe: {frames_seen} PCM frames, {frames_seen / 50:.2f}s, "
                          f"maximum frame RMS {max_rms:.0f}; no cloud calls.", flush=True)
                    return 0 if frames_seen >= args.probe_seconds * 35 else 1
                try:
                    frame = reader.next_frame(strict=stream_started)
                except ProtocolError as exc:
                    print("Stream validation failed:", exc, flush=True)
                    detector.reset()
                    if pc_wake is not None:
                        pc_wake.reset()
                    wake_session.reset_utterance()
                    stream_started = False
                    write_port(port, b"P\nS\n")
                    continue
                if frame is None:
                    if assistant_enabled and time.monotonic() - last_data_at > 4:
                        print("Waiting for live microphone frames; restarting stream.", flush=True)
                        write_port(port, b"P\nS\n")
                        last_data_at = time.monotonic()
                    continue
                if frame.kind == ASSISTANT_MODE:
                    mode = json.loads(frame.payload)
                    enabled = mode.get("enabled")
                    if type(enabled) is not bool:
                        raise ProtocolError("Malformed assistant mode response")
                    if assistant_enabled != enabled:
                        assistant_enabled = enabled
                        generation += 1
                        speaker.stop()
                        motor_noise.stop()
                        detector.reset()
                        if pc_wake is not None:
                            pc_wake.reset()
                        wake_session = WakeSession(required=require_wake)
                        if active_plan is not None:
                            active_plan["cancelled"] = True
                        active_plan = None
                        stream_started = False
                        last_data_at = time.monotonic()
                    print("Assistant mode:", "ON" if enabled else "PAUSED",
                          "via", mode.get("source", "board"), flush=True)
                    continue
                if not assistant_enabled:
                    continue
                if frame.kind == AUDIO_END:
                    stream_started = False
                    detector.reset()
                    continue
                if frame.kind == CONTROL_RESULT:
                    result = parse_control_result(frame)
                    if isinstance(result.get("state"), dict):
                        device_state = result["state"]
                        vibration = device_state.get("vibration", {})
                        if vibration.get("power") is False:
                            motor_noise.stop()
                    if active_plan is None or result["id"] != active_plan["waiting_id"]:
                        print("Unmatched hardware response:", result["id"], flush=True)
                        continue
                    action = active_plan["plan"].actions[active_plan["index"]]
                    if result["ok"] and not board_state_matches_action(action, result):
                        # Do not speak a success line when ACK and reported state disagree.
                        result["ok"] = False
                        result["error"] = "board state did not match the requested control"
                    result["requested_cmd"] = active_plan["requested_cmd"]
                    if result["requested_cmd"] == "vibration" and not result["ok"]:
                        motor_noise.stop()
                        if motor_tts_ticket == active_plan["ticket"]:
                            motor_tts_ticket = None
                    print("Hardware result:", json.dumps(result), flush=True)
                    active_plan["repeat_left"] -= 1
                    if active_plan["repeat_left"] > 0:
                        send_next_action(repeat=True)
                        continue
                    active_plan["results"].append(result)
                    active_plan["index"] += 1
                    if active_plan["cancelled"] or active_plan["index"] >= len(active_plan["plan"].actions):
                        finish_actions()
                    else:
                        send_next_action()
                    continue
                if frame.kind == WAKE_DETECTED:
                    if frame.payload != b"Hi ESP":
                        raise ProtocolError("Unexpected wake-word event")
                    now = time.monotonic()
                    was_open = wake_session.is_open(now)
                    wake_session.wake(now)
                    print("Offline wake detected on ESP32: Hi ESP", flush=True)
                    if args.wake_test:
                        print("Wake test only; restart without --wake-test for AI chat and controls.",
                              flush=True)
                    else:
                        print("Wake active; speak your English request.", flush=True)
                    if not was_open:
                        # A local wake may arrive after VAD began this phrase.
                        generation += 1
                        speaker.stop()
                        if active_plan is not None:
                            active_plan["cancelled"] = True
                    continue
                if frame.kind == AUDIO_START:
                    if len(frame.payload) != 8 or struct.unpack("<IHH", frame.payload) != (16000, 1, 16):
                        raise ProtocolError("Unexpected live microphone format")
                    detector.reset()
                    if pc_wake is not None:
                        pc_wake.reset()
                    wake_session.reset_utterance()
                    expected_sequence = 0
                    stream_started = True
                    last_data_at = time.monotonic()
                    continue
                if frame.kind == ERROR:
                    print("Device error:", frame.payload.decode("ascii", errors="replace"))
                    continue
                if frame.kind != AUDIO_DATA or not stream_started:
                    continue
                try:
                    pcm_frame = validated_pcm_frame(frame, expected_sequence)
                except ProtocolError as exc:
                    # Restart at a fresh AUDIO_START so a lost USB packet cannot
                    # silently corrupt the current utterance or terminate chat.
                    print("Stream validation failed:", exc, flush=True)
                    detector.reset()
                    if pc_wake is not None:
                        pc_wake.reset()
                    wake_session.reset_utterance()
                    stream_started = False
                    write_port(port, b"P\nS\n")
                    continue
                expected_sequence = (expected_sequence + 1) & 0xFFFF
                frames_seen += 1
                last_data_at = time.monotonic()
                # A latched vibration needs to remain voice-controllable even
                # after the ordinary 25-second follow-up window would expire.
                if motor_noise.active and motor_noise.deadline == float("inf"):
                    wake_session.wake(last_data_at)
                # Classify motor startup before the wake detector too: a false
                # "Hi ESP" during Piper synthesis would cancel that reply.
                motor_startup, motor_threshold = motor_noise.assess(
                    pcm_frame, last_data_at,
                    learn=not speaker.playing and not detector.active)
                motor_reply_pending = motor_tts_ticket == generation and not speaker.playing
                if pc_wake is not None and not motor_startup and not motor_reply_pending \
                        and pc_wake.feed(pcm_frame, last_data_at):
                    was_open = wake_session.is_open(last_data_at)
                    wake_session.wake(last_data_at)
                    print("Offline wake detected on PC: Hi ESP", flush=True)
                    if args.wake_test:
                        print("Wake test only; restart without --wake-test for AI chat and controls.",
                              flush=True)
                    else:
                        print("Wake active; speak your English request.", flush=True)
                    if not was_open:
                        generation += 1
                        speaker.stop()
                        if active_plan is not None:
                            active_plan["cancelled"] = True
                if args.probe_seconds:
                    max_rms = max(max_rms, frame_level(pcm_frame)[0])
                    continue
                if args.wake_test:
                    continue
                if motor_reply_pending:
                    # No audible reply exists yet to interrupt. In particular,
                    # do not let motor hum silently discard the Piper result.
                    detector.reset()
                    continue
                echo, playback_threshold = speaker.echo_evidence(pcm_frame, last_data_at)
                event = detector.feed(pcm_frame, suppress=echo or motor_startup,
                                      extra_minimum=max(playback_threshold,
                                                        motor_threshold),
                                      start_frames=8 if speaker.playing else 4)
                if event.started:
                    # Unwoken background speech cannot interrupt playback or use ASR.
                    if wake_session.speech_started(last_data_at):
                        generation += 1
                        if speaker.path is not None and speaker.playing:
                            print("Playback interrupted by detected speech.", flush=True)
                        speaker.stop()
                        if active_plan is not None:
                            active_plan["cancelled"] = True
                        print("Speech detected; listening...", flush=True)
                        set_face(b"L")
                if event.completed is None:
                    continue
                if not wake_session.accept_completed(last_data_at):
                    print("Ignored speech while waiting for Hi ESP.", flush=True)
                    continue
                pcm = event.completed
                duration = len(pcm) / 32000
                rms, peak = audio_statistics(pcm)
                print(f"Utterance: {duration:.2f}s, RMS {rms:.0f}, peak {peak}.", flush=True)
                set_face(b"P")
                wav_data = pcm_to_wav(pcm)
                if args.save_audio is not None:
                    print("Diagnostic WAV:", save_wav(args.save_audio, wav_data), flush=True)
                if args.capture_only:
                    print("Automatic speech boundary verified; cloud calls are disabled.",
                          flush=True)
                    set_face(b"I")
                    continue
                assert key is not None and conversation is not None
                future = workers.submit(cloud_turn, wav_data, args.base_url, key,
                                        args.asr_model, args.chat_model,
                                        list(conversation.history), dict(device_state))
                pending[future] = ("cloud", generation)
    except KeyboardInterrupt:
        print("\nVoice chat stopped.", flush=True)
        return 0
    except (OSError, serial.SerialException, ProtocolError, RuntimeError) as exc:
        print(f"Live {args.transport} session failed: {exc}", file=sys.stderr)
        return 1
    finally:
        stop_wifi_monitor.set()
        speaker.stop()
        workers.shutdown(wait=False, cancel_futures=True)
        shutil.rmtree(temporary_audio, ignore_errors=True)


def run_text_only(conversation: Conversation) -> int:
    """Check the Qwen key, endpoint, and short context before using the board."""
    print("English text chat is ready. Type /quit to exit.")
    while True:
        try:
            text = input("You: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if text == "/quit":
            return 0
        if not text:
            continue
        try:
            print("Assistant:", conversation.answer(text))
        except (ApiFailure, PlanError) as exc:
            print("Request failed:", exc)


def load_local_config() -> dict[str, str]:
    """Merge private Qwen defaults and project settings without printing keys."""
    # Wi-Fi-only local settings must not hide the previously configured API key.
    fallback = Path(__file__).resolve().parents[2] / "stage2_voice_chat" / "host" / "local_config.env"
    current = Path(__file__).with_name("local_config.env")
    allowed = {"DASHSCOPE_API_KEY", "DASHSCOPE_BASE_URL",
               "DASHSCOPE_ASR_MODEL", "DASHSCOPE_CHAT_MODEL",
               "ESP_WIFI_SSID", "ESP_WIFI_PASSWORD"}
    values: dict[str, str] = {}
    for path in (fallback, current):
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, separator, value = line.partition("=")
            if not separator or key.strip() not in allowed:
                raise ValueError(f"Invalid local configuration entry: {key.strip()}")
            name = key.strip()
            setting = value.strip().strip('"').strip("'")
            if name == "DASHSCOPE_API_KEY" and setting == "PASTE_YOUR_KEY_HERE":
                continue
            values[name] = setting
    return values


def main() -> int:
    """Expose local stream probe, automatic conversation, and cloud checks."""
    try:
        local = load_local_config()
    except (OSError, ValueError) as exc:
        print("Local configuration error:", exc, file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(description="English voice and hardware assistant")
    parser.add_argument("--port", default="COM6", help="ESP32 native USB COM port")
    parser.add_argument("--transport", choices=("auto", "usb", "wifi"), default="auto",
                        help="auto discovers Wi-Fi first and falls back to USB")
    parser.add_argument("--wifi-host", help="optional ESP32 local IP if LAN discovery is blocked")
    parser.add_argument("--base-url", default=os.getenv("DASHSCOPE_BASE_URL", local.get("DASHSCOPE_BASE_URL", DEFAULT_BASE_URL)),
                        help="Model Studio region's compatible-mode base URL")
    parser.add_argument("--asr-model", default=os.getenv("DASHSCOPE_ASR_MODEL", local.get("DASHSCOPE_ASR_MODEL", "qwen3-asr-flash")))
    parser.add_argument("--chat-model", default=os.getenv("DASHSCOPE_CHAT_MODEL", local.get("DASHSCOPE_CHAT_MODEL", DEFAULT_CHAT_MODEL)))
    parser.add_argument("--save-audio", type=Path, metavar="DIR",
                        help="explicitly save each accepted WAV for microphone diagnosis")
    parser.add_argument("--vad-rms", type=float, default=DEFAULT_VAD_RMS,
                        help="minimum 20 ms speech RMS; raise this if noise triggers turns")
    parser.add_argument("--probe-seconds", type=float, default=0.0,
                        help="test continuous ESP32 audio for N seconds without cloud calls")
    parser.add_argument("--no-tts", dest="tts", action="store_false",
                        help="show English answers without ESP speaker output")
    parser.set_defaults(tts=True)
    parser.add_argument("--no-wake", action="store_true",
                        help="use the former always-listening mode for diagnosis")
    parser.add_argument("--start-paused", action="store_true",
                        help="leave the assistant off until GPIO13 button or /on command")
    parser.add_argument("--wake-threshold", type=float, default=1e-20,
                        help="PC keyword spotting threshold; lower values are more sensitive")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--capture-only", action="store_true", help="verify microphone and serial without cloud calls")
    modes.add_argument("--wake-test", action="store_true",
                       help="show offline Hi ESP events without cloud calls")
    modes.add_argument("--text-only", action="store_true", help="check Qwen and short context without the board")
    modes.add_argument("--asr-file", type=Path, metavar="WAV", help="check English ASR on an existing WAV")
    args = parser.parse_args()
    if args.vad_rms < 15 or args.probe_seconds < 0:
        parser.error("--vad-rms must be at least 15 and --probe-seconds cannot be negative")
    if not 0 < args.wake_threshold < 1:
        parser.error("--wake-threshold must be between zero and one")
    if args.probe_seconds or args.wake_test:
        args.capture_only = True
    if args.wake_test and args.no_wake:
        parser.error("--wake-test cannot be combined with --no-wake")
    parsed_url = urlsplit(args.base_url)
    if (parsed_url.scheme != "https" or not parsed_url.hostname or
            not parsed_url.hostname.endswith(".aliyuncs.com") or
            parsed_url.path.rstrip("/") != "/compatible-mode/v1"):
        print("Use an official HTTPS Model Studio compatible-mode base URL for your key's region.",
              file=sys.stderr)
        return 2
    key = os.getenv("DASHSCOPE_API_KEY") or local.get("DASHSCOPE_API_KEY")
    if not args.capture_only and (not key or key == "PASTE_YOUR_KEY_HERE"):
        print("Replace DASHSCOPE_API_KEY in host/local_config.env with your Model Studio key; never paste it into chat or firmware.",
              file=sys.stderr)
        return 2
    if args.text_only:
        return run_text_only(Conversation(args.base_url, key, args.chat_model))
    if args.asr_file:
        try:
            with wave.open(str(args.asr_file), "rb") as audio:
                if (audio.getframerate(), audio.getnchannels(), audio.getsampwidth()) != (16000, 1, 2):
                    raise ValueError("Expected 16 kHz mono 16-bit PCM WAV")
                wav_data = args.asr_file.read_bytes()
            print("You (ASR):", transcribe(wav_data, args.base_url, key, args.asr_model))
            return 0
        except (OSError, ValueError, wave.Error, ApiFailure) as exc:
            print("ASR file check failed:", exc, file=sys.stderr)
            return 1
    if args.transport == "auto" and not args.probe_seconds:
        session_lifecycle = {"initialized": False}
        terminal_commands: queue.SimpleQueue[str] = queue.SimpleQueue()
        threading.Thread(target=read_terminal_commands,
                         args=(terminal_commands,), daemon=True).start()
        while True:
            result = run_serial(args, key, session_lifecycle, terminal_commands)
            if result == 0:
                return 0
            print("Connection unavailable; retrying Wi-Fi then USB in three seconds.",
                  flush=True)
            time.sleep(3)
    return run_serial(args, key)


if __name__ == "__main__":
    raise SystemExit(main())
