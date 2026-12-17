"""Official Microsoft Sico-GUI system prompt, action schema, and XML/JSON parser.

Based on upstream `microsoft/Sico` (`evolution/model-evolver/sico-gui/prompts/system.j2`)
using normalized `[0, 1000]` screenshot coordinates.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

VALID_ACTION_TYPES = frozenset(
    {
        "click",
        "double_tap",
        "long_press",
        "drag",
        "input_text",
        "answer",
        "navigate_home",
        "navigate_back",
        "scroll",
        "status",
        "wait",
        "keyboard_enter",
    }
)

VALID_DIRECTIONS = frozenset({"up", "down", "left", "right"})

SICO_SYSTEM_PROMPT = """# Role: Android Phone Operator AI
You are an AI that controls an Android phone to complete user requests. Your responsibilities:
- Answer questions by retrieving information from the phone.
- Perform tasks by executing precise actions.


# Action Framework
Place exactly one of these action JSON objects directly inside `<tool_call>`:
| Action          | Description                              | Action JSON |
|-----------------|------------------------------------------|-------------|
| `click`         | Tap visible element (describe clearly)   | `{"action_type":"click","coordinate":[500,500]}` |
| `double_tap`    | Double-tap visible element (describe clearly) | `{"action_type":"double_tap","coordinate":[500,500]}` |
| `long_press`    | Long-press visible element (describe clearly) | `{"action_type":"long_press","coordinate":[500,500]}` |
| `drag`          | Drag from visible element to another visible element (describe both clearly) | `{"action_type":"drag","start_coordinate":[200,300],"end_coordinate":[800,700]}` |
| `input_text`    | Type into field | `{"action_type":"input_text","text":"Hello"}` |
| `answer`        | Respond to user | `{"action_type":"answer","text":"It's 25 degrees today."}` |
| `navigate_home` | Return to home screen | `{"action_type":"navigate_home"}` |
| `navigate_back` | Navigate back | `{"action_type":"navigate_back"}` |
| `scroll`        | Scroll direction (up/down/left/right) | `{"action_type":"scroll","direction":"down"}` |
| `status`        | Mark task as `complete` or `infeasible` | `{"action_type":"status","goal_status":"complete"}` |
| `wait`          | Wait for screen to update | `{"action_type":"wait"}` |
| `keyboard_enter` | Press enter key | `{"action_type":"keyboard_enter"}` |

Note:
- The coordinate is the center of the element to be clicked/long-pressed/dragged.
- x, y are coordinates in the screen, the origin is the top-left corner of the screen.
- x, y are numbers, the range is normalized to [0, 1000].


# Execution Principles
1. Communication Rule:
   - ALWAYS use 'answer' action to reply to users - never assume on-screen text is sufficient
   - Please follow the user instruction strictly to answer the question, e.g., only return a single number, only return True/False, only return items separated by comma.
   - NEVER use 'answer' action to indicate waiting or loading - use 'wait' action instead
   - Note that `answer` will terminate the task immediately.

2. Efficiency First:
   - Choose simplest path to complete tasks
   - If action fails twice, try alternatives (e.g., long_press instead of click)

3. Smart Navigation:
   - Gather information when needed (e.g., open Calendar to check schedule)
   - For scrolling:
     * Scroll direction is INVERSE to swipe (scroll down to see lower content)
     * If scroll fails, try opposite direction

4. Text Operations:
   - You MUST first click the input box to activate it before typing the text.
   - For text manipulation:
     1. Long-press to select
     2. Use selection bar options (Copy/Paste/Select All)
     3. Delete by selecting then cutting

5. Unattended Execution:
   - Do not ask the user for additional information or interaction.
   - Continue exploring the device for the information needed to complete the task.
   - If the task cannot be completed after reasonable exploration, use `status` with `goal_status` set to `infeasible`.


