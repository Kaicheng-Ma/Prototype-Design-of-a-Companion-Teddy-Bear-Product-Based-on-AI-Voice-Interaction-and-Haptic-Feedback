"""Check the ASR gate around actual board wake events and natural follow-ups."""

import unittest

from wake_session import WakeSession


class WakeSessionTests(unittest.TestCase):
    def test_background_speech_is_not_accepted(self) -> None:
        session = WakeSession(required=True)
        self.assertFalse(session.speech_started(100))
        self.assertFalse(session.accept_completed(102))

    def test_wake_during_phrase_and_follow_up(self) -> None:
        session = WakeSession(required=True)
        self.assertFalse(session.speech_started(100))
        session.wake(101)
        self.assertTrue(session.accept_completed(102))
        self.assertTrue(session.speech_started(120))
        self.assertTrue(session.accept_completed(122))
        self.assertFalse(session.speech_started(148))
        self.assertFalse(session.accept_completed(149))

    def test_turn_started_before_timeout_can_finish(self) -> None:
        session = WakeSession(required=True, idle_seconds=5)
        session.wake(10)
        self.assertTrue(session.speech_started(14))
        self.assertTrue(session.accept_completed(18))
        session.reply_finished(20)
        self.assertTrue(session.is_open(24))


if __name__ == "__main__":
    unittest.main()
