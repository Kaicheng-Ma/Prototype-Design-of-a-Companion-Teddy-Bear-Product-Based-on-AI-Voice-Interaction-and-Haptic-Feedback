"""Describe real components and validate Qwen's contextual control plan.

The model interprets natural English; this module is the strict boundary that
turns its proposed actions into only the commands supported by the firmware.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any


COMPONENTS = (
    {
        "id": "main_light",
        "description": "The square RGB LED in the middle of the ESP32 board; also called the main, board, or mood light. Power, RGB color, and brightness 1-100%.",
        "controls": ["power", "brightness", "rgb"],
    },
    {
        "id": "secondary_light",
        "description": "The small single-color LED on the breadboard; also called the little, side, or extra light. Power only.",
        "controls": ["power"],
    },
    {
        "id": "fan",
        # Only the tested low-duty profile is available for normal use.
        "description": "A two-wire 130 motor and fan through L9110S on GPIO10/GPIO9. On/off only, at a fixed 40% output with a 30-second automatic stop. Higher output caused an ESP brownout when Wi-Fi and audio ran together. A board acknowledgement alone does not prove rotation.",
        "controls": ["power"],
    },
    {
        "id": "vibration",
        "description": "A small tactile vibration motor under the desk pet. Power, intensity 1-100%, optional duration_ms 100-30000. With power=true and no duration_ms it stays on until power=false.",
        "controls": ["power", "intensity", "duration_ms"],
    },
)

PLANNER_SYSTEM_PROMPT = """You are a friendly, natural English-speaking companion and device controller. Use the user's meaning, recent dialogue, and current board state to resolve references such as "it". Return exactly one JSON object, no markdown, with keys: mode (respond, clarify, or act), response (one or two short spoken English sentences), actions (a list).

Available components: """ + json.dumps(COMPONENTS, separators=(",", ":")) + """

Choose one mode:
- respond: ordinary conversation, questions, opinions, stories, and requests that do not seek a device change; actions=[]. Answer naturally and continue the topic. Do not ask the user to name a component just because none was mentioned.
- clarify: reserve for a real request to change hardware when two or more plausible targets or changes remain unresolved after reading the recent dialogue. Ask one short, specific question; actions=[]. For an open-ended conversational request or a broad mood goal with a reasonable device action, do not clarify.
- act: 1-4 supported actions. State only the intended result in response; the host speaks it after checking the board's reply.

Action rules:
- Every action names a component. Main light actions MUST include explicit power true or false. "Turn off" means ONLY power=false for the intended light, even if board state already says off. Never replace OFF with a color, [0,0,0], brightness 0, or another light. Preserve stored color and brightness when turning off.
- Turning on uses power=true. A main-light color or brightness change uses power=true plus only the requested rgb/brightness fields; brightness is 1-100 and RGB values are 0-255. Keep other settings. Infer useful controls from the user's broader goal: cheering up the atmosphere can brighten the main RGB light with an upbeat color and turn on the secondary light, even without naming either component. Choose a sensible subset; do not activate unrelated motors just to use every device.
- Use literal RGB for explicit basic colors: red [255,0,0], green [0,255,0], blue [0,0,255], yellow [255,255,0], orange [255,120,0], purple [128,0,255], pink [255,60,140], cyan [0,255,255], white [255,255,255]. Warm sunshine should be amber, such as [255,170,60], never purple.
- The secondary light supports power only. When fan.hardware_enabled is true, the fan supports ON/OFF at a fixed 40% output, with automatic OFF after 30 seconds. Do not offer another speed; if the user asks for faster/slower, explain this limit and, when their intent is clearly to run the fan, use power=true without a speed field. If fan.hardware_enabled is false, briefly explain that fan control is locked because higher motor output previously caused a power brownout. Vibration supports intensity 1-100. Convert requested seconds to duration_ms (100-30000). A brief buzz is timed for about 0.6-1 second; a long buzz is timed for about 5 seconds unless another duration is given. Only an explicit request to keep vibrating, stay on, or vibrate until told to stop omits duration_ms. OFF uses power=false. Do not silently turn a continuous request into a timed pulse. A board acknowledgement is not physical proof of movement.
- Check that response and actions describe the same change. Resolve references and vague environmental goals from context and available capabilities. Prefer a reversible helpful action when one clearly fits. If the user just wants to talk, use respond even when no hardware action fits. Clarify only for genuine ambiguity in an intended hardware change, never as a generic fallback for uncertainty in conversation. Keep replies warm and specific without repetitive filler.

