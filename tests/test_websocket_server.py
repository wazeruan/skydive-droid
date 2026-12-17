"""End-to-end tests for FastAPI WebSocket protocol & auth token handling."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from skydive_droid.app import create_app
from skydive_droid.model_client import MockSicoClient


def test_health_and_websocket_full_loop() -> None:
    app = create_app(model_client=MockSicoClient(), auth_token="secret-123")
    with TestClient(app) as client:
        r = client.get("/health")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok"
        assert body["auth_required"] is True
        assert body["model"]["local_ok"] is True

        # Wrong token is rejected
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/agent?token=wrong"):
                pass

        # Valid token runs set_goal -> frame -> action -> frame -> done
        with client.websocket_connect("/ws/agent?token=secret-123") as ws:
            ready = ws.receive_json()
            assert ready["type"] == "ready"

            ws.send_json({"type": "set_goal", "goal": "Search weather"})
            st = ws.receive_json()
            assert st["type"] == "status"
            assert st["state"] == "running"

            ws.send_json(
                {
                    "type": "frame",
                    "image_b64": "AAAA",
                    "width": 1080,
                    "height": 2340,
                    "ui_nodes": [],
                }
            )
            tel1 = ws.receive_json()
            act1 = ws.receive_json()
            assert tel1["type"] == "telemetry"
            assert act1["type"] == "action"
            assert act1["action"]["action_type"] == "click"
            assert act1["action"]["x"] == 540

            ws.send_json(
                {
                    "type": "frame",
                    "image_b64": "BBBB",
                    "width": 1080,
                    "height": 2340,
                    "ui_nodes": [],
                }
            )
            tel2 = ws.receive_json()
            done_st = ws.receive_json()
            assert tel2["type"] == "telemetry"
            assert done_st["type"] == "status"
            assert done_st["state"] == "done"

            ws.send_json({"type": "stop"})
            stopped = ws.receive_json()
            assert stopped["state"] == "stopped"
