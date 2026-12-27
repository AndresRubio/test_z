#!/usr/bin/env bash
# Lint and tests, the same command CI runs. Offline, no Ollama needed.
set -euo pipefail
cd "$(dirname "$0")/.."

uv run --locked ruff check app tests evals
uv run --locked pytest
