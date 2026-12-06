from __future__ import annotations

import os
import re
import shutil
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, field_validator
import yt_dlp


BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
JOBS_ROOT = Path(tempfile.gettempdir()) / "yt_playlist_downloader_jobs"
JOBS_ROOT.mkdir(parents=True, exist_ok=True)

MAX_PLAYLIST_ITEMS = int(os.getenv("MAX_PLAYLIST_ITEMS", "50"))
JOB_TTL_SECONDS = int(os.getenv("JOB_TTL_MINUTES", "30")) * 60

VALID_AUDIO_BITRATES = {"128", "192", "256", "320"}
VALID_VIDEO_HEIGHTS = {"360", "480", "720", "1080", "best"}
YOUTUBE_URL_RE = re.compile(
    r"^https?://(www\.|m\.|music\.)?(youtube\.com|youtu\.be)/.+", re.IGNORECASE
)

app = FastAPI(title="YouTube Playlist Downloader", version="1.0.0")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

jobs_lock = threading.Lock()
jobs: dict[str, dict[str, Any]] = {}


class InspectRequest(BaseModel):
    url: str

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        url = value.strip()
        if not YOUTUBE_URL_RE.match(url):
            raise ValueError("Please provide a valid YouTube video or playlist URL.")
        return url


class DownloadRequest(BaseModel):
    url: str
    format: str = "mp3"
    quality: str = "192"
    start: int | None = None
    end: int | None = None

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        url = value.strip()
        if not YOUTUBE_URL_RE.match(url):
            raise ValueError("Please provide a valid YouTube video or playlist URL.")
        return url

    @field_validator("format")
    @classmethod
    def validate_format(cls, value: str) -> str:
        fmt = value.strip().lower()
        if fmt not in {"mp3", "mp4"}:
            raise ValueError("Format must be 'mp3' or 'mp4'.")
        return fmt


def sanitize_filename(name: str, fallback: str = "download") -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]+', "_", name).strip(" .")
    return (cleaned[:100] or fallback)


def cleanup_expired_jobs() -> None:
    """Remove job records and temporary files older than JOB_TTL_SECONDS."""
    now = time.time()
    expired: list[tuple[str, Path | None]] = []

    with jobs_lock:
        for job_id, job in list(jobs.items()):
            if now - job["updated_at"] > JOB_TTL_SECONDS and job["status"] in {
                "completed",
                "failed",
            }:
                expired.append((job_id, job.get("work_dir")))
                del jobs[job_id]

    for _, work_dir in expired:
        if work_dir and work_dir.exists():
            shutil.rmtree(work_dir, ignore_errors=True)


def update_job(job_id: str, **fields: Any) -> None:
    with jobs_lock:
        if job_id in jobs:
            jobs[job_id].update(fields)
            jobs[job_id]["updated_at"] = time.time()


def run_download_job(job_id: str, req: DownloadRequest) -> None:
    work_dir = JOBS_ROOT / job_id
    media_dir = work_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    update_job(job_id, work_dir=work_dir, status="downloading", message="Starting download...")

    if shutil.which("ffmpeg") is None:
        update_job(job_id, status="failed", error="FFmpeg is not installed on the server.")
        return

    item_state = {"completed": 0, "total": 1}

    def progress_hook(d: dict[str, Any]) -> None:
        status = d.get("status")
        info = d.get("info_dict") or {}
        title = info.get("title") or Path(d.get("filename", "")).stem or "Media"
        total_entries = info.get("n_entries") or item_state["total"]
        item_state["total"] = max(1, int(total_entries))

        if status == "downloading":
            total_bytes = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            item_pct = (downloaded / total_bytes) if total_bytes else 0.0
            overall = ((item_state["completed"] + item_pct) / item_state["total"]) * 90.0
            update_job(
                job_id,
                progress=min(90, round(overall, 1)),
                current_title=title,
                completed_items=item_state["completed"],
                total_items=item_state["total"],
                message=f"Downloading: {title}",
            )
        elif status == "finished":
            item_state["completed"] += 1
            overall = (item_state["completed"] / item_state["total"]) * 92.0
            update_job(
                job_id,
                progress=min(92, round(overall, 1)),
                current_title=title,
                completed_items=item_state["completed"],
                total_items=item_state["total"],
                message=f"Converting: {title}",
            )

    opts: dict[str, Any] = {
        "outtmpl": str(media_dir / "%(playlist_index&{:02d} - |)s%(title)s.%(ext)s"),
        "ignoreerrors": True,
        "nooverwrites": True,
        "windowsfilenames": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 3,
        "fragment_retries": 3,
        "progress_hooks": [progress_hook],
    }

    start = req.start or 1
    end = req.end or (start + MAX_PLAYLIST_ITEMS - 1)
    if end - start + 1 > MAX_PLAYLIST_ITEMS:
        end = start + MAX_PLAYLIST_ITEMS - 1
    opts["playliststart"] = start
    opts["playlistend"] = end

    if req.format == "mp3":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": req.quality,
            },
            {"key": "FFmpegMetadata", "add_metadata": True},
        ]
    else:
        if req.quality == "best":
            fmt_sel = (
                "bestvideo[ext=mp4]+bestaudio[ext=m4a]/"
                "bestvideo+bestaudio/best[ext=mp4]/best"
            )
        else:
            fmt_sel = (
                f"bestvideo[height<={req.quality}][ext=mp4]+bestaudio[ext=m4a]/"
                f"bestvideo[height<={req.quality}]+bestaudio/"
                f"best[height<={req.quality}][ext=mp4]/best[height<={req.quality}]/best"
            )
        opts["format"] = fmt_sel
        opts["merge_output_format"] = "mp4"
        opts["postprocessors"] = [{"key": "FFmpegMetadata", "add_metadata": True}]

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(req.url, download=True)

        ext = f".{req.format}"
        files = sorted(p for p in media_dir.glob(f"*{ext}") if p.is_file())
        if not files:
            update_job(
                job_id,
                status="failed",
                error="No downloadable media files were produced. Check if the video/playlist is public.",
            )
            return

        playlist_title = sanitize_filename(
            (info or {}).get("title") or "youtube_download"
        )

        if len(files) == 1:
            output_file = files[0]
            download_name = output_file.name
        else:
            update_job(job_id, progress=95, message="Packaging playlist ZIP...")
            output_file = work_dir / f"{playlist_title}_{req.format}.zip"
            with zipfile.ZipFile(output_file, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for file_path in files:
                    zf.write(file_path, arcname=file_path.name)
            download_name = output_file.name

        update_job(
            job_id,
            status="completed",
            progress=100,
            message=f"Ready! {len(files)} file{'s' if len(files) != 1 else ''} processed.",
            file_path=output_file,
            download_name=download_name,
            file_count=len(files),
        )
    except Exception as exc:
        update_job(job_id, status="failed", error=str(exc))


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "ffmpeg": shutil.which("ffmpeg") is not None}


