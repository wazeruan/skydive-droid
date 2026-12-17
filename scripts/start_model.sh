#!/usr/bin/env bash
set -euo pipefail
# Start local Sico-GUI-4B (or pass --size 9b for Sico-GUI-9B) on Apple Silicon Metal
uv run skydive-droid start-model "$@"
