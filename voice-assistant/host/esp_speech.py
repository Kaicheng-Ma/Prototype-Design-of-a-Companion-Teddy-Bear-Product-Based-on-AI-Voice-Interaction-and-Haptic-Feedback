"""Stream local Piper speech to the ESP32 I2S amplifier over the live USB port.

The board still streams its microphone in the opposite direction. Fixed 20 ms
PCM packets are paced in a worker so the main thread can detect an interruption
and send an immediate speaker-stop command without waiting for a whole reply.
"""

from __future__ import annotations

import audioop
from pathlib import Path
import struct
import threading
import time
from typing import Callable

from pc_speech import PcSpeaker, reference_pcm


PACKET_BYTES = 640  # One 20 ms, 16 kHz, signed 16-bit mono frame.


class EspSpeaker(PcSpeaker):
    """Use the existing echo detector with an ESP32 playback transport."""

    def __init__(self, write_port: Callable[[bytes], int]) -> None:
        super().__init__()
        self._write_port = write_port
        self._cancel = threading.Event()
        self._worker: threading.Thread | None = None

    def _stream(self, pcm: bytes) -> None:
        """Prebuffer 80 ms, then feed one bounded packet per 20 ms interval."""
        started = time.monotonic()
        try:
            for index, offset in enumerate(range(0, len(pcm), PACKET_BYTES)):
                if self._cancel.is_set():
                    return
                deadline = started + max(0, index - 4) * 0.02
                if self._cancel.wait(max(0.0, deadline - time.monotonic())):
                    return
                frame = pcm[offset:offset + PACKET_BYTES].ljust(PACKET_BYTES, b"\0")
                if self._write_port(b"A" + frame) != PACKET_BYTES + 1:
                    raise OSError("Incomplete ESP32 speaker packet")
        except OSError as exc:
            # An explicit message makes USB playback failures visible to the user.
            print(f"ESP speaker stream failed: {exc}", flush=True)

    def start(self, path: Path) -> None:
        """Send English PCM to I2S0 while retaining the mic echo reference."""
        self.stop()
        pcm, _ = reference_pcm(path)
        # Moderate speaker level for an uncalibrated small amplifier/speaker.
        pcm = audioop.mul(pcm, 2, 0.35)
        if not pcm:
            raise RuntimeError("Piper produced empty speech audio")
        self.reference_pcm = pcm
        self.reference = struct.unpack(f"<{len(pcm) // 2}h", pcm)
        self.path = path
        self.echo_floor = 0.0
        self.last_echo_at = float("-inf")
        self._cancel = threading.Event()
        self.started_at = time.monotonic()
        self.ends_at = self.started_at + len(pcm) / 32000 + 1.5
        self._worker = threading.Thread(target=self._stream, args=(pcm,),
                                        name="esp-speaker-stream", daemon=True)
        self._worker.start()

    def finish(self) -> None:
        """Release a naturally completed WAV after its final I2S samples drain."""
        if self._worker is not None and self._worker.is_alive():
            self._worker.join(timeout=0.2)
        super().finish()

    def stop(self) -> None:
        """Cancel unsent PCM, then clear buffered sound on the ESP32."""
        if self.path is not None:
            self._cancel.set()
            if self._worker is not None:
                self._worker.join(timeout=3.5)
            try:
                self._write_port(b"X")
            except (OSError, RuntimeError):
                pass  # The serial port may already be closed during exit.
        super().finish()
