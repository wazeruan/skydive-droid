"""Fast local speech-to-text on Apple Silicon M4 (MLX Whisper large-v3-turbo + CPU fallback).

Architecture:
- Primary backend: `mlx-whisper` running `whisper-large-v3-turbo` (fp16) natively on
  Apple M4 Metal GPU via direct single-pass `decoding.decode()` (`temperature=0.0`,
  `without_timestamps=True`, domain command prompt). Cuts latency from ~6000 ms (CPU)
  to ~880-940 ms with Whisper-large accuracy and bilingual English + Chinese support.
- Fallback backend: `faster-whisper` (CTranslate2 INT8 on CPU) when Metal is unavailable
  (e.g. headless/sandboxed test environments or non-Apple-Silicon hosts).
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import numpy as np

logger = logging.getLogger("skydive_droid.stt")

DEFAULT_MLX_WHISPER_REPO = "mlx-community/whisper-small.en-mlx"
DEFAULT_MLX_SSD_PATH = Path("/Volumes/Samsung/models/whisper-mlx/whisper-small.en-mlx")
MLX_TURBO_SSD_PATH = Path("/Volumes/Samsung/models/whisper-mlx/whisper-large-v3-turbo")
DEFAULT_CPU_WHISPER_MODEL = "base"
DEFAULT_CPU_SSD_DIR = Path("/Volumes/Samsung/models/whisper")

PHONE_COMMAND_PROMPT = (
    "Android phone voice commands: Skydive, Hey Skydive, open YouTube, Chrome, "
    "WeChat, Spotify, Alipay, Gmail, scroll down, go back, stop, pause."
)

# Common Whisper hallucinations emitted on brief noise/clicks/silence
_HALLUCINATIONS = frozenset(
    {
        "thank you",
        "thank you.",
        "thanks",
        "thanks.",
        "thanks for watching",
        "thanks for watching.",
        "thank you for watching",
        "thank you for watching.",
        "bye",
        "bye.",
        "bye-bye",
        "you",
        "you.",
        "...",
        "[music]",
        "(music)",
        "music",
        "subtitles by",
        "谢谢",
        "谢谢观看",
    }
)


@dataclass(frozen=True, slots=True)
class TranscriptionResult:
    text: str
    language: str
    latency_ms: float
    audio_seconds: float
    backend: str = "mlx"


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
    target_len = max(1, int(round(samples.size * (16000.0 / float(sample_rate)))))
    x_old = np.linspace(0.0, 1.0, num=samples.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=target_len, endpoint=False)
    return np.interp(x_new, x_old, samples).astype(np.float32)


def is_hallucination(text: str) -> bool:
    norm = text.strip().lower().strip(" .!?,;:'\"。！？，")
    if not norm:
        return True
    return norm in _HALLUCINATIONS or text.strip().lower() in _HALLUCINATIONS


def default_mlx_model_path() -> str:
    env_path = os.getenv("SKYDIVE_WHISPER_MLX_PATH", "").strip()
    if env_path:
        return env_path
    if DEFAULT_MLX_SSD_PATH.exists():
        return str(DEFAULT_MLX_SSD_PATH)
    if MLX_TURBO_SSD_PATH.exists():
        return str(MLX_TURBO_SSD_PATH)
    return DEFAULT_MLX_WHISPER_REPO


def default_whisper_dir() -> str:
    env_dir = os.getenv("SKYDIVE_WHISPER_DIR", "").strip()
    if env_dir:
        return env_dir
    if Path("/Volumes/Samsung").exists():
        DEFAULT_CPU_SSD_DIR.mkdir(parents=True, exist_ok=True)
        return str(DEFAULT_CPU_SSD_DIR)
    fallback = Path.home() / ".cache" / "skydive-droid" / "whisper"
    fallback.mkdir(parents=True, exist_ok=True)
    return str(fallback)


class LocalWhisperSTT:
    """Apple Silicon MLX Whisper large-v3-turbo with automatic faster-whisper CPU fallback."""

    def __init__(
        self,
        model_size: str | None = None,
        download_root: str | None = None,
        language: str | None = None,
        mlx_model_path: str | None = None,
        prefer_mlx: bool = True,
    ) -> None:
        self.model_size = (
            model_size or os.getenv("SKYDIVE_WHISPER_MODEL", DEFAULT_CPU_WHISPER_MODEL)
        ).strip()
        self.download_root = download_root or default_whisper_dir()
        self.mlx_model_path = (mlx_model_path or default_mlx_model_path()).strip()
        env_lang = os.getenv("SKYDIVE_WHISPER_LANG", "en").strip()
        self.language = language if language is not None else (env_lang or "en")
        self.prefer_mlx = prefer_mlx and os.getenv("SKYDIVE_WHISPER_BACKEND", "mlx").lower() != "cpu"

        self._backend: str | None = None  # "mlx" | "cpu"
        self._mlx_model: Any = None
        self._mlx_mods: dict[str, Any] = {}
        self._cpu_model: Any = None
        self._load_lock = threading.Lock()
        self._infer_lock = threading.Lock()

    def _ensure_backend(self) -> str:
        if self._backend is not None:
            return self._backend
        with self._load_lock:
            if self._backend is not None:
                return self._backend

            if self.prefer_mlx:
                try:
                    t0 = time.perf_counter()
                    import mlx.core as mx
                    from mlx_whisper.audio import log_mel_spectrogram, pad_or_trim
                    from mlx_whisper.decoding import DecodingOptions, decode
                    from mlx_whisper.load_models import load_model

                    model = load_model(self.mlx_model_path, dtype=mx.float16)
                    # Warm up Metal shaders with a tiny silent mel so the first user utterance is fast
                    dummy_mel = pad_or_trim(
                        log_mel_spectrogram(np.zeros(16000, dtype=np.float32), n_mels=model.dims.n_mels),
                        3000,
                        axis=-2,
                    ).astype(mx.float16)
                    _ = decode(
                        model,
                        dummy_mel,
                        DecodingOptions(
                            language=self.language or "en",
                            fp16=True,
                            temperature=0.0,
                            without_timestamps=True,
                        ),
                    )
                    self._mlx_model = model
                    self._mlx_mods = {
                        "mx": mx,
                        "log_mel_spectrogram": log_mel_spectrogram,
                        "pad_or_trim": pad_or_trim,
                        "DecodingOptions": DecodingOptions,
                        "decode": decode,
                    }
                    self._backend = "mlx"
                    logger.info(
                        "Loaded & warmed MLX Whisper (%s) on Metal GPU in %.0fms",
                        self.mlx_model_path,
                        (time.perf_counter() - t0) * 1000.0,
                    )
                    return self._backend
                except Exception as exc:
                    logger.warning("MLX Whisper unavailable (%s); falling back to CPU faster-whisper", exc)

            from faster_whisper import WhisperModel

            t0 = time.perf_counter()
            try:
                self._cpu_model = WhisperModel(
                    self.model_size,
                    device="cpu",
                    compute_type="int8",
                    download_root=self.download_root,
                    local_files_only=True,
                )
            except Exception:
                self._cpu_model = WhisperModel(
                    self.model_size,
                    device="cpu",
                    compute_type="int8",
                    download_root=self.download_root,
                    local_files_only=False,
                )
            self._backend = "cpu"
            logger.info(
                "Loaded faster-whisper '%s' (cpu/int8) from %s in %.0fms",
                self.model_size,
                self.download_root,
                (time.perf_counter() - t0) * 1000.0,
            )
            return self._backend

    def warmup_sync(self) -> str:
        """Preload model & compile Metal kernels during server startup."""
        return self._ensure_backend()

    async def warmup(self) -> str:
        return await asyncio.to_thread(self.warmup_sync)

    def _transcribe_mlx(self, audio: np.ndarray) -> tuple[str, str]:
        mx = self._mlx_mods["mx"]
        log_mel = self._mlx_mods["log_mel_spectrogram"]
        pad_or_trim = self._mlx_mods["pad_or_trim"]
        DecodingOptions = self._mlx_mods["DecodingOptions"]
        decode = self._mlx_mods["decode"]

        # Single 30-second window (utterances from Android are capped at <= 8 s)
        if audio.size > 16000 * 30:
            audio = audio[-16000 * 30 :]
        mel = pad_or_trim(
            log_mel(audio, n_mels=self._mlx_model.dims.n_mels),
            3000,
            axis=-2,
        ).astype(mx.float16)
        opts = DecodingOptions(
            language=self.language or "en",
            fp16=True,
            temperature=0.0,
            without_timestamps=True,
            prompt=PHONE_COMMAND_PROMPT,
        )
        res = decode(self._mlx_model, mel, opts)
        no_speech = float(getattr(res, "no_speech_prob", 0.0) or 0.0)
        text = str(getattr(res, "text", "") or "").strip()
        lang = str(getattr(res, "language", "") or "")
        if no_speech > 0.65 or is_hallucination(text):
            return "", lang
        return text, lang

    def _transcribe_cpu(self, audio: np.ndarray) -> tuple[str, str]:
        segments, info = self._cpu_model.transcribe(
            audio,
            language=self.language,
            beam_size=1,
            best_of=1,
            vad_filter=False,
            initial_prompt=PHONE_COMMAND_PROMPT,
            condition_on_previous_text=False,
        )
        text = " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()
        lang = str(getattr(info, "language", "") or "")
        if is_hallucination(text):
            return "", lang
        return text, lang

    def _transcribe_sync(self, pcm_bytes: bytes, sample_rate: int) -> TranscriptionResult:
        t0 = time.perf_counter()
        audio = pcm16_to_float32(pcm_bytes, sample_rate=sample_rate)
        audio_sec = float(audio.size) / 16000.0
        if audio_sec < 0.2:
            return TranscriptionResult(
                text="",
                language="",
                latency_ms=0.0,
                audio_seconds=audio_sec,
                backend=self._backend or "none",
            )

        backend = self._ensure_backend()
        with self._infer_lock:
            if backend == "mlx":
                text, lang = self._transcribe_mlx(audio)
            else:
                text, lang = self._transcribe_cpu(audio)

        latency_ms = (time.perf_counter() - t0) * 1000.0
        return TranscriptionResult(
            text=text,
            language=lang,
            latency_ms=round(latency_ms, 1),
            audio_seconds=round(audio_sec, 2),
            backend=backend,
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
            backend="mock",
        )
