"""Tests for official Sico-GUI prompt building and XML/JSON action parsing."""

from __future__ import annotations

from skydive_droid.sico_prompt import (
    SICO_SYSTEM_PROMPT,
    build_sico_messages,
    parse_sico_response,
    scale_coord,
)


def test_scale_coord_clamping() -> None:
    assert scale_coord(0, 1080) == 0
    assert scale_coord(500, 1080) == 540
    assert scale_coord(1000, 2340) == 2340
    assert scale_coord(-50, 1080) == 0
    assert scale_coord(1200, 1080) == 1080


def test_parse_all_official_sico_actions() -> None:
    w, h = 1080, 2340

    a_click = parse_sico_response(
        '<think>Tap search</think><summary>Open search bar</summary>'
        '<tool_call>{"action_type":"click","coordinate":[500,100]}</tool_call>',
        screen_width=w,
        screen_height=h,
    )
    assert a_click.action_type == "click"
    assert a_click.pixel_x == 540
    assert a_click.pixel_y == 234
    assert a_click.think == "Tap search"
    assert a_click.summary == "Open search bar"

    a_drag = parse_sico_response(
        '<think></think><summary>Drag slider</summary>'
        '<tool_call>{"action_type":"drag","start_coordinate":[200,500],"end_coordinate":[800,500]}</tool_call>',
        screen_width=w,
        screen_height=h,
    )
    assert a_drag.action_type == "drag"
    assert (a_drag.pixel_x, a_drag.pixel_y) == (216, 1170)
    assert (a_drag.pixel_end_x, a_drag.pixel_end_y) == (864, 1170)

    a_type = parse_sico_response(
        '<tool_call>{"action_type":"input_text","text":"reinforcement learning"}</tool_call>',
        screen_width=w,
        screen_height=h,
    )
    assert a_type.action_type == "input_text"
    assert a_type.text == "reinforcement learning"

    a_scroll = parse_sico_response(
        '<tool_call>{"action_type":"scroll","direction":"down"}</tool_call>',
        screen_width=w,
        screen_height=h,
    )
    assert a_scroll.action_type == "scroll"
    assert a_scroll.direction == "down"

    a_ans = parse_sico_response(
        '<tool_call>{"action_type":"answer","text":"Meeting at 3pm"}</tool_call>',
        screen_width=w,
        screen_height=h,
    )
    assert a_ans.action_type == "answer"
    assert a_ans.text == "Meeting at 3pm"

    a_stat = parse_sico_response(
        '<tool_call>{"action_type":"status","goal_status":"complete"}</tool_call>',
        screen_width=w,
        screen_height=h,
    )
    assert a_stat.action_type == "status"
    assert a_stat.goal_status == "complete"

    # Malformed output safely falls back to wait
    a_bad = parse_sico_response("garbage output with no tags", screen_width=w, screen_height=h)
    assert a_bad.action_type == "wait"


def test_build_sico_messages_structure() -> None:
    msgs = build_sico_messages(
        goal="Open YouTube",
        screenshot_b64="AAAA",
        step_history=["Opened home screen"],
        ax_summary="- [clickable] YouTube @(500,800)",
    )
    assert len(msgs) == 2
    assert msgs[0]["role"] == "system"
    assert msgs[0]["content"] == SICO_SYSTEM_PROMPT
    user_parts = msgs[1]["content"]
    assert user_parts[0]["type"] == "text"
    assert "Open YouTube" in user_parts[0]["text"]
    assert "Opened home screen" in user_parts[0]["text"]
    assert user_parts[1]["type"] == "image_url"
    assert user_parts[1]["image_url"]["url"] == "data:image/jpeg;base64,AAAA"
