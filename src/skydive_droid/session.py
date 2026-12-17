"""Full-duplex Android agent session state machine with goal fencing & confirmation gates."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from skydive_droid.model_client import ModelClientProtocol
from skydive_droid.safety import evaluate_action_safety
from skydive_droid.sico_prompt import SicoAction


@dataclass
class PendingConfirmation:
    confirm_id: str
    goal_version: int
    action: SicoAction
    category: str
    target_label: str


@dataclass
class AgentSession:
    """Per-connection SkydiveDroid session managing goal versions, history, and safety gates."""

    model_client: ModelClientProtocol
    max_steps: int = 25
    safety_enabled: bool = True
    goal: str = ""
    goal_version: int = 0
    paused: bool = False
    stopped: bool = False
    step_count: int = 0
    step_history: list[str] = field(default_factory=list)
    pending_confirm: PendingConfirmation | None = None
    _confirm_seq: int = 0
    _step_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def set_goal(self, goal: str) -> dict[str, Any]:
        clean = " ".join(goal.strip().split())
        if not clean:
            return {"type": "status", "state": "idle", "message": "Empty goal ignored"}
        self.goal = clean
        self.goal_version += 1
        self.paused = False
        self.stopped = False
        self.step_count = 0
        self.step_history.clear()
        self.pending_confirm = None
        return {
            "type": "status",
            "state": "running",
            "goal": self.goal,
            "goal_version": self.goal_version,
            "message": f"Starting: {self.goal}",
        }

    def steer(self, correction: str) -> dict[str, Any]:
        clean = " ".join(correction.strip().split())
        if not clean:
            return {"type": "status", "state": "running", "goal_version": self.goal_version}
        self.goal = f"{self.goal} (User correction: {clean})" if self.goal else clean
        self.goal_version += 1
        self.paused = False
        self.stopped = False
        self.pending_confirm = None
        return {
            "type": "status",
            "state": "running",
            "goal": self.goal,
            "goal_version": self.goal_version,
            "message": f"Steering: {clean}",
        }

    def pause(self) -> dict[str, Any]:
        self.paused = True
        self.goal_version += 1
        self.pending_confirm = None
        return {"type": "status", "state": "paused", "goal_version": self.goal_version, "message": "Paused"}

    def resume(self) -> dict[str, Any]:
        self.paused = False
        self.stopped = False
        return {
            "type": "status",
            "state": "running" if self.goal else "idle",
            "goal_version": self.goal_version,
            "message": "Resumed",
        }

    def stop(self) -> dict[str, Any]:
        self.stopped = True
        self.paused = True
        self.goal = ""
        self.goal_version += 1
        self.pending_confirm = None
        return {"type": "status", "state": "stopped", "goal_version": self.goal_version, "message": "Stopped"}

    def resolve_confirmation(self, confirm_id: str, approved: bool) -> list[dict[str, Any]]:
        pending = self.pending_confirm
        if pending is None or pending.confirm_id != confirm_id:
            return [{"type": "status", "state": "idle", "message": "No matching pending confirmation"}]
        self.pending_confirm = None
        if pending.goal_version != self.goal_version or self.paused or self.stopped:
            return [{"type": "status", "state": "fenced", "message": "Confirmation superseded by newer command"}]
        if not approved:
            self.step_history.append(
                f"User rejected sensitive action ({pending.action.action_type}: {pending.target_label})"
            )
            self.paused = True
            return [
                {
                    "type": "status",
                    "state": "paused",
                    "goal_version": self.goal_version,
                    "message": "Action cancelled by user.",
                }
            ]
        self.step_history.append(
            pending.action.summary or f"Approved {pending.action.action_type} on {pending.target_label}"
        )
        return [
            {
                "type": "action",
                "goal_version": self.goal_version,
                "step": self.step_count,
                "action": pending.action.to_wire_dict(),
            }
        ]

    @staticmethod
    def _format_ax_summary(ui_nodes: list[dict[str, Any]]) -> str:
        lines: list[str] = []
        for n in ui_nodes[:35]:
            txt = str(n.get("text") or n.get("desc") or "").strip()
            if not txt:
                continue
            cx = (int(n.get("left", 0)) + int(n.get("right", 0))) // 2
            cy = (int(n.get("top", 0)) + int(n.get("bottom", 0))) // 2
            clickable = "clickable" if n.get("clickable") else "text"
            lines.append(f"- [{clickable}] {txt[:60]} @({cx},{cy})")
        return "\n".join(lines)

    async def process_frame(
        self,
        *,
        screenshot_b64: str,
        screen_width: int,
        screen_height: int,
        ui_nodes: list[dict[str, Any]] | None = None,
        image_format: str = "jpeg",
    ) -> list[dict[str, Any]]:
        """Run one Sico-GUI inference step on the latest phone frame."""
        if self.stopped or self.paused or not self.goal:
            return [{"type": "status", "state": "idle", "goal_version": self.goal_version}]
        if self.pending_confirm is not None:
            return [
                {
                    "type": "status",
                    "state": "waiting_confirm",
                    "confirm_id": self.pending_confirm.confirm_id,
                    "goal_version": self.goal_version,
                }
            ]
        if self.step_count >= self.max_steps:
            self.paused = True
            return [
                {
                    "type": "status",
                    "state": "done",
                    "goal_version": self.goal_version,
                    "message": f"Reached max steps ({self.max_steps}).",
                }
            ]

        async with self._step_lock:
            ver = self.goal_version
            active_goal = self.goal
            if self.stopped or self.paused or not active_goal:
                return [{"type": "status", "state": "idle", "goal_version": self.goal_version}]

            ax_summary = self._format_ax_summary(ui_nodes or [])
            out = await self.model_client.predict(
                goal=active_goal,
                screenshot_b64=screenshot_b64,
                screen_width=screen_width,
                screen_height=screen_height,
                step_history=self.step_history,
                ax_summary=ax_summary,
                image_format=image_format,
            )

            # Goal-generation fence: drop stale action if user spoke/stopped mid-inference
            if self.stopped or self.paused or self.goal_version != ver:
                return [
                    {
                        "type": "status",
                        "state": "fenced",
                        "goal_version": self.goal_version,
                        "message": f"Discarded stale action ({out.action.action_type}) from goal v{ver}",
                    }
                ]

            self.step_count += 1
            act = out.action
            telemetry = {
                "type": "telemetry",
                "step": self.step_count,
                "goal_version": ver,
                "latency_ms": round(out.latency_ms, 1),
                "backend": out.backend,
                "prompt_tokens": out.prompt_tokens,
                "completion_tokens": out.completion_tokens,
                "action_type": act.action_type,
                "summary": act.summary,
            }

            # Terminal actions
            if act.action_type == "answer":
                self.step_history.append(f"Answered: {act.text}")
                self.paused = True
                return [
                    telemetry,
                    {
                        "type": "answer",
                        "goal_version": ver,
                        "text": act.text,
                        "summary": act.summary,
                    },
                    {"type": "status", "state": "done", "goal_version": ver, "message": act.text},
                ]

            if act.action_type == "status":
                self.step_history.append(f"Status: {act.goal_status}")
                self.paused = True
                msg = (
                    act.summary or "Task completed."
                    if act.goal_status == "complete"
                    else act.summary or "Task infeasible."
                )
                return [
                    telemetry,
                    {
                        "type": "status",
                        "state": "done" if act.goal_status == "complete" else "infeasible",
                        "goal_version": ver,
                        "message": msg,
                    },
                ]

            # Safety Guardian check before executing taps/typing
            verdict = evaluate_action_safety(act, ui_nodes, enabled=self.safety_enabled)
            if verdict.needs_confirm:
                self._confirm_seq += 1
                cid = f"confirm-{ver}-{self._confirm_seq}"
                self.pending_confirm = PendingConfirmation(
                    confirm_id=cid,
                    goal_version=ver,
                    action=act,
                    category=verdict.category,
                    target_label=verdict.target_label,
                )
                return [
                    telemetry,
                    {
                        "type": "confirm_required",
                        "confirm_id": cid,
                        "goal_version": ver,
                        "category": verdict.category,
                        "matched_text": verdict.matched_text,
                        "target_label": verdict.target_label,
                        "action": act.to_wire_dict(),
                    },
                ]

            self.step_history.append(act.summary or f"{act.action_type} ({act.pixel_x},{act.pixel_y})")
            return [
                telemetry,
                {
                    "type": "action",
                    "goal_version": ver,
                    "step": self.step_count,
                    "action": act.to_wire_dict(),
                },
            ]
