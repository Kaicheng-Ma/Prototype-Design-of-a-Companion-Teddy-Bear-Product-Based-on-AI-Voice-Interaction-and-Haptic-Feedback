"""Check the AI-to-hardware boundary before allowing physical side effects."""

import json
import unittest
from unittest.mock import Mock, patch

from component_pool import (Plan, PlanError, action_outcome_text,
                            board_state_matches_action, completed_action_reply,
                            make_planner_messages, normalize_requested_main_color,
                            parse_plan, to_device_command,
                            validate_light_off_plan)
import voice_hardware_assistant as assistant


class ComponentPoolTests(unittest.TestCase):
    def test_context_and_state_reach_planner(self) -> None:
        history = [{"role": "assistant", "content": "Which light do you mean?"}]
        messages = make_planner_messages(history, "the little one", {
            "fan": {"hardware_enabled": False}})
        self.assertIn("secondary_light", messages[0]["content"])
        self.assertIn('"hardware_enabled": false', messages[1]["content"])
        self.assertEqual(messages[-2:], history + [{"role": "user", "content": "the little one"}])

    def test_valid_main_light_action_maps_to_device(self) -> None:
        raw = json.dumps({"mode": "act", "response": "A softer glow sounds good.",
                          "actions": [{"component": "main_light", "power": True, "brightness": 25,
                                       "rgb": [255, 140, 60]}]})
        plan = parse_plan(raw)
        self.assertEqual(to_device_command(plan.actions[0]),
                         {"cmd": "main", "brightness": 25, "rgb": [255, 140, 60],
                          "power": True})

    def test_motor_actions_validate_levels_and_map_to_device(self) -> None:
        for action, command in (
            ({"component": "fan", "power": True, "speed": 60},
             {"cmd": "fan", "power": True, "speed": 40}),
            ({"component": "vibration", "power": True, "intensity": 45},
             {"cmd": "vibration", "power": True, "intensity": 45}),
            ({"component": "vibration", "power": True, "intensity": 70,
              "duration_ms": 1500},
             {"cmd": "vibration", "power": True, "intensity": 70,
              "duration_ms": 1500}),
        ):
            with self.subTest(action=action):
                plan = parse_plan(json.dumps({"mode": "act", "response": "Okay.",
                                              "actions": [action]}))
                self.assertEqual(to_device_command(plan.actions[0]), command)

    def test_typographic_punctuation_is_terminal_friendly(self) -> None:
        plan = parse_plan(json.dumps({"mode": "respond", "response": "That\u2019s lovely\u2014enjoy!",
                                      "actions": []}))
        self.assertEqual(plan.response, "That's lovely, enjoy!")

    def test_unknown_or_unsafe_controls_are_rejected(self) -> None:
        actions = [
            {"component": "heater", "power": True},
            {"component": "fan", "power": True, "speed": 101},
            {"component": "vibration", "power": True, "intensity": 0},
            {"component": "vibration", "power": True, "duration_ms": 31000},
            {"component": "vibration", "power": False, "duration_ms": 1000},
            {"component": "fan", "power": True, "duration_ms": 1000},
            {"component": "secondary_light", "brightness": 10},
            {"component": "main_light", "rgb": [256, 0, 0]},
        ]
        for action in actions:
            with self.subTest(action=action), self.assertRaises(PlanError):
                parse_plan(json.dumps({"mode": "act", "response": "Sure.",
                                       "actions": [action]}))

    def test_clarification_cannot_trigger_an_action(self) -> None:
        with self.assertRaises(PlanError):
            parse_plan(json.dumps({"mode": "clarify", "response": "Which light?",
                                   "actions": [{"component": "main_light", "power": True}]}))

    def test_light_off_cannot_recolor_or_leave_the_light_on(self) -> None:
        # Regression: the model spoke "turn off" but sent only an RGB change.
        recolor = parse_plan(json.dumps({"mode": "act", "response": "I turned off the light.",
                                         "actions": [{"component": "main_light", "power": True,
                                                      "rgb": [0, 0, 64]}]}))
        with self.assertRaises(PlanError):
            validate_light_off_plan("Turn off the main light", recolor)
        with self.assertRaises(PlanError):
            parse_plan(json.dumps({"mode": "act", "response": "The light is off.",
                                   "actions": [{"component": "main_light", "power": False,
                                                "rgb": [0, 0, 0]}]}))
        off = parse_plan(json.dumps({"mode": "act", "response": "I turned off the light.",
                                     "actions": [{"component": "main_light", "power": False}]}))
        validate_light_off_plan("Turn the main light off", off)
        validate_light_off_plan("Turn off main light", off)
        self.assertEqual(to_device_command(off.actions[0]), {"cmd": "main", "power": False})
        wrong_light = parse_plan(json.dumps({"mode": "act", "response": "Done.",
                                             "actions": [{"component": "secondary_light",
                                                          "power": False},
                                                         {"component": "main_light",
                                                          "power": True,
                                                          "rgb": [0, 0, 64]}]}))
        with self.assertRaises(PlanError):
            validate_light_off_plan("Turn off the main light", wrong_light)

    def test_light_off_mismatch_is_replanned_before_hardware(self) -> None:
        wrong = {"mode": "act", "response": "I turned off the light.",
                 "actions": [{"component": "main_light", "rgb": [0, 0, 64]}]}
        fixed = {"mode": "act", "response": "The main light is off now.",
                 "actions": [{"component": "main_light", "power": False}]}
        replies = [{"choices": [{"message": {"content": json.dumps(plan)}}]}
                   for plan in (wrong, fixed)]
        with patch.object(assistant, "post_chat", side_effect=replies) as api:
            plan = assistant.plan_turn("https://example", "key", "chat", [],
                                       "Please switch off the main light", {})
        self.assertEqual(api.call_count, 2)
        self.assertEqual(plan.actions, ({"component": "main_light", "power": False},))

    def test_malformed_chat_plan_retries_as_conversation(self) -> None:
        # A bad first JSON response need not become a needless device question.
        replies = [{"choices": [{"message": {"content": "not json"}}]},
                   {"choices": [{"message": {"content": json.dumps({
                       "mode": "respond", "response": "Tell me about your day.",
                       "actions": []})}}]}]
        with patch.object(assistant, "post_chat", side_effect=replies) as api:
            plan = assistant.plan_turn("https://example", "key", "chat", [],
                                       "I'd like to chat for a while", {})
        self.assertEqual(api.call_count, 2)
        self.assertEqual(plan.mode, "respond")
        self.assertEqual(plan.actions, ())

    def test_negated_off_phrase_does_not_block_a_color_change(self) -> None:
        recolor = parse_plan(json.dumps({"mode": "act", "response": "I changed it to blue.",
                                         "actions": [{"component": "main_light", "power": True,
                                                      "rgb": [0, 0, 255]}]}))
        validate_light_off_plan("Don't turn off the light; make it blue", recolor)

    def test_explicit_blue_and_warm_sunshine_use_expected_rgb(self) -> None:
        # A literal color stays literal even if Qwen invents a purple/green mix.
        wrong = Plan("act", "It's a lovely purple.",
                     ({"component": "main_light", "power": True,
                       "rgb": [130, 100, 170]},))
        blue = normalize_requested_main_color("Change the main light to blue", wrong)
        self.assertEqual(blue.actions[0]["rgb"], [0, 0, 255])
        self.assertIn("blue", blue.response)
        sun = normalize_requested_main_color("Give me warm sunshine", wrong)
        self.assertEqual(sun.actions[0]["rgb"], [255, 170, 60])
        self.assertNotIn("purple", sun.response)
        self.assertEqual(normalize_requested_main_color("Not blue, please", wrong), wrong)
        self.assertEqual(normalize_requested_main_color("Make it sky blue", wrong), wrong)
        self.assertEqual(normalize_requested_main_color(
            "Change the main light from red to blue", wrong).actions[0]["rgb"],
            [0, 0, 255])
        off = Plan("act", "The light is off.",
                   ({"component": "main_light", "power": False},))
        self.assertEqual(normalize_requested_main_color("Turn off the blue light", off), off)

    def test_startup_sends_off_to_real_outputs_even_if_state_claims_off(self) -> None:
        # Five ACKs verify every output reset, including two RGB zero frames.
        states = [
            {"main_light": {"power": False}},
            {"main_light": {"power": False}},
            {"main_light": {"power": False}, "secondary_light": {"power": False}},
            {"main_light": {"power": False}, "secondary_light": {"power": False},
             "fan": {"power": False}},
            {"main_light": {"power": False}, "secondary_light": {"power": False},
             "fan": {"power": False}, "vibration": {"power": False}},
        ]
        frames = [assistant.Frame(assistant.CONTROL_RESULT, 0,
                                  json.dumps({"id": i + 2, "ok": True,
                                              "state": state}).encode())
                  for i, state in enumerate(states)]
        reader = Mock()
        reader.next_frame.side_effect = frames
        port = Mock()
        state, last_id = assistant.reset_device_outputs(reader, port)
        self.assertEqual(last_id, 6)
        self.assertFalse(state["fan"]["power"])
        commands = [json.loads(call.args[0][1:-1]) for call in port.write.call_args_list]
        self.assertEqual([command["cmd"] for command in commands],
                         ["main", "main", "secondary", "fan", "vibration"])
        self.assertTrue(all(command["power"] is False for command in commands))

    def test_startup_reset_rejects_false_board_ack(self) -> None:
        reader = Mock()
        reader.next_frame.return_value = assistant.Frame(
            assistant.CONTROL_RESULT, 0,
            json.dumps({"id": 2, "ok": True,
                        "state": {"main_light": {"power": True}}}).encode())
        with self.assertRaises(assistant.ProtocolError):
            assistant.reset_device_outputs(reader, Mock())

    def test_board_ack_must_match_the_requested_state(self) -> None:
        action = {"component": "main_light", "power": False}
        self.assertFalse(board_state_matches_action(action, {"ok": True, "state": {
            "main_light": {"power": True}}}))
        self.assertTrue(board_state_matches_action(action, {"ok": True, "state": {
            "main_light": {"power": False}}}))

    def test_fan_refusal_is_reported_truthfully(self) -> None:
        message = action_outcome_text([{"requested_cmd": "fan", "ok": False,
                                        "state": {"fan": {"hardware_enabled": False}}}])
        self.assertIn("fan is temporarily locked", message)
        self.assertNotIn("was updated", message)

    def test_fan_state_checks_the_applied_fixed_speed(self) -> None:
        # An AI-requested 60% is clamped; acceptance checks the real 40%.
        action = {"component": "fan", "power": True, "speed": 60}
        self.assertTrue(board_state_matches_action(action, {"ok": True, "state": {
            "fan": {"power": True, "speed": 40}}}))
        self.assertFalse(board_state_matches_action(action, {"ok": True, "state": {
            "fan": {"power": True, "speed": 70}}}))

    def test_long_buzz_keeps_finite_duration_after_ai_omits_it(self) -> None:
        # Regression: ASR said "long bus" and the planner latched the motor ON.
        raw = {"choices": [{"message": {"content": json.dumps({
            "mode": "act", "response": "Starting a long buzz.",
            "actions": [{"component": "vibration", "power": True,
                         "intensity": 40}]
        })}}]}
        with patch.object(assistant, "post_chat", return_value=raw):
            timed = assistant.plan_turn("https://example", "key", "chat", [],
                                        "Give me a long bus", {})
            held = assistant.plan_turn("https://example", "key", "chat", [],
                                       "Keep vibrating until I say stop", {})
        self.assertEqual(timed.actions[0]["duration_ms"], 5000)
        self.assertNotIn("duration_ms", held.actions[0])

    def test_success_reply_requires_every_board_confirmation(self) -> None:
        plan = Plan("act", "There you go—I warmed up your main light.",
                    ({"component": "main_light", "power": True},
                     {"component": "secondary_light", "power": True}))
        self.assertEqual(completed_action_reply(plan, [{"ok": True}, {"ok": True}]),
                         plan.response)
        failed = completed_action_reply(plan, [
            {"ok": True, "requested_cmd": "main"},
            {"ok": False, "requested_cmd": "secondary", "error": "No response"},
        ])
        self.assertNotIn("There you go", failed)
        self.assertIn("couldn't change", failed)

    def test_fan_acknowledgement_reports_real_limit(self) -> None:
        plan = Plan("act", "Great, the fan is spinning!",
                    ({"component": "fan", "power": True},))
        reply = completed_action_reply(plan, [{"ok": True, "requested_cmd": "fan"}])
        self.assertIn("tested setting", reply)
        self.assertIn("30 seconds", reply)
        self.assertNotIn("spinning!", reply)

    def test_malformed_ai_reply_never_becomes_hardware_action(self) -> None:
        with patch.object(assistant, "transcribe", return_value="Turn on the light"), \
             patch.object(assistant, "plan_turn", side_effect=PlanError("bad JSON")):
            transcript, plan = assistant.cloud_turn(b"wav", "https://example", "key",
                                                    "asr", "chat", [], {})
        self.assertEqual(transcript, "Turn on the light")
        self.assertEqual(plan.mode, "respond")
        self.assertEqual(plan.actions, ())


if __name__ == "__main__":
    unittest.main()
