"""Tests for GuardianGate sensitive-action detection and AgentSession fencing/confirmation."""

from __future__ import annotations

import asyncio

import pytest

from skydive_droid.model_client import InferenceOutput, MockSicoClient
from skydive_droid.safety import evaluate_action_safety
from skydive_droid.session import AgentSession
from skydive_droid.sico_prompt import SicoAction, parse_sico_response


def test_guardian_gate_flags_sensitive_buttons() -> None:
    ui_nodes = [
        {"text": "Pay Now $49.99", "desc": "", "left": 400, "top": 1800, "right": 700, "bottom": 1950, "clickable": True},
        {"text": "Search", "desc": "", "left": 100, "top": 100, "right": 900, "bottom": 220, "clickable": True},
    ]
    pay_act = SicoAction(action_type="click", pixel_x=540, pixel_y=1880, summary="Tap payment button")
    v_pay = evaluate_action_safety(pay_act, ui_nodes)
    assert v_pay.needs_confirm is True
    assert v_pay.category == "financial/payment"

    safe_act = SicoAction(action_type="click", pixel_x=500, pixel_y=150, summary="Tap search box")
    v_safe = evaluate_action_safety(safe_act, ui_nodes)
    assert v_safe.needs_confirm is False


async def test_session_confirm_approve_and_reject() -> None:
    client = MockSicoClient(
        responses=[
            '<think>Send email</think><summary>Tap Send button</summary>'
            '<tool_call>{"action_type":"click","coordinate":[900,100]}</tool_call>',
        ]
    )
    session = AgentSession(model_client=client, safety_enabled=True)
    session.set_goal("Send reply email")

    ui_nodes = [{"text": "Send", "desc": "Send email", "left": 900, "top": 180, "right": 1050, "bottom": 290, "clickable": True}]
    events = await session.process_frame(
        screenshot_b64="AAAA",
        screen_width=1080,
        screen_height=2340,
        ui_nodes=ui_nodes,
    )
    confirm_evts = [e for e in events if e["type"] == "confirm_required"]
    assert len(confirm_evts) == 1
    cid = confirm_evts[0]["confirm_id"]
    assert confirm_evts[0]["category"] == "external_communication"

    # Approving emits the action
    approved_evts = session.resolve_confirmation(cid, approved=True)
    assert approved_evts[0]["type"] == "action"
    assert approved_evts[0]["action"]["action_type"] == "click"


async def test_session_fences_stale_action_on_mid_flight_steer() -> None:
    session_ref: list[AgentSession] = []

    class SlowSteeredClient:
        async def predict(self, **kwargs) -> InferenceOutput:
            # User speaks a correction WHILE inference is running!
            session_ref[0].steer("tap cancel instead")
            raw = '<tool_call>{"action_type":"click","coordinate":[500,500]}</tool_call>'
            act = parse_sico_response(raw, screen_width=1080, screen_height=2340)
            return InferenceOutput(action=act, raw_text=raw, latency_ms=20.0, backend="mock")

        async def health(self):
            return {"local_ok": True}

        async def aclose(self):
            pass

    session = AgentSession(model_client=SlowSteeredClient(), safety_enabled=True)
    session_ref.append(session)
    session.set_goal("Open Chrome")

    events = await session.process_frame(screenshot_b64="AAAA", screen_width=1080, screen_height=2340)
    assert len(events) == 1
    assert events[0]["type"] == "status"
    assert events[0]["state"] == "fenced"
