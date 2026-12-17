"""CLI entry point for SkydiveDroid Mac M4 server, llama-server launcher, and ADB test runner."""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from rich.console import Console

from skydive_droid.adb_bridge import run_adb_loop
from skydive_droid.app import create_app
from skydive_droid.model_client import DEFAULT_LOCAL_MODEL_URL, DEFAULT_MODEL_NAME, SicoModelClient

console = Console()

EXTERNAL_MODELS_DIR = Path("/Volumes/Samsung/models")
HF_MODEL_PRESETS: dict[str, str] = {
    "4b": "bartowski/Sico-GUI-4B-GGUF:Q4_K_M",
    "4b-q8": "bartowski/Sico-GUI-4B-GGUF:Q8_0",
    "9b": "bartowski/Sico-GUI-9B-GGUF:Q4_K_M",
}


def _cmd_start_model(args: argparse.Namespace) -> int:
    binary = shutil.which("llama-server")
    if not binary:
        console.print("[red]llama-server not found.[/red] Install with: `brew install llama.cpp`")
        return 1

    env = os.environ.copy()
    if EXTERNAL_MODELS_DIR.parent.exists():
        cache_dir = EXTERNAL_MODELS_DIR / "llama-cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        env.setdefault("LLAMA_CACHE", str(cache_dir))

    local_gguf = EXTERNAL_MODELS_DIR / "sico-gui-4b" / "Sico-GUI-4B-Q4_K_M.gguf"
    local_mmproj = EXTERNAL_MODELS_DIR / "sico-gui-4b" / "mmproj-Sico-GUI-4B-f16.gguf"

    if not args.hf and args.size == "4b" and local_gguf.exists() and local_mmproj.exists():
        model_args = ["-m", str(local_gguf), "--mmproj", str(local_mmproj)]
    else:
        hf_repo = args.hf or HF_MODEL_PRESETS[args.size]
        model_args = ["-hf", hf_repo]

    cmd = [
        binary,
        *model_args,
        "--host",
        args.host,
        "--port",
        str(args.port),
        "-ngl",
        "99",
        "-np",
        "1",
        "-c",
        str(args.ctx),
        "--cache-reuse",
        "256",
        "--image-max-tokens",
        str(args.image_max_tokens),
        "--flash-attn",
        "on",
    ]
    console.print(f"[bold]Starting local Sico-GUI on Apple Silicon Metal:[/bold]\n  {' '.join(cmd)}")
    try:
        return subprocess.call(cmd, env=env)
    except KeyboardInterrupt:
        return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    load_dotenv()
    if args.whisper_lang:
        os.environ["SKYDIVE_WHISPER_LANG"] = args.whisper_lang
    if args.whisper_model == "turbo":
        turbo_dir = EXTERNAL_MODELS_DIR / "whisper-mlx" / "whisper-large-v3-turbo"
        os.environ["SKYDIVE_WHISPER_MLX_PATH"] = (
            str(turbo_dir) if turbo_dir.exists() else "mlx-community/whisper-large-v3-turbo"
        )
    elif args.whisper_model == "small.en":
        small_dir = EXTERNAL_MODELS_DIR / "whisper-mlx" / "whisper-small.en-mlx"
        os.environ["SKYDIVE_WHISPER_MLX_PATH"] = (
            str(small_dir) if small_dir.exists() else "mlx-community/whisper-small.en-mlx"
        )
    host = args.host or os.getenv("SICO_SERVER_HOST", "0.0.0.0")
    port = args.port or int(os.getenv("SICO_SERVER_PORT", "8765"))
    app = create_app(
        auth_token=args.auth_token,
        max_steps=args.max_steps,
        safety_enabled=not args.no_safety,
        warmup_stt=True,
    )
    console.print(f"[bold green]SkydiveDroid server listening on ws://{host}:{port}/ws/agent[/bold green]")
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


def _cmd_adb_run(args: argparse.Namespace) -> int:
    load_dotenv()
    client = SicoModelClient(
        local_url=args.model_url or os.getenv("SICO_MODEL_URL", DEFAULT_LOCAL_MODEL_URL),
        model_name=os.getenv("SICO_MODEL_NAME", DEFAULT_MODEL_NAME),
        fallback_url=os.getenv("SICO_FALLBACK_URL", ""),
        fallback_api_key=os.getenv("SICO_FALLBACK_API_KEY", ""),
        fallback_model=os.getenv("SICO_FALLBACK_MODEL", ""),
    )

    async def _run() -> int:
        try:
            return await run_adb_loop(
                goal=args.goal,
                model_client=client,
                serial=args.serial,
                max_steps=args.max_steps,
                execute=args.execute,
            )
        finally:
            await client.aclose()

    return asyncio.run(_run())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="skydive-droid",
        description="Skydive-style voice-controlled Android agent powered by Microsoft Sico-GUI on Mac M4",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_model = sub.add_parser("start-model", help="Launch local llama-server with Sico-GUI-4B or 9B GGUF")
    p_model.add_argument("--size", choices=list(HF_MODEL_PRESETS.keys()), default="4b")
    p_model.add_argument("--hf", default=None, help="Custom Hugging Face GGUF spec (repo:quant)")
    p_model.add_argument("--host", default="127.0.0.1")
    p_model.add_argument("--port", type=int, default=8081)
    p_model.add_argument("--ctx", type=int, default=4096)
    p_model.add_argument("--image-max-tokens", type=int, default=768)
    p_model.set_defaults(func=_cmd_start_model)

    p_serve = sub.add_parser("serve", help="Start FastAPI WebSocket server for the Android app")
    p_serve.add_argument("--host", default=None)
    p_serve.add_argument("--port", type=int, default=None)
    p_serve.add_argument("--auth-token", default=None)
    p_serve.add_argument("--max-steps", type=int, default=25)
    p_serve.add_argument("--no-safety", action="store_true", help="Disable sensitive-action confirmation gate")
    p_serve.add_argument(
        "--whisper-model",
        choices=["small.en", "turbo"],
        default="small.en",
        help="Local MLX Whisper model (small.en ~205ms English-only, turbo ~890ms)",
    )
    p_serve.add_argument("--whisper-lang", default="en", help="Whisper language (default: en)")
    p_serve.set_defaults(func=_cmd_serve)

    p_adb = sub.add_parser("adb-run", help="Test Sico-GUI against your S24+ via USB/Wireless ADB")
    p_adb.add_argument("--goal", required=True)
    p_adb.add_argument("--serial", default=None, help="ADB device serial (e.g. 192.168.1.50:5555)")
    p_adb.add_argument("--model-url", default=None)
    p_adb.add_argument("--max-steps", type=int, default=12)
    p_adb.add_argument("--execute", action="store_true", help="Execute real ADB taps/swipes (default dry-run)")
    p_adb.set_defaults(func=_cmd_adb_run)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
