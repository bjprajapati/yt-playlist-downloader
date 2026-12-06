from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import threading
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, field_validator
import yt_dlp


BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = BASE_DIR / ".local_data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
HISTORY_FILE = DATA_DIR / "history.json"
SETTINGS_FILE = DATA_DIR / "settings.json"

DEFAULT_OUTPUT_DIR = Path.home() / "Downloads" / "YouTubeDownloader"

AUDIO_FORMATS = {"mp3", "m4a", "flac", "wav", "opus"}
VIDEO_FORMATS = {"mp4", "mkv", "webm"}
VALID_AUDIO_BITRATES = {"128", "192", "256", "320", "best"}
VALID_VIDEO_HEIGHTS = {"360", "480", "720", "1080", "1440", "2160", "best"}
FILENAME_TEMPLATES = {
    "index_title": "%(playlist_index&{:02d} - |)s%(title)s.%(ext)s",
    "title_only": "%(title)s.%(ext)s",
    "channel_title": "%(uploader|Channel)s - %(title)s.%(ext)s",
}
YOUTUBE_URL_RE = re.compile(
    r"^https?://(www\.|m\.|music\.)?(youtube\.com|youtu\.be)/.+", re.IGNORECASE
)

app = FastAPI(title="YouTube Playlist Downloader Studio", version="2.0.0")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

jobs_lock = threading.Lock()
jobs: dict[str, dict[str, Any]] = {}
cancel_events: dict[str, threading.Event] = {}


class DownloadCancelled(Exception):
    """Raised inside yt-dlp progress hook when user cancels a job."""


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def get_default_settings() -> dict[str, Any]:
    saved = load_json(SETTINGS_FILE, {})
    defaults = {
        "output_dir": str(DEFAULT_OUTPUT_DIR),
        "organize_subfolders": True,
        "use_archive": True,
        "embed_thumbnail": True,
        "embed_metadata": True,
        "download_subtitles": False,
        "subtitle_lang": "en",
        "filename_template": "index_title",
        "create_zip": False,
    }
    defaults.update({k: v for k, v in saved.items() if k in defaults})
    return defaults


def append_history(entry: dict[str, Any]) -> None:
    history = load_json(HISTORY_FILE, [])
    history.insert(0, entry)
    save_json(HISTORY_FILE, history[:100])


def sanitize_filename(name: str, fallback: str = "download") -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]+', "_", name).strip(" .")
    return cleaned[:100] or fallback


class InspectRequest(BaseModel):
    url: str

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        url = value.strip()
        if not YOUTUBE_URL_RE.match(url):
            raise ValueError("Please enter a valid YouTube video or playlist URL.")
        return url


class DownloadRequest(BaseModel):
    url: str
    mode: str = "audio"  # audio | video
    format: str = "mp3"
    quality: str = "192"
    selected_indices: list[int] | None = None
    start: int | None = None
    end: int | None = None
    output_dir: str | None = None
    organize_subfolders: bool = True
    use_archive: bool = True
    embed_thumbnail: bool = True
    embed_metadata: bool = True
    download_subtitles: bool = False
    subtitle_lang: str = "en"
    filename_template: str = "index_title"
    create_zip: bool = False

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        url = value.strip()
        if not YOUTUBE_URL_RE.match(url):
            raise ValueError("Please enter a valid YouTube video or playlist URL.")
        return url


class SettingsUpdate(BaseModel):
    output_dir: str | None = None
    organize_subfolders: bool | None = None
    use_archive: bool | None = None
    embed_thumbnail: bool | None = None
    embed_metadata: bool | None = None
    download_subtitles: bool | None = None
    subtitle_lang: str | None = None
    filename_template: str | None = None
    create_zip: bool | None = None


class OpenFolderRequest(BaseModel):
    path: str


def update_job(job_id: str, **fields: Any) -> None:
    with jobs_lock:
        if job_id in jobs:
            jobs[job_id].update(fields)
            jobs[job_id]["updated_at"] = time.time()


def build_playlist_items_spec(
    selected_indices: list[int] | None,
    start: int | None,
    end: int | None,
) -> str | None:
    if selected_indices:
        clean = sorted({int(i) for i in selected_indices if int(i) >= 1})
        if clean:
            return ",".join(str(i) for i in clean)
    if start is not None or end is not None:
        s = start or 1
        e = end or ""
        return f"{s}-{e}"
    return None


