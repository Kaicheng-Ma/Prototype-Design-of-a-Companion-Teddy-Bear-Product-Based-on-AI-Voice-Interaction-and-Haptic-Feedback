"""Detect the English phrase "Hi ESP" locally in ESP microphone PCM.

PocketSphinx runs on the PC because this board currently resets while
initializing either bundled ESP-SR Hi ESP model. No audio or transcript is
sent to a cloud service until the wake gate opens.
"""

from __future__ import annotations

FRAME_BYTES = 640  # 20 ms of 16 kHz, mono, signed 16-bit audio.


class OfflineWake:
    """Incremental keyword spotting with an explicit ESP pronunciation."""

    def __init__(self, *, threshold: float = 1e-20) -> None:
        if not 0 < threshold < 1:
            raise ValueError("Wake threshold must be between zero and one")
        try:
            from pocketsphinx import Config, Decoder
        except ImportError as exc:
            raise RuntimeError(
                "PocketSphinx is missing; install pocketsphinx>=5,<6 "
                "in the Python environment used to launch the assistant"
            ) from exc
        config = Config(lm=None, samprate=16000, kws_threshold=threshold,
                        loglevel="FATAL")
        self.decoder = Decoder(config)
        # The bundled CMU dictionary contains "hi" but omits the acronym.
        self.decoder.add_word("esp", "IY EH S P IY", False)
        self.decoder.add_keyphrase("hi_esp", "hi esp")
        self.decoder.activate_search("hi_esp")
        self.decoder.start_utt()
        self.cooldown_until = 0.0

    def reset(self) -> None:
        """Drop recognizer history after a serial stream discontinuity."""
        self.decoder.end_utt()
        self.decoder.start_utt()
        self.cooldown_until = 0.0

    def feed(self, pcm: bytes, now: float) -> bool:
        """Consume one validated microphone frame and report a new wake."""
        if len(pcm) != FRAME_BYTES:
            raise ValueError("Expected one 20 ms PCM frame")
        if now < self.cooldown_until:
            return False
        self.decoder.process_raw(pcm, False, False)
        hypothesis = self.decoder.hyp()
        if hypothesis is None or hypothesis.hypstr.lower() != "hi esp":
            return False
        self.decoder.end_utt()
        self.decoder.start_utt()
        self.cooldown_until = now + 1.0
        return True