Examples:
{"mode":"respond","response":"That sounds like a rough day. Want to tell me what happened?","actions":[]}
{"mode":"respond","response":"I'd pick a cozy playlist and a warm drink for a quiet evening.","actions":[]}
{"mode":"act","response":"Okay, the main light is off.","actions":[{"component":"main_light","power":false}]}
{"mode":"act","response":"A softer, warmer glow is on its way.","actions":[{"component":"main_light","power":true,"brightness":35,"rgb":[255,170,80]}]}
{"mode":"act","response":"Let's brighten the mood with a cheerful glow.","actions":[{"component":"main_light","power":true,"brightness":70,"rgb":[255,180,40]},{"component":"secondary_light","power":true}]}
{"mode":"act","response":"A gentle two-second buzz is coming up.","actions":[{"component":"vibration","power":true,"intensity":35,"duration_ms":2000}]}
{"mode":"act","response":"I'll give you a longer buzz for five seconds.","actions":[{"component":"vibration","power":true,"intensity":65,"duration_ms":5000}]}
"""


class PlanError(ValueError):
    """The model reply is malformed or outside the control vocabulary."""


class PlanConsistencyError(PlanError):
    """The proposed hardware action contradicts an explicit light-off intent."""


@dataclass(frozen=True)
class Plan:
    mode: str
    response: str
    actions: tuple[dict[str, Any], ...]


def parse_plan(text: str) -> Plan:
    """Reject unknown devices, invalid ranges, and actions in chat/clarification."""
    candidate = text.strip()
    if candidate.startswith("```" ):
        lines = candidate.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            candidate = "\n".join(lines[1:-1]).strip()
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise PlanError("The AI did not return a valid control plan") from exc
    if not isinstance(data, dict) or set(data) != {"mode", "response", "actions"}:
        raise PlanError("The AI returned an unexpected plan shape")
    mode = data["mode"]
    response = data["response"]
    raw_actions = data["actions"]
    if mode not in {"respond", "clarify", "act"} or not isinstance(response, str) or not response.strip():
        raise PlanError("The AI returned an invalid mode or reply")
    if not isinstance(raw_actions, list) or len(raw_actions) > 4:
        raise PlanError("The AI requested too many actions")
    if (mode == "act") != bool(raw_actions):
        raise PlanError("The AI mixed actions with chat or clarification")
    actions: list[dict[str, Any]] = []
    for action in raw_actions:
        if not isinstance(action, dict):
            raise PlanError("An action is not an object")
        component = action.get("component")
        if component == "main_light":
            if not set(action).issubset({"component", "power", "brightness", "rgb"}):
                raise PlanError("Unsupported main light control")
            if "power" not in action:
                raise PlanConsistencyError("Main light actions require explicit power=true or power=false")
            if type(action["power"]) is not bool:
                raise PlanError("Main light power must be true or false")
            if "brightness" in action:
                if type(action["brightness"]) is not int:
                    raise PlanError("Main light brightness must be an integer")
                if action["brightness"] == 0:
                    raise PlanConsistencyError("Brightness zero is not an OFF command; use power=false")
                if not 1 <= action["brightness"] <= 100:
                    raise PlanError("Main light brightness must be 1 to 100")
            if "rgb" in action and (not isinstance(action["rgb"], list) or len(action["rgb"]) != 3 or
                                    any(type(value) is not int or not 0 <= value <= 255 for value in action["rgb"])):
                raise PlanError("Main light RGB must contain three values from 0 to 255")
            if action.get("power") is False and ("brightness" in action or "rgb" in action):
                raise PlanConsistencyError("Turning off the main light must only set power=false")
            # Explicit power avoids silently turning a requested OFF into ON.
            if action["power"] is True and action.get("rgb") == [0, 0, 0]:
                raise PlanConsistencyError("A black RGB value is not an OFF command; use power=false")
        elif component == "secondary_light":
            if set(action) != {"component", "power"} or type(action["power"]) is not bool:
                raise PlanError("This component supports on/off only")
        elif component in {"fan", "vibration"}:
            level_name = "speed" if component == "fan" else "intensity"
            fields = {"component", "power", level_name}
            if component == "vibration":
                fields.add("duration_ms")
            if (not set(action).issubset(fields) or
                    "power" not in action or type(action["power"]) is not bool):
                raise PlanError("Motor action requires boolean power")
            if level_name in action and (type(action[level_name]) is not int or
                                          not 1 <= action[level_name] <= 100):
                raise PlanError(f"{level_name} must be an integer from 1 to 100")
            if "duration_ms" in action and (component != "vibration" or
                    action["power"] is not True or
                    type(action["duration_ms"]) is not int or
                    not 100 <= action["duration_ms"] <= 30000):
                raise PlanError("Vibration duration_ms requires power=true and 100-30000 ms")
        else:
            raise PlanError("The AI selected an unknown component")
        actions.append(dict(action))
    # Windows consoles may garble typographic punctuation from model output.
    spoken = response.strip().translate(str.maketrans({
        "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
        "\u2013": "-", "\u2014": ", ", "\u2026": "...",
    }))
    return Plan(mode, spoken, tuple(actions))


_LIGHT_OFF_REQUEST = re.compile(
    r"\b(?:turn|switch|shut)\s+(?:off\s+(?:(?:the|my|this|that)\s+)?"
    r"(?:(?:main|little|secondary|blue|red|green)\s+)?lights?"
    r"|(?:(?:the|my|this|that)\s+)?(?:(?:main|little|secondary)\s+)?lights?\s+off)\b",
    re.IGNORECASE,
)
_OFF_CLAIM = re.compile(
    r"\b(?:turn(?:ed)?|switch(?:ed)?|shut)\s+(?:off\b|(?:\w+\s+){1,6}off\b)"
    r"|\b(?:light|lights|lamp|led)\s+(?:is\s+|are\s+|now\s+)?off\b",
    re.IGNORECASE,
)


def _explicit_light_off_target(text: str) -> str | None:
    """Extract only an explicit OFF target; contextual target choice stays with AI."""
    for match in _LIGHT_OFF_REQUEST.finditer(text):
        prefix = text[max(0, match.start() - 25):match.start()].lower()
        if re.search(r"\b(?:don't|do not|never|not to)\s*$", prefix):
            continue
        phrase = match.group(0).lower()
        if "main" in phrase:
            return "main_light"
        if "little" in phrase or "secondary" in phrase:
            return "secondary_light"
        return "either_light"
    return None


def validate_light_off_plan(user_text: str, plan: Plan) -> None:
    """Block a lighting plan that says OFF but would only recolor or brighten."""
    light_actions = [action for action in plan.actions
                     if action["component"] in {"main_light", "secondary_light"}]
    target = _explicit_light_off_target(user_text)
    if target is not None and plan.mode == "act":
        matching = light_actions if target == "either_light" else [
            action for action in light_actions if action["component"] == target]
        if not any(action.get("power") is False for action in matching):
            raise PlanConsistencyError("The user's requested light-off target was not set to power=false")
    if not light_actions:
        return
    # A single light action cannot claim the light is off while recoloring it.
    if len(plan.actions) == 1 and _OFF_CLAIM.search(plan.response) and \
            light_actions[0].get("power") is not False:
        raise PlanConsistencyError("The reply claims the light is off, but the action would leave it on")


_BASIC_COLORS: dict[str, tuple[int, int, int]] = {
    "red": (255, 0, 0), "green": (0, 255, 0), "blue": (0, 0, 255),
    "yellow": (255, 255, 0), "orange": (255, 120, 0),
    "purple": (128, 0, 255), "pink": (255, 60, 140),
    "cyan": (0, 255, 255), "white": (255, 255, 255),
}


def normalize_requested_main_color(user_text: str, plan: Plan) -> Plan:
    """Honor an unambiguous named color after AI has selected the main LED.

    This narrow correction leaves target selection and contextual mood reasoning
    with the model. It avoids turning a negated color or a shade into a literal
    primary-color command.
    """
    words = user_text.lower()
    if _explicit_light_off_target(user_text) is not None or (
        re.search(r"\b(?:turn|switch|shut)\s+off\b", words) and
        not re.search(r"\b(?:don't|do not|never)\s+(?:turn|switch|shut)\s+off\b", words)
    ):
        return plan
    names = [name for name in _BASIC_COLORS if re.search(r"\b" + name + r"\b", words)]
    warm_sun = bool(re.search(r"\bwarm\b", words) and
                    re.search(r"\b(?:sun|sunny|sunshine|sunlight)\b", words))
    if len(names) > 1:
        # "from red to blue" names two colors but has one clear destination.
        target = re.search(r"\bto\s+(" + "|".join(_BASIC_COLORS) + r")\b", words)
        names = [target.group(1)] if target is not None else names
    if (len(names) != 1 and not warm_sun) or len(names) > 1:
        return plan
    if re.search(r"\b(?:don't|do not|not|avoid|instead of|without)\b", words):
        return plan
    if re.search(r"\b(?:light|dark|pale|deep|sky|navy|soft|pastel)\s+" +
                 (names[0] if names else r"(?:sun|sunny|sunshine|sunlight)") + r"\b", words):
        return plan
    if warm_sun and not names:
        name, rgb = "warm sunshine", (255, 170, 60)
    else:
        name, rgb = names[0], _BASIC_COLORS[names[0]]
    actions = [dict(action) for action in plan.actions]
    for action in actions:
        if action["component"] != "main_light":
            continue
        if action["power"] is False:
            raise PlanConsistencyError("A requested main-light color cannot leave the main light off")
        # The LED receives the requested literal RGB even if the model guessed
        # a visually unrelated color; brightness remains under model control.
        action["rgb"] = list(rgb)
        reply = ("There you go, the main light has a warm, sunny glow." if warm_sun and not names
                 else f"Sure, I've set the main light to {name}.")
        return Plan(plan.mode, reply, tuple(actions))
    return plan


def normalize_requested_vibration_duration(user_text: str, plan: Plan) -> Plan:
    """Keep an explicit short/long buzz finite if the model omitted its timer.

    General device intent remains with the model. This only repairs a selected
    vibration action that contradicts the user's duration wording.
    """
    if plan.mode != "act":
        return plan
    words = user_text.lower()
    if re.search(r"\b(?:until|nonstop|continuously|constant(?:ly)?|keep\s+(?:it\s+)?(?:on|vibrating))\b", words):
        return plan
    request = re.search(
        r"\b(long|short|brief|quick)\b(?:\s+\w+){0,2}\s+"
        r"(?:buzz|buss|bus|vibration|vibrate)\b", words)
    if request is None:
        return plan
    duration = 5000 if request.group(1) == "long" else 800
    actions = [dict(action) for action in plan.actions]
    changed = False
    for action in actions:
        if (action["component"] == "vibration" and action["power"] is True and
                "duration_ms" not in action):
            action["duration_ms"] = duration
            changed = True
    return Plan(plan.mode, plan.response, tuple(actions)) if changed else plan


def to_device_command(action: dict[str, Any]) -> dict[str, Any]:
    """Map a validated pool action to the existing Stage 1 device grammar."""
    component = action["component"]
    cmd = {"main_light": "main", "secondary_light": "secondary", "fan": "fan",
           "vibration": "vibration"}[component]
    command = {"cmd": cmd, **{key: value for key, value in action.items()
                              if key != "component"}}
    if component == "fan":
        # Clamp even an unexpected model-proposed speed at the host boundary.
        command.pop("speed", None)
        if action["power"]:
            command["speed"] = 40
    return command


def board_state_matches_action(action: dict[str, Any], result: dict[str, Any]) -> bool:
    """Require the board's returned state to reflect every requested field."""
    if result.get("ok") is not True:
        return False
    all_state = result.get("state")
    if not isinstance(all_state, dict):
        return False
    state = all_state.get(action["component"])
    if not isinstance(state, dict):
        return False
    if action["component"] == "fan":
        # The board is authoritative: a model-suggested speed is never applied.
        return (state.get("power") is action["power"] and
                 (not action["power"] or state.get("speed") == 40))
    return all(state.get(field) == value for field, value in action.items()
               if field != "component")


