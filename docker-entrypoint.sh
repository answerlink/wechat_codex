#!/bin/sh
set -eu

python /app/configure_codex.py

exec python -m uvicorn app:app --host "${HOST:-0.0.0.0}" --port 8000
