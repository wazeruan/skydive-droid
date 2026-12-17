"""Optional USB / Wireless ADB bridge to test Sico-GUI-4B on your S24+ before building the APK."""

from __future__ import annotations

import asyncio
import base64
import io
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from PIL import Image
from rich.console import Console

from skydive_droid.model_client import ModelClientProtocol
from skydive_droid.session import AgentSession
from skydive_droid.sico_prompt import SicoAction

console = Console()


@dataclass(frozen=True, slots=True)
class AdbScreenshot:
    jpeg_b64: str
    width: int
    height: int


def _find_adb() -> str:
    ext_adb = Path("/Volumes/Samsung/dev/android-sdk/platform-tools/adb")
    if ext_adb.exists():
        return str(ext_adb)
    return shutil.which("adb") or "adb"


def _adb_cmd(args: list[str], serial: str | None = None) -> list[str]:
    base = [_find_adb()]
    if serial:
        base.extend(["-s", serial])
    return base + args


def capture_adb_screenshot(
    *,
    serial: str | None = None,
    max_height: int = 1280,
    jpeg_quality: int = 75,
) -> AdbScreenshot:
    """Capture screen via `adb exec-out screencap -p` and return scaled JPEG + original display dims."""
    res = subprocess.run(_adb_cmd(["exec-out", "screencap", "-p"], serial), capture_output=True)
    if res.returncode != 0 or not res.stdout:
        err = res.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"adb screencap failed: {err or res.returncode}")

    with Image.open(io.BytesIO(res.stdout)) as img:
        orig_w, orig_h = img.size
        rgb = img.convert("RGB")
        if orig_h > max_height:
            scale = max_height / orig_h
            rgb = rgb.resize((max(1, int(orig_w * scale)), max_height), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=jpeg_quality)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return AdbScreenshot(jpeg_b64=b64, width=orig_w, height=orig_h)


def execute_adb_action(
    action: SicoAction,
    *,
    screen_width: int,
    screen_height: int,
    serial: str | None = None,
    dry_run: bool = True,
) -> str:
    """Translate a SicoAction into an ADB input command (or dry-run log)."""
    t = action.action_type
    cmd: list[str] | None = None
    desc = f"{t}"

    if t == "click" and action.pixel_x is not None and action.pixel_y is not None:
        cmd = ["shell", "input", "tap", str(action.pixel_x), str(action.pixel_y)]
        desc = f"tap({action.pixel_x}, {action.pixel_y})"
    elif t == "double_tap" and action.pixel_x is not None and action.pixel_y is not None:
        desc = f"double_tap({action.pixel_x}, {action.pixel_y})"
        if dry_run:
            return f"[dry-run] {desc}"
        tap = _adb_cmd(["shell", "input", "tap", str(action.pixel_x), str(action.pixel_y)], serial)
        subprocess.run(tap, check=False)
        time.sleep(0.08)
        subprocess.run(tap, check=False)
        return desc
    elif t == "long_press" and action.pixel_x is not None and action.pixel_y is not None:
        x, y = str(action.pixel_x), str(action.pixel_y)
        cmd = ["shell", "input", "swipe", x, y, x, y, "650"]
        desc = f"long_press({x}, {y})"
    elif (
        t == "drag"
        and action.pixel_x is not None
        and action.pixel_y is not None
        and action.pixel_end_x is not None
        and action.pixel_end_y is not None
    ):
        cmd = [
            "shell",
            "input",
            "swipe",
            str(action.pixel_x),
            str(action.pixel_y),
            str(action.pixel_end_x),
            str(action.pixel_end_y),
            "450",
        ]
        desc = f"drag({action.pixel_x},{action.pixel_y} -> {action.pixel_end_x},{action.pixel_end_y})"
    elif t == "scroll":
        cx, cy = screen_width // 2, screen_height // 2
        dy = int(screen_height * 0.28)
        dx = int(screen_width * 0.30)
        # Scroll direction is inverse to finger swipe direction (per Sico prompt)
        if action.direction == "down":
            x1, y1, x2, y2 = cx, cy + dy, cx, cy - dy
        elif action.direction == "up":
            x1, y1, x2, y2 = cx, cy - dy, cx, cy + dy
        elif action.direction == "right":
            x1, y1, x2, y2 = cx + dx, cy, cx - dx, cy
        else:
            x1, y1, x2, y2 = cx - dx, cy, cx + dx, cy
        cmd = ["shell", "input", "swipe", str(x1), str(y1), str(x2), str(y2), "300"]
        desc = f"scroll({action.direction})"
    elif t == "input_text":
        # Shell-quote text after converting whitespace to %s so metacharacters cannot execute in Android sh
        safe = shlex.quote(re.sub(r"\s+", "%s", action.text))
        cmd = ["shell", "input", "text", safe]
        desc = f"input_text({action.text!r})"
    elif t == "navigate_back":
        cmd = ["shell", "input", "keyevent", "4"]
        desc = "back"
    elif t == "navigate_home":
        cmd = ["shell", "input", "keyevent", "3"]
        desc = "home"
    elif t == "keyboard_enter":
        cmd = ["shell", "input", "keyevent", "66"]
        desc = "enter"
    elif t == "wait":
        if not dry_run:
            time.sleep(1.0)
        return "wait(1s)"
    else:
        return f"noop({t})"

    if dry_run or cmd is None:
        return f"[dry-run] {desc}"
    subprocess.run(_adb_cmd(cmd, serial), check=False)
    return desc