@app.post("/api/inspect")
def inspect_url(req: InspectRequest) -> dict[str, Any]:
    cleanup_expired_jobs()
    opts = {
        "extract_flat": "in_playlist",
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(req.url, download=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Could not inspect URL: {exc}")

    if not info:
        raise HTTPException(status_code=404, detail="No metadata found for this URL.")

    if "entries" in info:
        raw_entries = [e for e in info["entries"] if e]
        items = [
            {
                "index": idx,
                "title": entry.get("title") or f"Video {idx}",
                "duration": entry.get("duration"),
                "channel": entry.get("channel") or entry.get("uploader") or "",
            }
            for idx, entry in enumerate(raw_entries[:MAX_PLAYLIST_ITEMS], start=1)
        ]
        return {
            "is_playlist": True,
            "title": info.get("title") or "YouTube Playlist",
            "channel": info.get("channel") or info.get("uploader") or "",
            "total_count": len(raw_entries),
            "max_items": MAX_PLAYLIST_ITEMS,
            "items": items,
        }

    return {
        "is_playlist": False,
        "title": info.get("title") or "YouTube Video",
        "channel": info.get("channel") or info.get("uploader") or "",
        "total_count": 1,
        "max_items": MAX_PLAYLIST_ITEMS,
        "items": [
            {
                "index": 1,
                "title": info.get("title") or "YouTube Video",
                "duration": info.get("duration"),
                "channel": info.get("channel") or info.get("uploader") or "",
            }
        ],
    }


@app.post("/api/download")
def start_download(req: DownloadRequest) -> dict[str, Any]:
    cleanup_expired_jobs()

    valid = VALID_AUDIO_BITRATES if req.format == "mp3" else VALID_VIDEO_HEIGHTS
    quality = req.quality.strip().lower().rstrip("p")
    if quality not in valid:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid quality '{req.quality}' for {req.format}. Choose from {sorted(valid)}.",
        )
    req.quality = quality

    if req.start is not None and req.start < 1:
        raise HTTPException(status_code=422, detail="Start index must be >= 1.")
    if req.start is not None and req.end is not None and req.end < req.start:
        raise HTTPException(status_code=422, detail="End index must be >= start index.")

    job_id = uuid.uuid4().hex[:12]
    now = time.time()
    with jobs_lock:
        jobs[job_id] = {
            "id": job_id,
            "status": "queued",
            "progress": 0,
            "message": "Queued...",
            "current_title": "",
            "completed_items": 0,
            "total_items": 1,
            "file_count": 0,
            "download_name": None,
            "file_path": None,
            "work_dir": None,
            "error": None,
            "created_at": now,
            "updated_at": now,
        }

    thread = threading.Thread(target=run_download_job, args=(job_id, req), daemon=True)
    thread.start()
    return {"job_id": job_id}


@app.get("/api/jobs/{job_id}")
def get_job_status(job_id: str) -> dict[str, Any]:
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found or expired.")
        return {
            "id": job["id"],
            "status": job["status"],
            "progress": job["progress"],
            "message": job["message"],
            "current_title": job["current_title"],
            "completed_items": job["completed_items"],
            "total_items": job["total_items"],
            "file_count": job["file_count"],
            "download_url": (
                f"/api/jobs/{job_id}/file" if job["status"] == "completed" else None
            ),
            "download_name": job["download_name"],
            "error": job["error"],
        }


@app.get("/api/jobs/{job_id}/file")
def download_job_file(job_id: str) -> FileResponse:
    with jobs_lock:
        job = jobs.get(job_id)
        if not job or job["status"] != "completed" or not job["file_path"]:
            raise HTTPException(status_code=404, detail="Download not ready or expired.")
        file_path = Path(job["file_path"])
        download_name = job["download_name"] or file_path.name

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File has expired.")

    return FileResponse(
        path=str(file_path),
        filename=download_name,
        media_type="application/octet-stream",
    )
