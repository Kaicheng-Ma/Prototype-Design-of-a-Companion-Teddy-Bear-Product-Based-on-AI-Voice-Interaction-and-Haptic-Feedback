# Companion Bear: Physical Prototype and Voice-to-Action System

A research and design prototype exploring approachable conversation, visual feedback, and haptic interaction. This repository distinguishes the original classroom bear from a later independently redesigned voice-control system.

## My contribution

Kaicheng Ma led the three-person classroom team advised by Giovanni Santini, developing hardware, firmware, expressions, vibration, assembly and integration. The initial voice program was a teammate contribution and was not fully integrated into a standalone bear. The later voice-to-action architecture is an independent redesign.

## Repository guide

- `classroom/firmware/`: original ESP32 classroom sketch and LCD driver. Retained as historical hardware work, not the entry point for the new system.
- `voice-assistant/main/`: ESP-IDF firmware for the ESP32-S3.
- `voice-assistant/host/`: PC-side audio, wake word, dialogue, transport and validated hardware control, with diagnostics and tests.
- [Final classroom presentation](docs/companion-bear-presentation.pdf).

## Architecture

Microphone → ESP32-S3 → USB or Wi-Fi → PC wake detection and VAD → cloud speech recognition and conversation → validated action plan → ESP32 outputs. Piper on the PC produces English speech. OLED eyes display interaction state. The computer must remain running: wireless transport does not make the assistant standalone.

## Host setup (Windows)

Use Python 3.11 or 3.12 (`audioop` is required; the host also uses Windows audio APIs).

```powershell
python -m venv .venv
.venv/Scripts/Activate.ps1
pip install -r voice-assistant/requirements.txt
$env:DASHSCOPE_API_KEY = "YOUR_PRIVATE_KEY"
$env:PIPER_MODEL = "C:/path/to/en_US-lessac-medium.onnx"
python voice-assistant/host/voice_hardware_assistant.py --help
python voice-assistant/host/voice_hardware_assistant.py --transport usb --port COM6
```

Obtain a Piper voice model and its accompanying JSON configuration separately. Set `PIPER_PYTHON` if Piper is installed in another environment. `.env.example` documents settings; export them in the shell or use the host's ignored `local_config.env`. Never commit real credentials or recordings. Adjust the serial port to your device.

## Firmware

Install ESP-IDF and enter its configured shell. From `voice-assistant`, use `idf.py set-target esp32s3`, `idf.py build`, and `idf.py -p YOUR_PORT flash monitor`. Review pin assignments in `main/` for your own board before connecting peripherals. Board drivers, power supply and wiring remain hardware-specific. The classroom Arduino sketch has a different build flow and must not be mixed with ESP-IDF sources.

## Scope and limitations

The design supports contextual requests, follow-up turns, interruption handling, and bounded hardware commands. This is a prototype, not a therapeutic device or demonstrated treatment. Tests do not replace checks on a physical board. Classroom proposals, survey files, third-party papers, private settings, recordings and build outputs are not part of this curated source distribution. Existing Git history is retained.
