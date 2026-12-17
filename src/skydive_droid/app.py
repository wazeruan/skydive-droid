"""FastAPI WebSocket server bridging the Android SkydiveDroid app to local Sico-GUI-4B/9B.

Design highlight: the WebSocket receive loop runs concurrently with a single
background inference task fed by a size-1 latest-frame overwrite slot. That way
spoken `stop`, `pause`, `steer`, and `confirm` messages are processed instantly
even while Sico-GUI inference is mid-flight.
"""

from __future__ import annotations

import asyncio
import hmac
import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse

from skydive_droid.model_client import (
    DEFAULT_LOCAL_MODEL_URL,
    DEFAULT_MODEL_NAME,
    ModelClientProtocol,
    SicoModelClient,
)
from skydive_droid.session import AgentSession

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
    <h1>SkydiveDroid Mac M4 Server</h1>
    <p>WebSocket endpoint for the Samsung S24+ companion app: <code>/ws/agent</code></p>
    <p id="status">Checking local Sico-GUI model server...</p>
    <pre id="health"></pre>
  </div>
  <script>
    fetch('/health').then(r => r.json()).then(d => {
      const ok = d.model && d.model.local_ok;
      document.getElementById('status').innerHTML = ok
        ? '<span class="ok">● Local Sico-GUI model READY</span>'
        : '<span class="bad">● Local llama-server offline (run: skydive-droid start-model)</span>';
      document.getElementById('health').textContent = JSON.stringify(d, null, 2);
    });
  </script>
</body>
</html>"""


def create_app(
    *,
    model_client: ModelClientProtocol | None = None,
    auth_token: str | None = None,
    max_steps: int = 25,
    safety_enabled: bool = True,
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

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        if owns_client:
            await client.aclose()

    app = FastAPI(title="SkydiveDroid Mac M4 Server", version="0.1.0", lifespan=lifespan)
    app.state.model_client = client

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        return MOBILE_TEST_HTML

    @app.get("/health")
    async def health() -> dict[str, Any]:
        model_health = await client.health()
        return {
            "status": "ok",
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
        send_lock = asyncio.Lock()

        async def send_event(evt: dict[str, Any]) -> None:
            async with send_lock:
                await ws.send_json(evt)

        # Size-1 latest-frame overwrite slot so incoming stop/steer is never blocked by inference
        latest_frame: dict[str, Any] | None = None
        frame_event = asyncio.Event()
        closed = False

        async def inference_worker() -> None:
            nonlocal latest_frame
            while not closed:
                await frame_event.wait()
                frame_event.clear()
                if closed:
                    break
                payload = latest_frame
                latest_frame = None
                if payload is None:
                    continue
                try:
                    events = await session.process_frame(
                        screenshot_b64=str(payload.get("image_b64") or ""),
                        screen_width=int(payload.get("width") or 1080),
                        screen_height=int(payload.get("height") or 2340),
                        ui_nodes=payload.get("ui_nodes") or [],
                        image_format=str(payload.get("format") or "jpeg"),
                    )
                    for evt in events:
                        if closed:
                            break
                        await send_event(evt)
                except Exception as exc:
                    if closed:
                        break
                    try:
                        await send_event({"type": "error", "message": str(exc)})
                    except Exception:
                        break

        worker_task = asyncio.create_task(inference_worker())
        await send_event({"type": "ready", "safety_enabled": safety_enabled, "max_steps": max_steps})

        try:
            while True:
                msg = await ws.receive_json()
                mtype = str(msg.get("type") or "").strip().lower()

                if mtype == "ping":
                    await send_event({"type": "pong"})
                elif mtype == "set_goal":
                    evt = session.set_goal(str(msg.get("goal") or ""))
                    await send_event(evt)
                elif mtype == "steer":
                    evt = session.steer(str(msg.get("text") or msg.get("goal") or ""))
                    await send_event(evt)
                elif mtype == "pause":
                    await send_event(session.pause())
                elif mtype == "resume":
                    await send_event(session.resume())
                elif mtype == "stop":
                    latest_frame = None
                    await send_event(session.stop())
                elif mtype == "confirm":
                    cid = str(msg.get("confirm_id") or "")
                    approved = bool(msg.get("approved", False))
                    for evt in session.resolve_confirmation(cid, approved):
                        await send_event(evt)
                elif mtype == "frame":
                    if msg.get("image_b64"):
                        latest_frame = msg
                        frame_event.set()
                else:
                    await send_event({"type": "error", "message": f"Unknown message type: {mtype}"})
        except WebSocketDisconnect:
            pass
        finally:
            closed = True
            frame_event.set()
            worker_task.cancel()
            try:
                await worker_task
            except (asyncio.CancelledError, Exception):
                pass

    return app
