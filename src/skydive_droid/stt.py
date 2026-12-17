"""Local on-device speech-to-text on Apple Silicon M4 via faster-whisper (CPU INT8).

Runs on M4 CPU so it never contends with `llama-server` (Sico-GUI-4B on Metal GPU),
requires zero cloud APIs or macOS Speech Recognition TCC permissions, and handles
English, Chinese, and mixed speech automatically.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np

logger = logging.getLogger("skydive_droid.stt")

DEFAULT_WHISPER_MODEL = "base"
DEFAULT_WHISPER_SSD_DIR = Path("/Volumes/Samsung/models/whisper")


@dataclass(frozen=True, slots=True)
class TranscriptionResult:
    text: str
    language: str
    latency_ms: float
    audio_seconds: float


class STTProtocol(Protocol):
    async def transcribe_pcm(self, pcm_bytes: bytes, sample_rate: int = 16000) -> TranscriptionResult: ...


def pcm16_to_float32(pcm_bytes: bytes, sample_rate: int = 16000) -> np.ndarray:
    """Convert raw little-endian 16-bit signed mono PCM bytes into 16 kHz float32 [-1, 1]."""
    even_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if even_len <= 0:
        return np.zeros(0, dtype=np.float32)
    samples = np.frombuffer(pcm_bytes[:even_len], dtype="<i2").astype(np.float32) / 32768.0
    if sample_rate == 16000 or samples.size == 0:
        return samples
    # Lightweight linear resampling to 16 kHz if device used another rate
    target_len = max(1, int(round(samples.size * (16000.0 / float(sample_rate)))))
    x_old = np.linspace(0.0, 1.0, num=samples.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=target_len, endpoint=False)
    return np.interp(x_new, x_old, samples).astype(np.float32)


def default_whisper_dir() -> str:
    env_dir = os.getenv("SKYDIVE_WHISPER_DIR", "").strip()
    if env_dir:
        return env_dir
    if Path("/Volumes/Samsung").exists():
        DEFAULT_WHISPER_SSD_DIR.mkdir(parents=True, exist_ok=True)
        return str(DEFAULT_WHISPER_SSD_DIR)
    fallback = Path.home() / ".cache" / "skydive-droid" / "whisper"
    fallback.mkdir(parents=True, exist_ok=True)
    return str(fallback)


class LocalWhisperSTT:
    """Lazy-loaded CTranslate2 INT8 Whisper transcriber running off the event loop."""

    def __init__(
        self,
        model_size: str | None = None,
        download_root: str | None = None,
        language: str | None = None,
    ) -> None:
        self.model_size = (model_size or os.getenv("SKYDIVE_WHISPER_MODEL", DEFAULT_WHISPER_MODEL)).strip()
        self.download_root = download_root or default_whisper_dir()
        env_lang = os.getenv("SKYDIVE_WHISPER_LANG", "").strip()
        self.language = language if language is not None else (env_lang or None)
        self._model = None
        self._lock = threading.Lock()

    def _ensure_model(self):
        if self._model is not None:
            return self._model
        with self._lock:
            if self._model is not None:
                return self._model
            from faster_whisper import WhisperModel

            t0 = time.perf_counter()
            try:
                self._model = WhisperModel(
                    self.model_size,
                    device="cpu",
                    compute_type="int8",
                    download_root=self.download_root,
                    local_files_only=True,
                )
            except Exception:
                self._model = WhisperModel(
                    self.model_size,
                    device="cpu",
                    compute_type="int8",
                    download_root=self.download_root,
                    local_files_only=False,
                )
            logger.info(
                "Loaded faster-whisper '%s' (cpu/int8) from %s in %.0fms",
                self.model_size,
                self.download_root,
                (time.perf_counter() - t0) * 1000.0,
            )
            return self._model

    def _transcribe_sync(self, pcm_bytes: bytes, sample_rate: int) -> TranscriptionResult:
        t0 = time.perf_counter()
        audio = pcm16_to_float32(pcm_bytes, sample_rate=sample_rate)
        audio_sec = float(audio.size) / 16000.0
        if audio_sec < 0.2:
            return TranscriptionResult(text="", language="", latency_ms=0.0, audio_seconds=audio_sec)

        model = self._ensure_model()
        segments, info = model.transcribe(
            audio,
            language=self.language,
            beam_size=1,
            best_of=1,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 350},
            condition_on_previous_text=False,
        )
        text = " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()
        latency_ms = (time.perf_counter() - t0) * 1000.0
        lang = getattr(info, "language", "") or ""
        return TranscriptionResult(
            text=text,
            language=lang,
            latency_ms=round(latency_ms, 1),
            audio_seconds=round(audio_sec, 2),
        )

    async def transcribe_pcm(self, pcm_bytes: bytes, sample_rate: int = 16000) -> TranscriptionResult:
        return await asyncio.to_thread(self._transcribe_sync, pcm_bytes, sample_rate)


class MockSTT:
    """Deterministic STT fake for unit tests."""

    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[int, int]] = []

    async def transcribe_pcm(self, pcm_bytes: bytes, sample_rate: int = 16000) -> TranscriptionResult:
        self.calls.append((len(pcm_bytes), sample_rate))
        text = self._responses.pop(0) if self._responses else ""
        return TranscriptionResult(
            text=text,
            language="en",
            latency_ms=12.0,
            audio_seconds=round(len(pcm_bytes) / float(max(1, sample_rate * 2)), 2),
        )