def run_download_job(job_id: str, req: DownloadRequest) -> None:
    cancel_evt = cancel_events[job_id]
    if shutil.which("ffmpeg") is None:
        update_job(
            job_id,
            status="failed",
            error="FFmpeg was not found on your PATH. Install FFmpeg and restart the app.",
        )
        return

    base_out = Path(req.output_dir).expanduser() if req.output_dir else DEFAULT_OUTPUT_DIR
    try:
        base_out.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        update_job(job_id, status="failed", error=f"Cannot create output folder: {exc}")
        return

    tpl_file = FILENAME_TEMPLATES.get(req.filename_template, FILENAME_TEMPLATES["index_title"])
    if req.organize_subfolders:
        outtmpl = str(base_out / "%(playlist_title|Single Videos)s" / tpl_file)
    else:
        outtmpl = str(base_out / tpl_file)

    item_state = {"completed": 0, "total": len(req.selected_indices) if req.selected_indices else 1}
    downloaded_files: list[Path] = []

    def progress_hook(d: dict[str, Any]) -> None:
        if cancel_evt.is_set():
            raise DownloadCancelled("Cancelled by user.")

        status = d.get("status")
        info = d.get("info_dict") or {}
        title = info.get("title") or Path(d.get("filename", "")).stem or "Media"
        n_entries = info.get("n_entries")
        if n_entries and not req.selected_indices:
            item_state["total"] = max(1, int(n_entries))

        if status == "downloading":
            total_bytes = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            item_pct = (downloaded / total_bytes) if total_bytes else 0.0
            overall = ((item_state["completed"] + item_pct) / max(1, item_state["total"])) * 95.0
            speed = (d.get("_speed_str") or "").strip()
            eta = (d.get("_eta_str") or "").strip()
            update_job(
                job_id,
                status="downloading",
                progress=min(95.0, round(overall, 1)),
                current_title=title,
                speed=speed,
                eta=eta,
                completed_items=item_state["completed"],
                total_items=item_state["total"],
                message=f"Downloading ({item_state['completed'] + 1}/{item_state['total']}): {title}",
            )
        elif status == "finished":
            item_state["completed"] += 1
            overall = (item_state["completed"] / max(1, item_state["total"])) * 96.0
            update_job(
                job_id,
                status="processing",
                progress=min(96.0, round(overall, 1)),
                current_title=title,
                speed="",
                eta="",
                completed_items=item_state["completed"],
                total_items=item_state["total"],
                message=f"Processing with FFmpeg: {title}",
            )

    def postprocessor_hook(d: dict[str, Any]) -> None:
        if cancel_evt.is_set():
            raise DownloadCancelled("Cancelled by user.")
        if d.get("status") == "finished":
            fp = (d.get("info_dict") or {}).get("filepath")
            if fp:
                p = Path(fp)
                if p.exists() and p not in downloaded_files:
                    downloaded_files.append(p)

    opts: dict[str, Any] = {
        "outtmpl": outtmpl,
        "ignoreerrors": True,
        "nooverwrites": True,
        "continuedl": True,
        "windowsfilenames": True,
        "retries": 5,
        "fragment_retries": 5,
        "quiet": True,
        "no_warnings": True,
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [postprocessor_hook],
    }

    if req.use_archive:
        opts["download_archive"] = str(base_out / "downloaded.txt")

    items_spec = build_playlist_items_spec(req.selected_indices, req.start, req.end)
    if items_spec:
        opts["playlist_items"] = items_spec

    postprocessors: list[dict[str, Any]] = []

    if req.mode == "audio":
        opts["format"] = "bestaudio/best"
        quality_val = "0" if req.quality == "best" else req.quality
        postprocessors.append(
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": req.format,
                "preferredquality": quality_val,
            }
        )
        if req.embed_metadata:
            postprocessors.append({"key": "FFmpegMetadata", "add_metadata": True})
        if req.embed_thumbnail and req.format in {"mp3", "m4a", "flac", "opus"}:
            opts["writethumbnail"] = True
            postprocessors.append({"key": "EmbedThumbnail"})
    else:
        q = req.quality
        if q == "best":
            fmt_sel = "bestvideo+bestaudio/best"
        else:
            fmt_sel = (
                f"bestvideo[height<={q}]+bestaudio/"
                f"best[height<={q}]/best"
            )
        opts["format"] = fmt_sel
        opts["merge_output_format"] = req.format
        if req.embed_metadata:
            postprocessors.append({"key": "FFmpegMetadata", "add_metadata": True})
        if req.embed_thumbnail and req.format in {"mp4", "mkv"}:
            opts["writethumbnail"] = True
            postprocessors.append({"key": "EmbedThumbnail"})

    if req.download_subtitles:
        opts["writesubtitles"] = True
        opts["writeautomaticsub"] = True
        opts["subtitleslangs"] = [req.subtitle_lang or "en"]
        opts["subtitlesformat"] = "srt/best"
        if req.mode == "video":
            postprocessors.append({"key": "FFmpegEmbedSubtitle"})

    if postprocessors:
        opts["postprocessors"] = postprocessors

    update_job(job_id, status="downloading", message="Fetching stream info...", output_dir=str(base_out.resolve()))

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(req.url, download=True)

        if cancel_evt.is_set():
            update_job(job_id, status="cancelled", message="Download cancelled.")
            return

        title = (info or {}).get("title") or "YouTube Download"
        if req.organize_subfolders and info and "entries" in info:
            save_folder = base_out / sanitize_filename(title, "Playlist")
            if not save_folder.exists():
                save_folder = base_out
        else:
            save_folder = base_out

        zip_path: Path | None = None
        if req.create_zip and downloaded_files:
            update_job(job_id, progress=98.0, message="Creating ZIP archive...")
            zip_path = base_out / f"{sanitize_filename(title)}_{req.format}.zip"
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for fpath in downloaded_files:
                    if fpath.exists():
                        zf.write(fpath, arcname=fpath.name)

        count = len(downloaded_files) or item_state["completed"]
        done_msg = (
            f"Saved {count} file{'s' if count != 1 else ''} to {save_folder.resolve()}"
            if count > 0
            else "All selected items were already in downloaded.txt (skipped)."
        )

        update_job(
            job_id,
            status="completed",
            progress=100.0,
            speed="",
            eta="",
            title=title,
            file_count=count,
            save_folder=str(save_folder.resolve()),
            zip_path=str(zip_path.resolve()) if zip_path else None,
            message=done_msg,
        )

        append_history(
            {
                "id": job_id,
                "title": title,
                "url": req.url,
                "format": req.format.upper(),
                "quality": req.quality,
                "file_count": count,
                "save_folder": str(save_folder.resolve()),
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M"),
            }
        )
    except DownloadCancelled:
        update_job(job_id, status="cancelled", speed="", eta="", message="Download cancelled.")
    except Exception as exc:
        update_job(job_id, status="failed", speed="", eta="", error=str(exc), message="Download failed.")


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "ffmpeg": shutil.which("ffmpeg") is not None,
        "yt_dlp_version": getattr(yt_dlp.version, "__version__", "unknown"),
        "default_output_dir": str(DEFAULT_OUTPUT_DIR),
    }


