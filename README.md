# YouTube Playlist Downloader (MP3 / MP4)

Web app for downloading YouTube videos and playlists as MP3 audio or MP4 video, built with **FastAPI**, **yt-dlp**, and **FFmpeg**.

## Features

- Preview playlist or video tracks before downloading
- Convert to **MP3** (128 / 192 / 256 / 320 kbps) or **MP4** (360p / 480p / 720p / 1080p / Best)
- Optional playlist item range (`Start #` to `End #`)
- Automatic ZIP packaging for multi-item playlists and temporary file cleanup
- Ready for Docker deployment (Render, Railway, Fly.io, or any VPS)

## Run Locally

Requirements: Python 3.10+ and FFmpeg installed on your `PATH`.

```bash
pip install -r requirements.txt
uvicorn app:app --reload --port 8000
```

Open `http://localhost:8000` in your browser.

## Deploy Publicly (Docker)

- **Render**: Create a new Web Service, connect this GitHub repo, select Docker, and deploy.
- **Railway**: Create a new project from this GitHub repo (detects `Dockerfile` automatically).
- **Fly.io**: Run `fly launch` in the project directory.

### Environment Variables

- `PORT` (default `8000`): HTTP server port
- `MAX_PLAYLIST_ITEMS` (default `50`): Maximum items allowed per playlist download
- `JOB_TTL_MINUTES` (default `30`): Minutes before completed temporary files are deleted

> Only download content you have permission to save and respect YouTube's Terms of Service.
