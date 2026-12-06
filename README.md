# YT Playlist Studio (Local Downloader)

A local web app for downloading YouTube videos and playlists as **MP3, M4A, FLAC, WAV, OPUS** audio or **MP4, MKV, WEBM** video (up to 4K), built with **FastAPI**, **yt-dlp**, and **FFmpeg**.

## Key Features

- **Playlist Preview & Per-Track Selection:** Inspect any playlist with thumbnails and durations, filter tracks by keyword, and check/uncheck individual videos before downloading.
- **Audio & Video Formats:** MP3, M4A, FLAC, WAV, OPUS (128–320 kbps / Lossless) and MP4, MKV, WEBM (360p up to 2160p 4K / Best).
- **Direct Local Saving:** Saves straight to your chosen folder (defaults to `~/Downloads/YouTubeDownloader`), organized into playlist subfolders with an **Open Folder** button.
- **Smart Resume & Archive:** Tracks completed video IDs in `downloaded.txt` so re-running a playlist skips already-downloaded items.
- **Extras:** Embed cover art thumbnails, embed ID3/media metadata, download subtitles, choose filename templates, optionally package a ZIP, and export tracklists to **CSV** or **JSON**.
- **Queue, Cancel & History:** Track live progress, speed, and ETA across jobs, cancel running downloads anytime, and browse past downloads in the History tab.
- **Dark & Light Theme:** Toggleable UI saved in your browser.

## Quick Start (Local)

### Prerequisites
1. **Python 3.10+**
2. **FFmpeg** on your `PATH`:
   - **Windows:** `winget install Gyan.FFmpeg`
   - **macOS:** `brew install ffmpeg`
   - **Ubuntu/Debian:** `sudo apt install ffmpeg`

### Run with One Command

- **Windows:** Double-click `start.bat`
- **macOS / Linux:**
  ```bash
  chmod +x start.sh
  ./start.sh
  ```

Then open **http://localhost:8000** in your browser.

### Or Run with Docker Locally

```bash
docker build -t yt-playlist-studio .
docker run -p 8000:8000 -v "$HOME/Downloads/YouTubeDownloader:/root/Downloads/YouTubeDownloader" yt-playlist-studio
```

> Only download content you have permission to save and respect YouTube's Terms of Service.
