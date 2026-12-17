"""Async OpenAI-compatible VLM client for local llama-server (Sico-GUI-4B/9B) + optional fallback."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from skydive_droid.sico_prompt import SicoAction, build_sico_messages, parse_sico_response

DEFAULT_LOCAL_MODEL_URL = "http://127.0.0.1:8081/v1/chat/completions"
DEFAULT_MODEL_NAME = "Sico-GUI-4B"


@dataclass(frozen=True, slots=True)
class InferenceOutput:
    action: SicoAction
    raw_text: str
    latency_ms: float
    backend: str  # "local" | "fallback" | "mock"
    prompt_tokens: int = 0
    completion_tokens: int = 0


class ModelClientProtocol(Protocol):
    async def predict(
        self,
        *,
        goal: str,
        screenshot_b64: str,
        screen_width: int,
        screen_height: int,
        step_history: list[str],
        ax_summary: str = "",
        image_format: str = "jpeg",
    ) -> InferenceOutput: ...

    async def health(self) -> dict[str, Any]: ...

    async def aclose(self) -> None: ...


class SicoModelClient:
    """Queries local Apple Silicon llama-server (Sico-GUI-4B/9B) with optional cloud fallback."""

    def __init__(
        self,
        *,
        local_url: str = DEFAULT_LOCAL_MODEL_URL,
        model_name: str = DEFAULT_MODEL_NAME,
        fallback_url: str = "",
        fallback_api_key: str = "",
        fallback_model: str = "",
        max_tokens: int = 160,
        temperature: float = 0.0,
        timeout: float = 45.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.local_url = local_url.strip()
        self.model_name = model_name.strip() or DEFAULT_MODEL_NAME
        self.fallback_url = fallback_url.strip()
        self.fallback_api_key = fallback_api_key.strip()
        self.fallback_model = fallback_model.strip()
        self.max_tokens = max_tokens
        self.temperature = temperature
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=5.0),
            limits=httpx.Limits(max_keepalive_connections=4, max_connections=8),
            transport=transport,
        )

    async def _call_endpoint(
        self,
        *,
        url: str,
        model: str,
        messages: list[dict[str, Any]],
        api_key: str = "",
        cache_prompt: bool = False,
    ) -> tuple[str, int, int, float]:
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stop": ["</tool_call>"],
        }
        if cache_prompt:
            payload["cache_prompt"] = True
        t0 = time.perf_counter()
        resp = await self._client.post(url, json=payload, headers=headers)
        latency_ms = (time.perf_counter() - t0) * 1000.0
        if resp.status_code >= 400:
            raise RuntimeError(f"Model endpoint error {resp.status_code}: {resp.text[:400]}")
        data = resp.json()
        choices = data.get("choices") or []
        content = ""
        if choices:
            msg = choices[0].get("message") or {}
            content = str(msg.get("content") or "")
        if "<tool_call>" in content and "</tool_call>" not in content:
            content += "</tool_call>"
        usage = data.get("usage") or {}
        return (
            content,
            int(usage.get("prompt_tokens", 0) or 0),
            int(usage.get("completion_tokens", 0) or 0),
            latency_ms,
        )

    async def predict(
        self,
        *,
        goal: str,
        screenshot_b64: str,
        screen_width: int,
        screen_height: int,
        step_history: list[str],
        ax_summary: str = "",
        image_format: str = "jpeg",
    ) -> InferenceOutput:
        messages = build_sico_messages(
            goal=goal,
            screenshot_b64=screenshot_b64,
            step_history=step_history,
            image_format=image_format,
            ax_summary=ax_summary,
        )
        backend = "local"
        try:
            raw_text, p_tok, c_tok, latency_ms = await self._call_endpoint(
                url=self.local_url,
                model=self.model_name,
                messages=messages,
                cache_prompt=True,
            )
        except Exception as local_err:
            if not (self.fallback_url and self.fallback_model):
                raise RuntimeError(
                    f"Local Sico model unavailable at {self.local_url}: {local_err}"
                ) from local_err
            backend = "fallback"
            raw_text, p_tok, c_tok, latency_ms = await self._call_endpoint(
                url=self.fallback_url,
                model=self.fallback_model,
                messages=messages,
                api_key=self.fallback_api_key,
            )

        action = parse_sico_response(
            raw_text,
            screen_width=screen_width,
            screen_height=screen_height,
        )
        return InferenceOutput(
            action=action,
            raw_text=raw_text,
            latency_ms=latency_ms,
            backend=backend,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
        )

    async def health(self) -> dict[str, Any]:
        # Derive llama-server /health URL from /v1/chat/completions
        health_url = self.local_url.replace("/v1/chat/completions", "/health")
        try:
            resp = await self._client.get(health_url, timeout=2.0)
            return {
                "local_url": self.local_url,
                "local_ok": resp.status_code < 400,
                "local_status": resp.status_code,
                "fallback_configured": bool(self.fallback_url and self.fallback_model),
            }
        except Exception as exc:
            return {
                "local_url": self.local_url,
                "local_ok": False,
                "error": str(exc),
                "fallback_configured": bool(self.fallback_url and self.fallback_model),
            }

    async def aclose(self) -> None:
        await self._client.aclose()


class MockSicoClient:
    """Deterministic mock Sico-GUI client for unit & WebSocket integration tests."""

    def __init__(self, responses: list[str] | None = None) -> None:
        self.responses = list(
            responses
            or [
                '<think>Click search bar.</think><summary>Tap search box.</summary>'
                '<tool_call>{"action_type":"click","coordinate":[500,120]}</tool_call>',
                '<think>Done.</think><summary>Task finished.</summary>'
                '<tool_call>{"action_type":"status","goal_status":"complete"}</tool_call>',
            ]
        )
        self._idx = 0

    async def predict(
        self,
        *,
        goal: str,
        screenshot_b64: str,
        screen_width: int,
        screen_height: int,
        step_history: list[str],
        ax_summary: str = "",
        image_format: str = "jpeg",
    ) -> InferenceOutput:
        raw = self.responses[min(self._idx, len(self.responses) - 1)]
        self._idx += 1
        action = parse_sico_response(raw, screen_width=screen_width, screen_height=screen_height)
        return InferenceOutput(
            action=action,
            raw_text=raw,
            latency_ms=12.0,
            backend="mock",
            prompt_tokens=256,
            completion_tokens=24,
        )

    async def health(self) -> dict[str, Any]:
        return {"local_ok": True, "backend": "mock"}

    async def aclose(self) -> None:
        pass
