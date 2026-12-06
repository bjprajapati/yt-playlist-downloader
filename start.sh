#!/usr/bin/env bash
set -euo pipefail

if [ ! -d ".venv" ]; then
  python3 -m venv .venv
fi

source .venv/bin/activate
pip install -q -r requirements.txt

echo "Starting YT Playlist Studio at http://localhost:8000"
uvicorn app:app --host 127.0.0.1 --port 8000