@app.get("/api/settings")
def read_settings() -> dict[str, Any]:
    return get_default_settings()


@app.post("/api/settings")
def write_settings(payload: SettingsUpdate) -> dict[str, Any]:
    current = get_default_settings()
    updates = {k: v for k, v in payload.model_dump().items() if v is not None}
    current.update(updates)
    save_json(SETTINGS_FILE, current)
    return current


@app.get("/api/history")
def read_history() -> list[dict[str, Any]]:
    return load_json(HISTORY_FILE, [])


@app.delete("/api/history")
def clear_history() -> dict[str, str]:
    save_json(HISTORY_FILE, [])
    return {"status": "cleared"}


@app.post("/api/open-folder")
def open_folder(req: OpenFolderRequest) -> dict[str, str]:
    target = Path(req.path).expanduser()
    if not target.exists():
        raise HTTPException(status_code=404, detail="Folder does not exist yet.")
    system = platform.system()
    try:
        if system == "Darwin":
            subprocess.Popen(["open", str(target)])
        elif system == "Windows":
            os.startfile(str(target))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(target)])
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Could not open folder: {exc}")
    return {"status": "opened", "path": str(target)}


@app.post("/api/inspect")
def inspect_url(req: InspectRequest) -> dict[str, Any]:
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
        items = []
        total_duration = 0
        for idx, entry in enumerate(raw_entries, start=1):
            dur = entry.get("duration") or 0
            total_duration += int(dur) if isinstance(dur, (int, float)) else 0
            thumbs = entry.get("thumbnails") or []
            thumb_url = entry.get("thumbnail") or (thumbs[0].get("url") if thumbs else "")
            vid_id = entry.get("id") or ""
            if not thumb_url and vid_id:
                thumb_url = f"https://i.ytimg.com/vi/{vid_id}/mqdefault.jpg"
            items.append(
                {
                    "index": idx,
                    "id": vid_id,
                    "title": entry.get("title") or f"Video {idx}",
                    "duration": entry.get("duration"),
                    "channel": entry.get("channel") or entry.get("uploader") or "",
                    "thumbnail": thumb_url,
                }
            )
        return {
            "is_playlist": True,
            "title": info.get("title") or "YouTube Playlist",
            "channel": info.get("channel") or info.get("uploader") or "",
            "total_count": len(items),
            "total_duration": total_duration,
            "items": items,
        }

    vid_id = info.get("id") or ""
    thumb_url = info.get("thumbnail") or (f"https://i.ytimg.com/vi/{vid_id}/mqdefault.jpg" if vid_id else "")
    dur = info.get("duration") or 0
    return {
        "is_playlist": False,
        "title": info.get("title") or "YouTube Video",
        "channel": info.get("channel") or info.get("uploader") or "",
        "total_count": 1,
        "total_duration": int(dur) if isinstance(dur, (int, float)) else 0,
        "items": [
            {
                "index": 1,
                "id": vid_id,
                "title": info.get("title") or "YouTube Video",
                "duration": info.get("duration"),
                "channel": info.get("channel") or info.get("uploader") or "",
                "thumbnail": thumb_url,
            }
        ],
    }


