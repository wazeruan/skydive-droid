"""Guardian safety gate for sensitive Android actions (payments, messaging, deletion).

Inspects Android AccessibilityNodeInfo bounds/labels around the target tap point
and the model's summary/input text so high-risk actions pause for a 1-tap user
Approve/Cancel card on the phone overlay.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from skydive_droid.sico_prompt import SicoAction

SENSITIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "financial/payment",
        re.compile(
            r"\b(pay|pay now|purchase|buy now|checkout|place order|confirm order|"
            r"transfer|wire|send money|deposit|withdraw|subscribe|confirm payment)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "destructive/delete",
        re.compile(
            r"\b(delete|remove|uninstall|erase|factory reset|wipe|clear all|trash|permanently)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "external_communication",
        re.compile(
            r"\b(send|send message|send email|post|publish|reply all|call|dial|submit)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "security/auth",
        re.compile(
            r"\b(grant permission|allow all|disable security|sign out|log out|change password)\b",
            re.IGNORECASE,
        ),
    ),
)


@dataclass(frozen=True, slots=True)
class SafetyVerdict:
    needs_confirm: bool
    category: str = ""
    matched_text: str = ""
    target_label: str = ""


def find_node_at_point(
    ui_nodes: list[dict[str, Any]],
    x: int | None,
    y: int | None,
    *,
    pad: int = 24,
) -> dict[str, Any] | None:
    """Return the smallest UI node bounding box containing `(x, y)` (with padding)."""
    if x is None or y is None or not ui_nodes:
        return None
    best: dict[str, Any] | None = None
    best_area = float("inf")
    for node in ui_nodes:
        try:
            left = int(node.get("left", 0))
            top = int(node.get("top", 0))
            right = int(node.get("right", 0))
            bottom = int(node.get("bottom", 0))
        except (TypeError, ValueError):
            continue
        if right <= left or bottom <= top:
            continue
        if (left - pad) <= x <= (right + pad) and (top - pad) <= y <= (bottom + pad):
            area = (right - left) * (bottom - top)
            if area < best_area:
                best_area = area
                best = node
    return best


def evaluate_action_safety(
    action: SicoAction,
    ui_nodes: list[dict[str, Any]] | None = None,
    *,
    enabled: bool = True,
) -> SafetyVerdict:
    """Check whether `action` requires user confirmation before execution."""
    if not enabled:
        return SafetyVerdict(needs_confirm=False)

    if action.action_type in {"wait", "scroll", "navigate_back", "navigate_home", "answer", "status"}:
        return SafetyVerdict(needs_confirm=False)

    node = find_node_at_point(ui_nodes or [], action.pixel_x, action.pixel_y)
    target_label = ""
    if node is not None:
        parts = [str(node.get("text") or "").strip(), str(node.get("desc") or "").strip()]
        target_label = " / ".join(p for p in parts if p)

    # Check target UI node label first (strongest signal), then model summary
    candidates = [target_label, action.summary]
    for text in candidates:
        if not text:
            continue
        for category, pattern in SENSITIVE_PATTERNS:
            m = pattern.search(text)
            if m:
                return SafetyVerdict(
                    needs_confirm=True,
                    category=category,
                    matched_text=m.group(0),
                    target_label=target_label or text[:80],
                )

    return SafetyVerdict(needs_confirm=False, target_label=target_label)
