"""End-to-end tests for continuous binary WebSocket streaming, mailbox overwrite, & auth."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from skydive_droid.app import create_app
from skydive_droid.mailbox import (
    AsyncLatestFrameMailbox,
    StreamFrame,
    decode_binary_audio,
    decode_binary_audio_ex,
    decode_binary_frame,
    encode_binary_audio,
    encode_binary_frame,
)
from skydive_droid.model_client import MockSicoClient
from skydive_droid.stt import MockSTT, pcm16_to_float32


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


def test_binary_audio_codec_and_websocket_stt() -> None:
    pcm = b"\x00\x01\x00\xff" * 8000  # 1 second at 16 kHz (32000 bytes = 16000 samples)
    pkt = encode_binary_audio(pcm, sample_rate=16000)
    assert pkt[:4] == b"SKAU"
    assert len(pkt) == 8 + len(pcm)

    sr, decoded_pcm = decode_binary_audio(pkt)
    assert sr == 16000
    assert decoded_pcm == pcm

    f32 = pcm16_to_float32(pcm, sample_rate=16000)
    assert f32.shape == (16000,)
    assert float(f32.max()) <= 1.0 and float(f32.min()) >= -1.0

    mock_stt = MockSTT(["Open YouTube", "stop"])
    app = create_app(
        model_client=MockSicoClient(),
        stt_engine=mock_stt,
        auth_token="secret-123",
        action_settle_ms=0.0,
    )
    with TestClient(app) as client:
        with client.websocket_connect("/ws/agent?token=secret-123") as ws:
            ready = ws.receive_json()
            assert ready["type"] == "ready"

            # Push a live binary video frame, then speak via SKAU binary audio
            ws.send_bytes(encode_binary_frame(b"\xff\xd8\xff\xd9", width=1080, height=2340))
            ws.send_bytes(encode_binary_audio(pcm, sample_rate=16000))

            got_types: list[str] = []
            transcript_evt = None
            action_evt = None
            for _ in range(4):
                evt = ws.receive_json()
                got_types.append(evt["type"])
                if evt["type"] == "transcript":
                    transcript_evt = evt
                elif evt["type"] == "action":
                    action_evt = evt
            assert transcript_evt is not None
            assert transcript_evt["text"] == "Open YouTube"
            assert transcript_evt["intent"] == "set_goal"
            assert action_evt is not None
            assert action_evt["action"]["action_type"] == "click"

            # Speak "stop" via SKAU audio -> stops session immediately
            ws.send_bytes(encode_binary_audio(pcm, sample_rate=16000))
            t_stop = ws.receive_json()
            s_stop = ws.receive_json()
            assert t_stop["type"] == "transcript"
            assert t_stop["intent"] == "stop"
            assert s_stop["type"] == "status"
            assert s_stop["state"] == "stopped"


def test_media_playing_wake_word_filter() -> None:
    pcm = b"\x00\x01\x00\xff" * 8000
    pkt_media = encode_binary_audio(pcm, sample_rate=16000, media_playing=True)
    sr, media_flag, decoded = decode_binary_audio_ex(pkt_media)
    assert sr == 16000
    assert media_flag is True
    assert decoded == pcm

    mock_stt = MockSTT(
        [
            "Welcome back to my YouTube channel guys",
            "Skydivers jump from planes",
            "Hey, Skydive, open Chrome",
        ]
    )
    app = create_app(
        model_client=MockSicoClient(),
        stt_engine=mock_stt,
        auth_token="secret-123",
        action_settle_ms=0.0,
    )
    with TestClient(app) as client:
        with client.websocket_connect("/ws/agent?token=secret-123") as ws:
            ws.receive_json()  # ready

            # Video dialogue while media_playing=True -> ignored (no wake word)
            ws.send_bytes(encode_binary_audio(pcm, sample_rate=16000, media_playing=True))
            ignored = ws.receive_json()
            assert ignored["type"] == "transcript"
            assert ignored["intent"] == "ignored_media"
            assert ignored["text"] == ""

            # Partial-word collision ("Skydivers") -> ignored (word boundary required)
            ws.send_bytes(encode_binary_audio(pcm, sample_rate=16000, media_playing=True))
            ignored2 = ws.receive_json()
            assert ignored2["type"] == "transcript"
            assert ignored2["intent"] == "ignored_media"

            # User says wake word with comma after "Hey," -> stripped & accepted
            ws.send_bytes(encode_binary_audio(pcm, sample_rate=16000, media_playing=True))
            accepted = ws.receive_json()
            status = ws.receive_json()
            assert accepted["type"] == "transcript"
            assert accepted["intent"] == "set_goal"
            assert accepted["text"] == "open Chrome"
            assert status["type"] == "status"
            assert status["state"] == "running"