@app.post("/api/download")
def start_download(req: DownloadRequest) -> dict[str, Any]:
    req.mode = req.mode.strip().lower()
    req.format = req.format.strip().lower()
    req.quality = req.quality.strip().lower().rstrip("p")

    if req.mode == "audio":
        if req.format not in AUDIO_FORMATS:
            raise HTTPException(status_code=422, detail=f"Unsupported audio format '{req.format}'.")
        if req.quality not in VALID_AUDIO_BITRATES:
            raise HTTPException(status_code=422, detail=f"Unsupported audio quality '{req.quality}'.")
    elif req.mode == "video":
        if req.format not in VIDEO_FORMATS:
            raise HTTPException(status_code=422, detail=f"Unsupported video format '{req.format}'.")
        if req.quality not in VALID_VIDEO_HEIGHTS:
            raise HTTPException(status_code=422, detail=f"Unsupported video resolution '{req.quality}'.")
    else:
        raise HTTPException(status_code=422, detail="Mode must be 'audio' or 'video'.")

    job_id = uuid.uuid4().hex[:10]
    now = time.time()
    cancel_events[job_id] = threading.Event()
    with jobs_lock:
        jobs[job_id] = {
            "id": job_id,
            "url": req.url,
            "title": "Preparing...",
            "format": req.format.upper(),
            "quality": req.quality,
            "status": "queued",
            "progress": 0.0,
            "message": "Queued...",
            "current_title": "",
            "speed": "",
            "eta": "",
            "completed_items": 0,
            "total_items": len(req.selected_indices) if req.selected_indices else 1,
            "file_count": 0,
            "save_folder": req.output_dir or str(DEFAULT_OUTPUT_DIR),
            "zip_path": None,
            "error": None,
            "created_at": now,
            "updated_at": now,
        }

    thread = threading.Thread(target=run_download_job, args=(job_id, req), daemon=True)
    thread.start()
    return {"job_id": job_id}


@app.get("/api/jobs")
def list_jobs() -> list[dict[str, Any]]:
    with jobs_lock:
        ordered = sorted(jobs.values(), key=lambda j: j["created_at"], reverse=True)
        return [
            {
                **j,
                "zip_url": f"/api/jobs/{j['id']}/zip" if j.get("zip_path") else None,
            }
            for j in ordered[:25]
        ]


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict[str, str]:
    evt = cancel_events.get(job_id)
    if not evt:
        raise HTTPException(status_code=404, detail="Job not found.")
    evt.set()
    update_job(job_id, message="Cancelling...")
    return {"status": "cancelling"}


@app.get("/api/jobs/{job_id}/zip")
def download_job_zip(job_id: str) -> FileResponse:
    with jobs_lock:
        job = jobs.get(job_id)
        if not job or not job.get("zip_path"):
            raise HTTPException(status_code=404, detail="ZIP archive not available.")
        zip_path = Path(job["zip_path"])
    if not zip_path.exists():
        raise HTTPException(status_code=404, detail="ZIP archive not found on disk.")
    return FileResponse(path=str(zip_path), filename=zip_path.name, media_type="application/zip")
