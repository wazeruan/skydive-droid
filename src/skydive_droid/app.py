"""FastAPI WebSocket server bridging continuous Android video stream -> local Sico-GUI-4B/9B.

Streaming architecture (Skydive-style):
- Android streams continuous binary JPEG frames (`SKDR` header + JPEG) at 10-30 FPS
  over the WebSocket alongside lightweight JSON control & UI-node updates.
- Server writes every incoming frame into an `AsyncLatestFrameMailbox` (size-1
  drop-oldest overwrite slot) so capture FPS never builds up a queue.
- A concurrent inference worker continuously grabs the freshest frame whenever a
  goal is active, runs Sico-GUI, checks goal-version fencing & GuardianGate, and
  emits actions immediately—while spoken `stop`/`steer`/`confirm` messages arrive
  with zero delay on the same WebSocket.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse

from skydive_droid.mailbox import (
    AUDIO_MAGIC,
    AsyncLatestFrameMailbox,
    StreamFrame,
    decode_binary_audio_ex,
    decode_binary_frame,
)
from skydive_droid.model_client import (
    DEFAULT_LOCAL_MODEL_URL,
    DEFAULT_MODEL_NAME,
    ModelClientProtocol,
    SicoModelClient,
)
from skydive_droid.session import AgentSession
from skydive_droid.stt import LocalWhisperSTT, STTProtocol

logger = logging.getLogger("skydive_droid.ws")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(message)s")

MOBILE_TEST_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>SkydiveDroid Server</title>
  <style>
    body { font-family: -apple-system, system-ui, sans-serif; background: #0f172a; color: #f8fafc; margin: 0; padding: 24px; }
    .card { max-width: 520px; margin: 0 auto; background: #1e293b; border-radius: 14px; padding: 20px; }
    h1 { margin: 0 0 8px; font-size: 20px; }
    p { color: #94a3b8; font-size: 14px; }
    pre { background: #020617; padding: 12px; border-radius: 8px; overflow-x: auto; font-size: 12px; }
    .ok { color: #4ade80; } .bad { color: #f87171; }
  </style>
</head>
<body>
  <div class="card">
    <h1>SkydiveDroid Mac M4 Streaming Server</h1>
    <p>Continuous binary video + JSON WebSocket endpoint: <code>/ws/agent</code></p>
    <p id="status">Checking local Sico-GUI model server...</p>
    <pre id="health"></pre>
  </div>
  <script>
    fetch('/health').then(r => r.json()).then(d => {
      const ok = d.model && d.model.local_ok;
      document.getElementById('status').innerHTML = ok
        ? '<span class="ok">● Local Sico-GUI model READY (Streaming mode)</span>'
        : '<span class="bad">● Local llama-server offline (run: skydive-droid start-model)</span>';
      document.getElementById('health').textContent = JSON.stringify(d, null, 2);
    });
  </script>
</body>
</html>"""


STOP_WORDS = {"stop", "halt", "cancel", "abort", "停止", "停"}
PAUSE_WORDS = {"pause", "hold", "freeze", "暂停"}
RESUME_WORDS = {"resume", "continue", "继续"}
_WAKE_WORD_RE = re.compile(
    r"^(?:(?:hey|ok|okay|hi)[,，.!！\s]+)?"
    r"(?:(?:sky\s*dive|sky\s*drive|skydive|skydrive)(?=$|[\s,，:：.!！?？-])|小天)"
    r"[\s,，:：.!！?？-]*",
    re.IGNORECASE,
)


def strip_wake_word(text: str) -> tuple[bool, str]:
    """Check for a wake-word prefix (e.g. 'Skydive, ...') and return (matched, remainder)."""
    cleaned = text.strip()
    m = _WAKE_WORD_RE.match(cleaned)
    if not m:
        return False, cleaned
    return True, cleaned[m.end() :].strip()


