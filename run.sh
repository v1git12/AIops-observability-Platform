#!/usr/bin/env bash
# Start the app: ./run.sh  (PORT=9000 ./run.sh to change the port)
set -euo pipefail
cd "$(dirname "$0")"
[ -f .env ] || { cp .env.example .env; echo "Created .env from .env.example - add your OPENROUTER_API_KEY to enable live LLM mode."; }
exec ./.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port "${PORT:-8000}" "$@"
