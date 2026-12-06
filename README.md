# YT Playlist Studio v3.0 (Local Media Downloader)

A full-featured local web app for downloading videos and playlists from **YouTube, SoundCloud, Vimeo, Bandcamp, and 1,000+ `yt-dlp` sites** as **MP3, M4A, FLAC, WAV, OPUS** audio or **MP4, MKV, WEBM** video (up to 4K), built with **FastAPI**, **yt-dlp**, and **FFmpeg**.

## Key Features (v3.0)

- **Multi-Site & Batch Downloads:** Paste a single playlist/video URL or multiple URLs (one per line) to queue them all at once.
- **Reusable Presets:** One-click built-in presets (*Music MP3 320k*, *Lossless FLAC*, *1080p Sponsor-Free*, *4K Archival MKV*, *Podcast / Album Split*) plus custom saved presets.
- **SponsorBlock & Chapter Splitting:** Automatically remove sponsors, intros, and outros via `yt-dlp`'s SponsorBlock integration, or split long album/podcast videos into individual tracks by YouTube chapters.
- **Clip Trimming & Exact Format Picker:** Download specific time ranges (e.g., `00:30`–`03:45`) or inspect raw streams to pick an exact `yt-dlp` format ID.
- **Playlist Preview & Per-Track Selection:** Inspect playlists with thumbnails and durations, filter tracks by keyword, pick specific items, and export tracklists to **CSV** or **JSON**.
- **Watchlist Auto-Sync:** Subscribe to favorite playlists or channels with optional regex title filters and periodic auto-sync (uses `downloaded.txt` so only new uploads are fetched).
- **Built-in Local Media Player (Library Tab):** Browse your local download folder, play downloaded MP3/MP4 files directly in the browser, open folders, or delete files.
- **Power Controls & Self-Updater:** Configurable max concurrent downloads (1–5), bandwidth speed limit (e.g., `2M`), concurrent fragment downloads, optional browser cookies (for your own private/unlisted playlists), desktop notifications, a **1-click Update `yt-dlp`** button, and a **1-click Browser Bookmarklet**.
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

> Only download content you have permission to save and respect the Terms of Service of each platform.
