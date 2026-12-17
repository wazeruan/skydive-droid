"""Async size-1 latest-frame overwrite mailbox + binary frame codec (`SKDR`).

Binary WebSocket frame layout (16-byte big-endian header + JPEG bytes):
  [4B magic b"SKDR"][8B timestamp_ms uint64 BE][2B orig_width uint16 BE][2B orig_height uint16 BE][JPEG bytes]

Avoids +33% base64 overhead on continuous 10-30 FPS mobile video streams while
guaranteeing queue length <= 1 (stale unread frames are overwritten, never queued).
"""

from __future__ import annotations

import asyncio
import base64
import struct
import time
from dataclasses import dataclass

FRAME_MAGIC = b"SKDR"
FRAME_HEADER_FMT = ">4sQHH"
FRAME_HEADER_SIZE = struct.calcsize(FRAME_HEADER_FMT)  # 16 bytes

AUDIO_MAGIC = b"SKAU"
AUDIO_HEADER_FMT = ">4sI"
AUDIO_HEADER_SIZE = struct.calcsize(AUDIO_HEADER_FMT)  # 8 bytes
AUDIO_FLAG_MEDIA_PLAYING = 0x80000000
AUDIO_SAMPLE_RATE_MASK = 0x7FFFFFFF


@dataclass(frozen=True, slots=True)
class StreamFrame:
    seq: int
    timestamp_ms: float
    width: int
    height: int
    jpeg_bytes: bytes
    image_format: str = "jpeg"

    @property
    def age_ms(self) -> float:
        return max(0.0, time.time() * 1000.0 - self.timestamp_ms)

    def to_base64(self) -> str:
        return base64.b64encode(self.jpeg_bytes).decode("ascii")


def encode_binary_frame(
    jpeg_bytes: bytes,
    *,
    width: int,
    height: int,
    timestamp_ms: int | None = None,
) -> bytes:
    """Pack a JPEG frame into the 16-byte `SKDR` binary WebSocket wire format."""
    ts = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
    header = struct.pack(
        FRAME_HEADER_FMT,
        FRAME_MAGIC,
        max(0, ts),
        max(1, min(65535, int(width))),
        max(1, min(65535, int(height))),
    )
    return header + jpeg_bytes


def decode_binary_frame(payload: bytes, *, seq: int) -> StreamFrame:
    """Unpack a 16-byte `SKDR` binary WebSocket frame into a StreamFrame."""
    if len(payload) <= FRAME_HEADER_SIZE:
        raise ValueError(f"Binary frame too short ({len(payload)} bytes)")
    magic, ts_ms, width, height = struct.unpack(FRAME_HEADER_FMT, payload[:FRAME_HEADER_SIZE])
    if magic != FRAME_MAGIC:
        raise ValueError(f"Invalid binary frame magic: {magic!r}")
    jpeg_bytes = payload[FRAME_HEADER_SIZE:]
    if not jpeg_bytes:
        raise ValueError("Empty JPEG payload")
    return StreamFrame(
        seq=seq,
        timestamp_ms=float(ts_ms) if ts_ms > 0 else time.time() * 1000.0,
        width=width,
        height=height,
        jpeg_bytes=jpeg_bytes,
    )


def encode_binary_audio(
    pcm_bytes: bytes,
    *,
    sample_rate: int = 16000,
    media_playing: bool = False,
) -> bytes:
    """Pack raw 16-bit LE mono PCM bytes into an 8-byte `SKAU` binary audio packet."""
    rate_field = max(8000, min(96000, int(sample_rate)))
    if media_playing:
        rate_field |= AUDIO_FLAG_MEDIA_PLAYING
    header = struct.pack(AUDIO_HEADER_FMT, AUDIO_MAGIC, rate_field)
    return header + pcm_bytes


def decode_binary_audio_ex(payload: bytes) -> tuple[int, bool, bytes]:
    """Unpack an 8-byte `SKAU` binary audio packet into (sample_rate, media_playing, pcm_bytes)."""
    if len(payload) <= AUDIO_HEADER_SIZE:
        raise ValueError(f"Binary audio packet too short ({len(payload)} bytes)")
    magic, rate_field = struct.unpack(AUDIO_HEADER_FMT, payload[:AUDIO_HEADER_SIZE])
    if magic != AUDIO_MAGIC:
        raise ValueError(f"Invalid binary audio magic: {magic!r}")
    media_playing = bool(rate_field & AUDIO_FLAG_MEDIA_PLAYING)
    sample_rate = int(rate_field & AUDIO_SAMPLE_RATE_MASK)
    if not (8000 <= sample_rate <= 96000):
        raise ValueError(f"Invalid audio sample_rate: {sample_rate}")
    pcm_bytes = payload[AUDIO_HEADER_SIZE:]
    if len(pcm_bytes) < 2:
        raise ValueError("Empty PCM audio payload")
    return sample_rate, media_playing, pcm_bytes


def decode_binary_audio(payload: bytes) -> tuple[int, bytes]:
    """Unpack an 8-byte `SKAU` binary audio packet into (sample_rate, pcm_bytes)."""
    sample_rate, _media_playing, pcm_bytes = decode_binary_audio_ex(payload)
    return sample_rate, pcm_bytes


@dataclass(frozen=True, slots=True)
class StreamStats:
    received: int
    consumed: int
    dropped: int
    capture_fps: float


class AsyncLatestFrameMailbox:
    """Async capacity-1 overwrite slot for continuous video streams."""

    def __init__(self) -> None:
        self._latest: StreamFrame | None = None
        self._event = asyncio.Event()
        self._closed = False
        self._received = 0
        self._consumed = 0
        self._dropped = 0
        self._first_mono: float | None = None
        self._last_mono: float | None = None

    def put(self, frame: StreamFrame) -> None:
        if self._closed:
            return
        now = time.monotonic()
        if self._latest is not None:
            self._dropped += 1
        self._latest = frame
        self._received += 1
        if self._first_mono is None:
            self._first_mono = now
        self._last_mono = now
        self._event.set()

    def clear_unread(self) -> None:
        self._latest = None
        self._event.clear()

    async def take(self, timeout: float | None = 5.0) -> StreamFrame | None:
        if self._latest is None and not self._closed:
            try:
                if timeout is not None:
                    await asyncio.wait_for(self._event.wait(), timeout=timeout)
                else:
                    await self._event.wait()
            except asyncio.TimeoutError:
                return None
        if self._closed or self._latest is None:
            return None
        frame = self._latest
        self._latest = None
        self._event.clear()
        self._consumed += 1
        return frame

    def close(self) -> None:
        self._closed = True
        self._latest = None
        self._event.set()

    def stats(self) -> StreamStats:
        fps = 0.0
        if (
            self._received > 1
            and self._first_mono is not None
            and self._last_mono is not None
            and self._last_mono > self._first_mono
        ):
            fps = (self._received - 1) / (self._last_mono - self._first_mono)
        return StreamStats(
            received=self._received,
            consumed=self._consumed,
            dropped=self._dropped,
            capture_fps=fps,
        )