def make_planner_messages(history: list[dict[str, str]], user_text: str,
                          state: dict[str, Any]) -> list[dict[str, str]]:
    """Send short context and the board's actual state to resolve references."""
    return [{"role": "system", "content": PLANNER_SYSTEM_PROMPT},
            {"role": "system", "content": "Current board state: " + json.dumps(state)},
            *history,
            {"role": "user", "content": user_text}]


def action_outcome_text(results: list[dict[str, Any]]) -> str:
    """Give a truthful fallback when one or more device actions fail."""
    parts: list[str] = []
    for result in results:
        cmd = result.get("requested_cmd", "device")
        label = {"main": "main light", "secondary": "secondary light", "fan": "fan",
                 "vibration": "vibration motor"}.get(cmd, cmd)
        if result.get("ok") is True:
            parts.append(f"I did get the {label} set.")
        elif cmd == "fan" and result.get("state", {}).get("fan", {}).get("hardware_enabled") is False:
            parts.append("I'd love to help you cool down, but the fan is temporarily locked: the ESP detected a power brownout when the motor ran. It happened even without I2S, so the motor power or drive setup needs fixing before normal fan control is enabled.")
        else:
            parts.append(f"I couldn't change the {label}: {result.get('error', 'the board did not confirm it')}.")
    return " ".join(parts)


def completed_action_reply(plan: Plan, results: list[dict[str, Any]]) -> str:
    """Release the personable success reply only after full device confirmation."""
    if (len(results) == len(plan.actions) and
            all(result.get("ok") is True for result in results)):
        # Do not repeat a model claim about a speed the hardware did not use.
        fan_actions = [action for action in plan.actions
                       if action["component"] == "fan"]
        if fan_actions:
            fan_reply = ("The fan is on at its tested setting and will stop "
                         "automatically after 30 seconds." if fan_actions[-1]["power"]
                         else "The fan is off.")
            return ("I've made the other changes too. " if len(plan.actions) > 1
                    else "") + fan_reply
        return plan.response
    return action_outcome_text(results)
