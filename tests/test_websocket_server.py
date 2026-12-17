"""End-to-end tests for continuous binary WebSocket streaming, mailbox overwrite, & auth."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from skydive_droid.app import create_app
from skydive_droid.mailbox import (
    AsyncLatestFrameMailbox,
    StreamFrame,
    decode_binary_frame,
    encode_binary_frame,
)
from skydive_droid.model_client import MockSicoClient


def test_binary_frame_codec_roundtrip() -> None:
    raw_jpg = b"\xff\xd8\xff\xe0dummy-jpeg-bytes\xff\xd9"
    packet = encode_binary_frame(raw_jpg, width=1080, height=2340, timestamp_ms=1700000000000)
    assert packet[:4] == b"SKDR"
    assert len(packet) == 16 + len(raw_jpg)

    decoded = decode_binary_frame(packet, seq=7)
    assert decoded.seq == 7
    assert decoded.width == 1080
    assert decoded.height == 2340
    assert decoded.timestamp_ms == 1700000000000.0
    assert decoded.jpeg_bytes == raw_jpg

    with pytest.raises(ValueError):
        decode_binary_frame(b"BAD!" + b"\x00" * 20, seq=1)


async def test_async_mailbox_overwrites_stale_frames() -> None:
    mb = AsyncLatestFrameMailbox()
    for i in range(1, 11):
        mb.put(StreamFrame(seq=i, timestamp_ms=1000.0 + i, width=1080, height=2340, jpeg_bytes=b"\xff\xd8\xff\xd9"))
    st = mb.stats()
    assert st.received == 10
    assert st.dropped == 9

    got = await mb.take(timeout=1.0)
    assert got is not None
    assert got.seq == 10
    assert mb.stats().consumed == 1


def test_health_and_continuous_binary_websocket_stream() -> None:
    app = create_app(model_client=MockSicoClient(), auth_token="secret-123", action_settle_ms=0.0)
    with TestClient(app) as client:
        r = client.get("/health")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok"
        assert body["mode"] == "continuous_stream"
        assert body["auth_required"] is True

        # Wrong token rejected
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/agent?token=wrong"):
                pass

        # Continuous binary SKDR video stream + UI nodes + goal -> action -> done
        with client.websocket_connect("/ws/agent?token=secret-123") as ws:
            ready = ws.receive_json()
            assert ready["type"] == "ready"
            assert ready["binary_protocol"] == "SKDR"

            # Stream 5 rapid binary frames before goal even starts (simulating 15 FPS stream)
            for _ in range(5):
                ws.send_bytes(encode_binary_frame(b"\xff\xd8\xff\xd9", width=1080, height=2340))
            ws.send_json({"type": "ui_nodes", "ui_nodes": []})

            ws.send_json({"type": "set_goal", "goal": "Search weather"})
            st = ws.receive_json()
            assert st["type"] == "status"
            assert st["state"] == "running"

            # Worker immediately consumes the freshest overwritten frame (#5) without extra request!
            tel1 = ws.receive_json()
            act1 = ws.receive_json()
            assert tel1["type"] == "telemetry"
            assert tel1["frame_seq"] == 5
            assert tel1["frames_dropped"] == 4
            assert act1["type"] == "action"
            assert act1["action"]["action_type"] == "click"
            assert act1["action"]["x"] == 540

            # Push next live binary frame -> completes task
            ws.send_bytes(encode_binary_frame(b"\xff\xd8\xff\xd9", width=1080, height=2340))
            tel2 = ws.receive_json()
            done_st = ws.receive_json()
            assert tel2["type"] == "telemetry"
            assert tel2["frame_seq"] == 6
            assert done_st["type"] == "status"
            assert done_st["state"] == "done"

            ws.send_json({"type": "stop"})
            stopped = ws.receive_json()
            assert stopped["state"] == "stopped"