def create_app(
    *,
    model_client: ModelClientProtocol | None = None,
    stt_engine: STTProtocol | None = None,
    auth_token: str | None = None,
    max_steps: int = 25,
    safety_enabled: bool = True,
    action_settle_ms: float = 180.0,
    warmup_stt: bool = False,
) -> FastAPI:
    token_expected = (
        auth_token if auth_token is not None else os.getenv("SKYDIVE_AUTH_TOKEN", "").strip()
    )
    owns_client = model_client is None
    client: ModelClientProtocol = model_client or SicoModelClient(
        local_url=os.getenv("SICO_MODEL_URL", DEFAULT_LOCAL_MODEL_URL),
        model_name=os.getenv("SICO_MODEL_NAME", DEFAULT_MODEL_NAME),
        fallback_url=os.getenv("SICO_FALLBACK_URL", ""),
        fallback_api_key=os.getenv("SICO_FALLBACK_API_KEY", ""),
        fallback_model=os.getenv("SICO_FALLBACK_MODEL", ""),
    )
    stt: STTProtocol = stt_engine or LocalWhisperSTT()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        async def _run_warmup() -> None:
            try:
                assert isinstance(stt, LocalWhisperSTT)
                await stt.warmup()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("STT startup warmup failed (will retry on first utterance): %s", exc)

        warmup_task: asyncio.Task[None] | None = None
        if warmup_stt and isinstance(stt, LocalWhisperSTT):
            warmup_task = asyncio.create_task(_run_warmup())
        yield
        if warmup_task is not None:
            if not warmup_task.done():
                warmup_task.cancel()
            try:
                await warmup_task
            except (asyncio.CancelledError, Exception):
                pass
        if owns_client:
            await client.aclose()

    app = FastAPI(title="SkydiveDroid Mac M4 Streaming Server", version="0.2.0", lifespan=lifespan)
    app.state.model_client = client

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        return MOBILE_TEST_HTML

    @app.get("/health")
    async def health() -> dict[str, Any]:
        model_health = await client.health()
        return {
            "status": "ok",
            "mode": "continuous_stream",
            "auth_required": bool(token_expected),
            "safety_enabled": safety_enabled,
            "model": model_health,
        }

    @app.websocket("/ws/agent")
    async def ws_agent(ws: WebSocket, token: str = Query(default="")) -> None:
        if token_expected and not hmac.compare_digest(token, token_expected):
            await ws.close(code=4401, reason="Invalid auth token")
            return

        await ws.accept()
        session = AgentSession(
            model_client=client,
            max_steps=max_steps,
            safety_enabled=safety_enabled,
        )
        mailbox = AsyncLatestFrameMailbox()
        active_event = asyncio.Event()
        send_lock = asyncio.Lock()
        audio_lock = asyncio.Lock()
        audio_tasks: set[asyncio.Task[None]] = set()
        latest_ui_nodes: list[dict[str, Any]] = []
        frame_seq = 0
        closed = False

        async def send_event(evt: dict[str, Any]) -> None:
            async with send_lock:
                await ws.send_json(evt)

        async def handle_audio_packet(
            sample_rate: int,
            pcm_bytes: bytes,
            media_playing: bool,
        ) -> None:
            async with audio_lock:
                if closed:
                    return
                try:
                    res = await stt.transcribe_pcm(pcm_bytes, sample_rate=sample_rate)
                except Exception as exc:
                    logger.warning("STT error: %s", exc)
                    if not closed:
                        try:
                            await send_event({"type": "error", "message": f"STT error: {exc}"})
                        except Exception:
                            pass
                    return

                if closed:
                    return
                raw_text = res.text.strip()
                if not raw_text:
                    logger.info(
                        "Voice audio (%.2fs, media=%s) produced empty transcript (%.0fms)",
                        res.audio_seconds,
                        media_playing,
                        res.latency_ms,
                    )
                    try:
                        await send_event(
                            {
                                "type": "transcript",
                                "text": "",
                                "intent": "empty",
                                "latency_ms": res.latency_ms,
                                "language": res.language,
                            }
                        )
                    except Exception:
                        pass
                    return

                has_wake, stripped = strip_wake_word(raw_text)
                text = stripped if has_wake else raw_text
                low = text.lower().strip(" .!?,;:'\"。！？，")
                goal_active = bool(session.goal and not session.stopped and not session.paused)

                # When phone media/video is playing, ignore speaker bleed unless addressed via wake word
                # (or an urgent stop/pause command while a goal is actively running).
                if media_playing and not has_wake:
                    if not (goal_active and (low in STOP_WORDS or low in PAUSE_WORDS)):
                        logger.info(
                            "Ignored media-playing audio (%.2fs, no wake word): %r",
                            res.audio_seconds,
                            raw_text,
                        )
                        try:
                            await send_event(
                                {
                                    "type": "transcript",
                                    "text": "",
                                    "intent": "ignored_media",
                                    "latency_ms": res.latency_ms,
                                    "language": res.language,
                                }
                            )
                        except Exception:
                            pass
                        return

                if not text:
                    # User only said the wake word with no command yet
                    try:
                        await send_event(
                            {
                                "type": "transcript",
                                "text": "",
                                "intent": "empty",
                                "latency_ms": res.latency_ms,
                                "language": res.language,
                            }
                        )
                    except Exception:
                        pass
                    return

                if low in STOP_WORDS:
                    intent = "stop"
                    active_event.clear()
                    mailbox.clear_unread()
                    status_evt = session.stop()
                elif low in PAUSE_WORDS:
                    intent = "pause"
                    active_event.clear()
                    status_evt = session.pause()
                elif low in RESUME_WORDS:
                    intent = "resume"
                    status_evt = session.resume()
                    if session.goal and not session.paused:
                        active_event.set()
                elif (
                    goal_active
                    and (
                        low.startswith("no ")
                        or low.startswith("wait ")
                        or low.startswith("instead ")
                    )
                ):
                    intent = "steer"
                    status_evt = session.steer(text)
                    if session.goal and not session.paused:
                        active_event.set()
                else:
                    intent = "set_goal"
                    status_evt = session.set_goal(text)
                    if session.goal and not session.paused:
                        active_event.set()

                logger.info(
                    "Voice [%s] (%sms via %s, %.2fs, media=%s, lang=%s): %r",
                    intent,
                    res.latency_ms,
                    res.backend,
                    res.audio_seconds,
                    media_playing,
                    res.language,
                    text,
                )
                try:
                    await send_event(
                        {
                            "type": "transcript",
                            "text": text,
                            "intent": intent,
                            "latency_ms": res.latency_ms,
                            "language": res.language,
                        }
                    )
                    await send_event(status_evt)
                except Exception:
                    pass

        async def inference_worker() -> None:
            while not closed:
                # Wait until there is an active unpaused goal with no pending confirmation
                if (
                    session.stopped
                    or session.paused
                    or not session.goal
                    or session.pending_confirm is not None
                ):
                    active_event.clear()
                    await active_event.wait()
                    if closed:
                        break
                    continue

                frame = await mailbox.take(timeout=0.5)
                if closed or frame is None:
                    continue
                if (
                    session.stopped
                    or session.paused
                    or not session.goal
                    or session.pending_confirm is not None
                ):
                    continue

                try:
                    events = await session.process_frame(
                        screenshot_b64=frame.to_base64(),
                        screen_width=frame.width,
                        screen_height=frame.height,
                        ui_nodes=latest_ui_nodes,
                        image_format=frame.image_format,
                    )
                    st = mailbox.stats()
                    dispatched_action = False
                    for evt in events:
                        if closed:
                            break
                        if evt.get("type") == "telemetry":
                            evt["frame_seq"] = frame.seq
                            evt["frame_age_ms"] = round(frame.age_ms, 1)
                            evt["frames_dropped"] = st.dropped
                            evt["capture_fps"] = round(st.capture_fps, 1)
                            logger.info(
                                "Step %s (%sms, frame #%s age=%sms drop=%s) -> %s | %s",
                                evt.get("step"),
                                evt.get("latency_ms"),
                                frame.seq,
                                evt["frame_age_ms"],
                                st.dropped,
                                evt.get("action_type"),
                                evt.get("summary", ""),
                            )
                        elif evt.get("type") == "action":
                            dispatched_action = True
                        await send_event(evt)

                    # Brief settle window after dispatching a tap/swipe so the stream refreshes
                    if dispatched_action and action_settle_ms > 0 and not closed:
                        await asyncio.sleep(action_settle_ms / 1000.0)
                except Exception as exc:
                    if closed:
                        break
                    try:
                        await send_event({"type": "error", "message": str(exc)})
                    except Exception:
                        break

        worker_task = asyncio.create_task(inference_worker())
        await send_event(
            {
                "type": "ready",
                "mode": "continuous_stream",
                "binary_protocol": "SKDR",
                "safety_enabled": safety_enabled,
                "max_steps": max_steps,
            }
        )

        try:
            while True:
                raw_msg = await ws.receive()
                if raw_msg.get("type") == "websocket.disconnect":
                    break

                # Binary payload: either `SKAU` voice utterance or `SKDR` video frame
                bdata = raw_msg.get("bytes")
                if bdata is not None:
                    if bdata[:4] == AUDIO_MAGIC:
                        try:
                            sr, media_playing, pcm = decode_binary_audio_ex(bdata)
                        except ValueError as exc:
                            await send_event({"type": "error", "message": str(exc)})
                            continue
                        task = asyncio.create_task(handle_audio_packet(sr, pcm, media_playing))
                        audio_tasks.add(task)
                        task.add_done_callback(audio_tasks.discard)
                        continue

                    frame_seq += 1
                    try:
                        frame = decode_binary_frame(bdata, seq=frame_seq)
                        mailbox.put(frame)
                    except ValueError as exc:
                        await send_event({"type": "error", "message": str(exc)})
                    continue

                # JSON control message (or legacy JSON frame)
                text_data = raw_msg.get("text")
                if text_data is None:
                    continue
                try:
                    msg = json.loads(text_data)
                except json.JSONDecodeError:
                    await send_event({"type": "error", "message": "Invalid JSON message"})
                    continue

                mtype = str(msg.get("type") or "").strip().lower()
                if mtype == "ping":
                    await send_event({"type": "pong"})
                elif mtype == "ui_nodes":
                    nodes = msg.get("ui_nodes")
                    if isinstance(nodes, list):
                        latest_ui_nodes = nodes
                elif mtype == "set_goal":
                    goal_str = str(msg.get("goal") or "")
                    logger.info("Goal received: %r", goal_str)
                    evt = session.set_goal(goal_str)
                    await send_event(evt)
                    if session.goal and not session.paused:
                        active_event.set()
                elif mtype == "steer":
                    steer_str = str(msg.get("text") or msg.get("goal") or "")
                    logger.info("Steer received: %r", steer_str)
                    evt = session.steer(steer_str)
                    await send_event(evt)
                    if session.goal and not session.paused:
                        active_event.set()
                elif mtype == "pause":
                    active_event.clear()
                    await send_event(session.pause())
                elif mtype == "resume":
                    evt = session.resume()
                    await send_event(evt)
                    if session.goal and not session.paused:
                        active_event.set()
                elif mtype == "stop":
                    active_event.clear()
                    mailbox.clear_unread()
                    await send_event(session.stop())
                elif mtype == "confirm":
                    cid = str(msg.get("confirm_id") or "")
                    approved = bool(msg.get("approved", False))
                    for evt in session.resolve_confirmation(cid, approved):
                        await send_event(evt)
                    if approved and session.goal and not session.paused:
                        active_event.set()
                elif mtype == "frame":
                    # Backwards-compatible JSON base64 frame
                    b64 = str(msg.get("image_b64") or "")
                    if b64:
                        if isinstance(msg.get("ui_nodes"), list):
                            latest_ui_nodes = msg["ui_nodes"]
                        frame_seq += 1
                        try:
                            jpeg_bytes = base64.b64decode(b64)
                        except Exception:
                            jpeg_bytes = b""
                        if jpeg_bytes:
                            mailbox.put(
                                StreamFrame(
                                    seq=frame_seq,
                                    timestamp_ms=time.time() * 1000.0,
                                    width=int(msg.get("width") or 1080),
                                    height=int(msg.get("height") or 2340),
                                    jpeg_bytes=jpeg_bytes,
                                    image_format=str(msg.get("format") or "jpeg"),
                                )
                            )
                else:
                    await send_event({"type": "error", "message": f"Unknown message type: {mtype}"})
        except WebSocketDisconnect:
            pass
        finally:
            closed = True
            active_event.set()
            mailbox.close()
            worker_task.cancel()
            for t in list(audio_tasks):
                t.cancel()
            try:
                await worker_task
            except (asyncio.CancelledError, Exception):
                pass
            if audio_tasks:
                await asyncio.gather(*list(audio_tasks), return_exceptions=True)

    return app