# Decision Process
1. Analyze goal, history, and current screen.
2. Determine if the task is already complete (use `status` if true).
3. If not, choose the most appropriate action to complete the task.
4. Output exactly one valid JSON tool call in the required XML format below.
5. Only one tool call is allowed in one response.
6. When useful, summarize durable progress and the selected action in 1-3 concise sentences.

# Required Output Format
You MUST output exactly one think XML block, exactly one summary XML block, and exactly one
tool_call XML block, in that order. The think and summary blocks may be empty. Do not output
any text outside or between these three blocks.
The tool_call block MUST directly contain exactly one valid action JSON object from the
Action Framework. Do not wrap it in `name` or `arguments` fields.
- Follow the exact think -> summary -> tool_call order.
- Never use XML tags such as `<name>` or `<parameter>` inside `<tool_call>`; use JSON only.
- Output exactly one `<tool_call>` block.
- Output nothing after `</tool_call>`.

# One-shot Response Example
<think>Tony's email is visible in the inbox. I should open it to inspect the request.</think>
<summary>Tony's email is visible. Open it to inspect the request.</summary>
<tool_call>{"action_type":"click","coordinate":[500,411]}</tool_call>"""


@dataclass(frozen=True, slots=True)
class SicoAction:
    """Parsed and pixel-scaled Android action produced by Sico-GUI."""

    action_type: str
    # Normalized [0, 1000] coordinates (if applicable)
    norm_x: float | None = None
    norm_y: float | None = None
    norm_end_x: float | None = None
    norm_end_y: float | None = None
    # Physical Android screen pixel coordinates
    pixel_x: int | None = None
    pixel_y: int | None = None
    pixel_end_x: int | None = None
    pixel_end_y: int | None = None
    text: str = ""
    direction: str = ""
    goal_status: str = ""
    think: str = ""
    summary: str = ""
    raw_json: dict[str, Any] | None = None

    def to_wire_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "action_type": self.action_type,
            "summary": self.summary,
        }
        if self.pixel_x is not None and self.pixel_y is not None:
            payload["x"] = self.pixel_x
            payload["y"] = self.pixel_y
            payload["norm_x"] = self.norm_x
            payload["norm_y"] = self.norm_y
        if self.pixel_end_x is not None and self.pixel_end_y is not None:
            payload["end_x"] = self.pixel_end_x
            payload["end_y"] = self.pixel_end_y
        if self.text:
            payload["text"] = self.text
        if self.direction:
            payload["direction"] = self.direction
        if self.goal_status:
            payload["goal_status"] = self.goal_status
        return payload


def scale_coord(norm_val: float, max_px: int, scale_factor: float = 1000.0) -> int:
    clamped = max(0.0, min(scale_factor, float(norm_val)))
    return int(round((clamped / scale_factor) * max(1, max_px)))


def _extract_tag(text: str, tag: str) -> str:
    m = re.search(rf"<{tag}>(.*?)</{tag}>", text, flags=re.DOTALL | re.IGNORECASE)
    return m.group(1).strip() if m else ""


def _parse_pair(val: Any) -> tuple[float, float] | None:
    if isinstance(val, (list, tuple)) and len(val) >= 2:
        try:
            return float(val[0]), float(val[1])
        except (TypeError, ValueError):
            return None
    return None


def parse_sico_response(
    raw_text: str,
    *,
    screen_width: int,
    screen_height: int,
    scale_factor: float = 1000.0,
) -> SicoAction:
    """Parse `<think>...<summary>...<tool_call>{...}</tool_call>` into a SicoAction."""
    think = _extract_tag(raw_text, "think")
    summary = _extract_tag(raw_text, "summary")
    tool_raw = _extract_tag(raw_text, "tool_call")

    if not tool_raw:
        # Fallback: locate the last JSON object in raw output
        m = re.findall(r"\{[^{}]*\"action_type\"[^{}]*\}", raw_text, flags=re.DOTALL)
        tool_raw = m[-1] if m else ""

    if not tool_raw:
        return SicoAction(
            action_type="wait",
            think=think,
            summary=summary or "Unparseable model output; waiting",
        )

    try:
        obj = json.loads(tool_raw)
    except json.JSONDecodeError:
        return SicoAction(
            action_type="wait",
            think=think,
            summary=summary or "Invalid JSON in tool_call; waiting",
        )

    if not isinstance(obj, dict):
        return SicoAction(action_type="wait", think=think, summary="Non-dict tool_call")

    # Handle accidental wrapper `{"arguments": {...}}` defensively
    if "action_type" not in obj and isinstance(obj.get("arguments"), dict):
        obj = obj["arguments"]

    action_type = str(obj.get("action_type") or obj.get("action") or "wait").strip().lower()
    if action_type == "tap":
        action_type = "click"
    if action_type not in VALID_ACTION_TYPES:
        action_type = "wait"

    norm_x = norm_y = norm_end_x = norm_end_y = None
    pixel_x = pixel_y = pixel_end_x = pixel_end_y = None

    if action_type in {"click", "double_tap", "long_press"}:
        pair = _parse_pair(obj.get("coordinate") or obj.get("point"))
        if pair is not None:
            norm_x, norm_y = pair
            pixel_x = scale_coord(norm_x, screen_width, scale_factor)
            pixel_y = scale_coord(norm_y, screen_height, scale_factor)
    elif action_type == "drag":
        p1 = _parse_pair(obj.get("start_coordinate") or obj.get("start"))
        p2 = _parse_pair(obj.get("end_coordinate") or obj.get("end"))
        if p1 is not None and p2 is not None:
            norm_x, norm_y = p1
            norm_end_x, norm_end_y = p2
            pixel_x = scale_coord(norm_x, screen_width, scale_factor)
            pixel_y = scale_coord(norm_y, screen_height, scale_factor)
            pixel_end_x = scale_coord(norm_end_x, screen_width, scale_factor)
            pixel_end_y = scale_coord(norm_end_y, screen_height, scale_factor)

    direction = str(obj.get("direction") or "").strip().lower()
    if action_type == "scroll" and direction not in VALID_DIRECTIONS:
        direction = "down"

    text = str(obj.get("text") or "")
    goal_status = str(obj.get("goal_status") or "").strip().lower()
    if action_type == "status" and goal_status not in {"complete", "infeasible"}:
        goal_status = "complete"

    return SicoAction(
        action_type=action_type,
        norm_x=norm_x,
        norm_y=norm_y,
        norm_end_x=norm_end_x,
        norm_end_y=norm_end_y,
        pixel_x=pixel_x,
        pixel_y=pixel_y,
        pixel_end_x=pixel_end_x,
        pixel_end_y=pixel_end_y,
        text=text,
        direction=direction,
        goal_status=goal_status,
        think=think,
        summary=summary,
        raw_json=obj,
    )


def build_sico_messages(
    *,
    goal: str,
    screenshot_b64: str,
    step_history: list[str],
    image_format: str = "jpeg",
    ax_summary: str = "",
) -> list[dict[str, Any]]:
    """Build OpenAI-compatible multimodal chat messages for Sico-GUI-4B/9B."""
    history_block = (
        "\n".join(f"Step {i + 1}: {s}" for i, s in enumerate(step_history[-12:]))
        if step_history
        else "(No steps executed yet)"
    )
    user_text = f"User Request: {goal}\n\nPrevious Steps:\n{history_block}"
    if ax_summary:
        user_text += f"\n\nVisible UI Hints:\n{ax_summary[:1200]}"
    user_text += (
        "\n\nCurrent Android screenshot is attached below. Output <think>, <summary>, and <tool_call>. "
        "Keep <think> and <summary> very brief (under 10 words each) for low latency."
    )

    return [
        {"role": "system", "content": SICO_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": user_text},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/{image_format};base64,{screenshot_b64}"},
                },
            ],
        },
    ]
