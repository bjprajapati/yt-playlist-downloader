@echo off
if not exist .venv (
    python -m venv .venv
)
call .venv\Scripts\activate
pip install -q -r requirements.txt
echo Starting YT Playlist Studio at http://localhost:8000
start "" http://localhost:8000
uvicorn app:app --host 127.0.0.1 --port 8000