async def run_adb_loop(
    *,
    goal: str,
    model_client: ModelClientProtocol,
    serial: str | None = None,
    max_steps: int = 12,
    execute: bool = False,
    step_delay_s: float = 0.8,
) -> int:
    session = AgentSession(model_client=model_client, max_steps=max_steps, safety_enabled=True)
    session.set_goal(goal)
    console.print(f"[bold]ADB Sico-GUI Goal:[/bold] {goal} (execute={execute})")

    for _ in range(max_steps):
        shot = capture_adb_screenshot(serial=serial)
        events = await session.process_frame(
            screenshot_b64=shot.jpeg_b64,
            screen_width=shot.width,
            screen_height=shot.height,
        )
        for evt in events:
            etype = evt["type"]
            if etype == "telemetry":
                console.print(
                    f"[cyan]step {evt['step']:02d}[/cyan] {evt['latency_ms']}ms "
                    f"({evt['backend']}) -> [green]{evt['action_type']}[/green] | {evt['summary']}"
                )
            elif etype == "confirm_required":
                console.print(
                    f"[bold yellow]CONFIRM REQUIRED ({evt['category']}):[/bold yellow] "
                    f"{evt['target_label']} -> {evt['action']}"
                )
                ans = input("Approve sensitive action? [y/N]: ").strip().lower()
                for ce in session.resolve_confirmation(evt["confirm_id"], approved=(ans == "y")):
                    if ce["type"] == "action":
                        act = _action_from_wire(ce["action"])
                        detail = execute_adb_action(
                            act, screen_width=shot.width, screen_height=shot.height, serial=serial, dry_run=not execute
                        )
                        console.print(f"  executed: {detail}")
            elif etype == "action":
                act = _action_from_wire(evt["action"])
                detail = execute_adb_action(
                    act, screen_width=shot.width, screen_height=shot.height, serial=serial, dry_run=not execute
                )
                console.print(f"  executed: {detail}")
            elif etype == "answer":
                console.print(f"[bold green]ANSWER:[/bold green] {evt['text']}")
                return 0
            elif etype == "status" and evt.get("state") in {"done", "infeasible", "stopped"}:
                console.print(f"[bold]Status:[/bold] {evt['state']} — {evt.get('message', '')}")
                return 0
        await asyncio.sleep(step_delay_s)
    return 0


def _action_from_wire(d: dict) -> SicoAction:
    return SicoAction(
        action_type=str(d.get("action_type", "wait")),
        pixel_x=d.get("x"),
        pixel_y=d.get("y"),
        pixel_end_x=d.get("end_x"),
        pixel_end_y=d.get("end_y"),
        text=str(d.get("text", "")),
        direction=str(d.get("direction", "")),
        goal_status=str(d.get("goal_status", "")),
        summary=str(d.get("summary", "")),
    )
