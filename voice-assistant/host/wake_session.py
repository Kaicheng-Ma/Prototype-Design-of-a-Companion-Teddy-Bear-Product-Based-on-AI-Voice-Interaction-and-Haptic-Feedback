"""Gate English turns after a local Hi ESP event from ESP or the PC.

This class decides whether a captured utterance may be sent to cloud ASR.
It never guesses the wake phrase from a cloud transcript.
"""

from __future__ import annotations


class WakeSession:
    """Keep natural follow-up turns open for a short time after local wake."""

    def __init__(self, *, required: bool, idle_seconds: float = 25.0) -> None:
        self.required = required
        self.idle_seconds = idle_seconds
        self.deadline = float("-inf")
        self.started_while_open = False

    def is_open(self, now: float) -> bool:
        return not self.required or now <= self.deadline

    def wake(self, now: float) -> None:
        """Accept a local event, including a wake in mid-utterance."""
        self.deadline = now + self.idle_seconds

    def speech_started(self, now: float) -> bool:
        """Remember access at onset even if a long turn crosses the timeout."""
        self.started_while_open = self.is_open(now)
        return self.started_while_open

    def accept_completed(self, now: float) -> bool:
        """Let the detected wake word authorize its current utterance."""
        allowed = self.started_while_open or self.is_open(now)
        self.started_while_open = False
        if allowed:
            self.wake(now)
        return allowed

    def reply_finished(self, now: float) -> None:
        """Start the follow-up window after the assistant responds."""
        self.wake(now)

    def reset_utterance(self) -> None:
        self.started_while_open = False
