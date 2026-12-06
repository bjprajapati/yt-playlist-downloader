from __future__ import annotations

import json
import mimetypes
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, field_validator
import yt_dlp
from yt_dlp.utils import download_range_func


BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = BASE_DIR / ".local_data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

HISTORY_FILE = DATA_DIR / "history.json"
SETTINGS_FILE = DATA_DIR / "settings.json"
WATCHLIST_FILE = DATA_DIR / "watchlist.json"
PRESETS_FILE = DATA_DIR / "presets.json"

DEFAULT_OUTPUT_DIR = Path.home() / "Downloads" / "YouTubeDownloader"

AUDIO_FORMATS = {"mp3", "m4a", "flac", "wav", "opus"}
VIDEO_FORMATS = {"mp4", "mkv", "webm"}
VALID_AUDIO_BITRATES = {"128", "192", "256", "320", "best"}
VALID_VIDEO_HEIGHTS = {"360", "480", "720", "1080", "1440", "2160", "best"}
VALID_BROWSERS = {"", "none", "chrome", "firefox", "edge", "brave", "safari", "opera", "vivaldi"}
VALID_SPONSORBLOCK = {"off", "remove_sponsor", "remove_all", "mark_chapters"}

MEDIA_AUDIO_EXTS = {".mp3", ".m4a", ".flac", ".wav", ".opus", ".ogg", ".aac"}
MEDIA_VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov"}
MEDIA_EXTS = MEDIA_AUDIO_EXTS | MEDIA_VIDEO_EXTS

FILENAME_TEMPLATES = {
    "index_title": "%(playlist_index&{:02d} - |)s%(title)s.%(ext)s",
    "title_only": "%(title)s.%(ext)s",
    "channel_title": "%(uploader|Channel)s - %(title)s.%(ext)s",
    "date_title": "%(upload_date>%Y-%m-%d|Unknown)s - %(title)s.%(ext)s",
}

URL_RE = re.compile(r"^https?://[^\s/$.?#].[^\s]*$", re.IGNORECASE)

DEFAULT_PRESETS: list[dict[str, Any]] = [
    {
        "id": "music_mp3_320",
        "name": "Music MP3 320k",
        "builtin": True,
        "mode": "audio",
        "format": "mp3",
        "quality": "320",
        "embed_metadata": True,
        "embed_thumbnail": True,
        "sponsorblock": "off",
        "split_chapters": False,
    },
    {
        "id": "lossless_flac",
        "name": "Lossless FLAC",
        "builtin": True,
        "mode": "audio",
        "format": "flac",
        "quality": "best",
        "embed_metadata": True,
        "embed_thumbnail": True,
        "sponsorblock": "off",
        "split_chapters": False,
    },
    {
        "id": "video_1080_clean",
        "name": "1080p Sponsor-Free",
        "builtin": True,
        "mode": "video",
        "format": "mp4",
        "quality": "1080",
        "embed_metadata": True,
        "embed_thumbnail": True,
        "sponsorblock": "remove_sponsor",
        "split_chapters": False,
    },
    {
        "id": "video_4k_archival",
        "name": "4K Archival MKV",
        "builtin": True,
        "mode": "video",
        "format": "mkv",
        "quality": "2160",
        "embed_metadata": True,
        "embed_thumbnail": True,
        "sponsorblock": "mark_chapters",
        "split_chapters": False,
    },
    {
        "id": "podcast_chapters",
        "name": "Podcast / Album Split",
        "builtin": True,
        "mode": "audio",
        "format": "mp3",
        "quality": "192",
        "embed_metadata": True,
        "embed_thumbnail": True,
        "sponsorblock": "remove_sponsor",
        "split_chapters": True,
    },
]

app = FastAPI(title="YT Playlist Studio", version="3.0.0")
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

jobs_lock = threading.Lock()
jobs: dict[str, dict[str, Any]] = {}
cancel_events: dict[str, threading.Event] = {}
job_requests: dict[str, dict[str, Any]] = {}
job_queue: queue.Queue[tuple[str, DownloadRequest]] = queue.Queue()
active_workers_sem = threading.Semaphore(2)
current_max_concurrent = 2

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
    defaults: dict[str, Any] = {
        "output_dir": str(DEFAULT_OUTPUT_DIR),
        "organize_subfolders": True,
        "use_archive": True,
        "embed_thumbnail": True,
        "embed_metadata": True,
        "download_subtitles": False,
        "subtitle_lang": "en",
        "filename_template": "index_title",
        "create_zip": False,
        "sponsorblock": "off",
        "split_chapters": False,
        "max_concurrent": 2,
        "rate_limit": "",
        "concurrent_fragments": 4,
        "cookies_from_browser": "none",
        "notifications_enabled": True,
    }
    defaults.update({k: v for k, v in saved.items() if k in defaults})
    return defaults


def append_history(entry: dict[str, Any]) -> None:
    history = load_json(HISTORY_FILE, [])
    history.insert(0, entry)
    save_json(HISTORY_FILE, history[:150])


def sanitize_filename(name: str, fallback: str = "download") -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]+', "_", name).strip(" .")
    return cleaned[:100] or fallback


def parse_timestamp(val: str | None) -> float | None:
    if not val:
        return None
    s = val.strip()
    if not s:
        return None
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return float(s)
    parts = s.split(":")
    if len(parts) not in (2, 3):
        raise ValueError(f"Invalid timestamp '{val}'. Use MM:SS or HH:MM:SS.")
    try:
        nums = [float(p) for p in parts]
    except ValueError as exc:
        raise ValueError(f"Invalid timestamp '{val}'.") from exc
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    return nums[0] * 3600 + nums[1] * 60 + nums[2]


def parse_rate_limit(val: str | None) -> int | None:
    if not val:
        return None
    s = val.strip().upper()
    if not s:
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KMG])?B?/S?$", s)
    if not m:
        m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KMG])?", s)
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2) or ""
    mult = {"": 1, "K": 1024, "M": 1024 * 1024, "G": 1024 * 1024 * 1024}[unit]
    return max(1024, int(num * mult))


def resolve_safe_media_path(rel_path: str) -> Path:
    settings = get_default_settings()
    base = Path(settings["output_dir"]).expanduser().resolve()
    candidate = (base / rel_path).resolve()
    if base != candidate and base not in candidate.parents:
        raise HTTPException(status_code=403, detail="Access denied outside output directory.")
    if not candidate.exists() or not candidate.is_file():
        raise HTTPException(status_code=404, detail="Media file not found.")
    return candidate


def _validate_url_str(value: str) -> str:
    url = value.strip()
    if not URL_RE.match(url):
        raise ValueError("Please enter a valid http:// or https:// media URL.")
    return url


class InspectRequest(BaseModel):
    url: str
    cookies_from_browser: str | None = None

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return _validate_url_str(value)


class DownloadRequest(BaseModel):
    url: str
    mode: str = "audio"  # audio | video
    format: str = "mp3"
    quality: str = "192"
    custom_format_id: str | None = None
    selected_indices: list[int] | None = None
    start: int | None = None
    end: int | None = None
    trim_start: str | None = None
    trim_end: str | None = None
    output_dir: str | None = None
    organize_subfolders: bool = True
    use_archive: bool = True
    embed_thumbnail: bool = True
    embed_metadata: bool = True
    download_subtitles: bool = False
    subtitle_lang: str = "en"
    filename_template: str = "index_title"
    create_zip: bool = False
    sponsorblock: str = "off"  # off | remove_sponsor | remove_all | mark_chapters
    split_chapters: bool = False
    rate_limit: str | None = None
    concurrent_fragments: int = 4
    cookies_from_browser: str | None = None
    title_filter: str | None = None

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return _validate_url_str(value)


class BatchDownloadRequest(BaseModel):
    urls: list[str]
    mode: str = "audio"
    format: str = "mp3"
    quality: str = "192"
    output_dir: str | None = None
    organize_subfolders: bool = True
    use_archive: bool = True
    embed_thumbnail: bool = True
    embed_metadata: bool = True
    download_subtitles: bool = False
    subtitle_lang: str = "en"
    filename_template: str = "index_title"
    create_zip: bool = False
    sponsorblock: str = "off"
    split_chapters: bool = False
    rate_limit: str | None = None
    concurrent_fragments: int = 4
    cookies_from_browser: str | None = None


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
    sponsorblock: str | None = None
    split_chapters: bool | None = None
    max_concurrent: int | None = None
    rate_limit: str | None = None
    concurrent_fragments: int | None = None
    cookies_from_browser: str | None = None
    notifications_enabled: bool | None = None


class OpenFolderRequest(BaseModel):
    path: str


class PresetCreate(BaseModel):
    name: str
    mode: str = "audio"
    format: str = "mp3"
    quality: str = "192"
    embed_metadata: bool = True
    embed_thumbnail: bool = True
    sponsorblock: str = "off"
    split_chapters: bool = False


class WatchlistCreate(BaseModel):
    name: str
    url: str
    mode: str = "audio"
    format: str = "mp3"
    quality: str = "192"
    title_filter: str = ""
    interval_minutes: int = 60
    enabled: bool = True

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return _validate_url_str(value)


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


def apply_cookies_opt(opts: dict[str, Any], browser: str | None) -> None:
    b = (browser or "").strip().lower()
    if b and b != "none" and b in VALID_BROWSERS:
        opts["cookiesfrombrowser"] = (b,)


def run_download_job(job_id: str, req: DownloadRequest) -> None:
    cancel_evt = cancel_events[job_id]
    if cancel_evt.is_set():
        update_job(job_id, status="cancelled", message="Download cancelled.")
        return

    if shutil.which("ffmpeg") is None:
        update_job(
            job_id,
            status="failed",
            error="FFmpeg was not found on your PATH. Install FFmpeg and restart the app.",
            message="FFmpeg missing.",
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
        "concurrent_fragment_downloads": max(1, min(16, int(req.concurrent_fragments or 4))),
        "quiet": True,
        "no_warnings": True,
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [postprocessor_hook],
    }

    apply_cookies_opt(opts, req.cookies_from_browser)

    rl = parse_rate_limit(req.rate_limit)
    if rl:
        opts["ratelimit"] = rl

    if req.title_filter:
        try:
            pattern = re.compile(req.title_filter, re.IGNORECASE)

            def match_filter(info: dict[str, Any], *, incomplete: bool = False) -> str | None:
                t = info.get("title") or ""
                if not pattern.search(t):
                    return f"Skipped (title did not match '{req.title_filter}')"
                return None

            opts["match_filter"] = match_filter
        except re.error:
            pass

    if req.use_archive:
        opts["download_archive"] = str(base_out / "downloaded.txt")

    items_spec = build_playlist_items_spec(req.selected_indices, req.start, req.end)
    if items_spec:
        opts["playlist_items"] = items_spec

    try:
        t_start = parse_timestamp(req.trim_start)
        t_end = parse_timestamp(req.trim_end)
        if t_start is not None or t_end is not None:
            s_val = t_start if t_start is not None else 0.0
            e_val = t_end if t_end is not None else float("inf")
            if e_val <= s_val:
                raise ValueError("Trim end time must be greater than start time.")
            opts["download_ranges"] = download_range_func(None, [(s_val, e_val)])
            opts["force_keyframes_at_cuts"] = True
    except ValueError as exc:
        update_job(job_id, status="failed", error=str(exc), message="Invalid trim range.")
        return

    postprocessors: list[dict[str, Any]] = []

    if req.custom_format_id:
        opts["format"] = req.custom_format_id
        if req.mode == "video":
            opts["merge_output_format"] = req.format
    elif req.mode == "audio":
        opts["format"] = "bestaudio/best"
        quality_val = "0" if req.quality == "best" else req.quality
        postprocessors.append(
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": req.format,
                "preferredquality": quality_val,
            }
        )
    else:
        q = req.quality
        if q == "best":
            fmt_sel = "bestvideo+bestaudio/best"
        else:
            fmt_sel = f"bestvideo[height<={q}]+bestaudio/best[height<={q}]/best"
        opts["format"] = fmt_sel
        opts["merge_output_format"] = req.format

    sb_mode = (req.sponsorblock or "off").strip().lower()
    if sb_mode in {"remove_sponsor", "remove_all", "mark_chapters"}:
        cats = ["sponsor"] if sb_mode == "remove_sponsor" else ["sponsor", "intro", "outro", "selfpromo", "interaction"]
        postprocessors.append({"key": "SponsorBlock", "categories": cats, "when": "after_filter"})
        if sb_mode in {"remove_sponsor", "remove_all"}:
            postprocessors.append(
                {
                    "key": "ModifyChapters",
                    "remove_sponsor_segments": set(cats),
                    "force_keyframes": False,
                }
            )

    if req.split_chapters:
        postprocessors.append({"key": "FFmpegSplitChapters", "force_keyframes": False})

    if req.embed_metadata:
        postprocessors.append({"key": "FFmpegMetadata", "add_metadata": True, "add_chapters": True})

    if req.embed_thumbnail:
        if (req.mode == "audio" and req.format in {"mp3", "m4a", "flac", "opus"}) or (
            req.mode == "video" and req.format in {"mp4", "mkv"}
        ):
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

    update_job(
        job_id,
        status="downloading",
        message="Fetching stream info...",
        output_dir=str(base_out.resolve()),
    )

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(req.url, download=True)

        if cancel_evt.is_set():
            update_job(job_id, status="cancelled", message="Download cancelled.")
            return

        title = (info or {}).get("title") or "Media Download"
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
            else "All selected items were already in downloaded.txt or filtered out."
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
                "quality": req.custom_format_id or req.quality,
                "file_count": count,
                "save_folder": str(save_folder.resolve()),
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M"),
            }
        )
    except DownloadCancelled:
        update_job(job_id, status="cancelled", speed="", eta="", message="Download cancelled.")
    except Exception as exc:
        update_job(job_id, status="failed", speed="", eta="", error=str(exc), message="Download failed.")


def queue_worker() -> None:
    while True:
        job_id, req = job_queue.get()
        try:
            with active_workers_sem:
                run_download_job(job_id, req)
        finally:
            job_queue.task_done()


def enqueue_download(req: DownloadRequest) -> str:
    req.mode = req.mode.strip().lower()
    req.format = req.format.strip().lower()
    req.quality = req.quality.strip().lower().rstrip("p")

    if not req.custom_format_id:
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
    job_requests[job_id] = req.model_dump()
    with jobs_lock:
        jobs[job_id] = {
            "id": job_id,
            "url": req.url,
            "title": "Preparing...",
            "format": req.format.upper(),
            "quality": req.custom_format_id or req.quality,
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
    job_queue.put((job_id, req))
    return job_id


def sync_watchlist_item(item: dict[str, Any]) -> str:
    settings = get_default_settings()
    req = DownloadRequest(
        url=item["url"],
        mode=item.get("mode", "audio"),
        format=item.get("format", "mp3"),
        quality=item.get("quality", "192"),
        output_dir=settings["output_dir"],
        organize_subfolders=settings["organize_subfolders"],
        use_archive=True,
        embed_metadata=settings["embed_metadata"],
        embed_thumbnail=settings["embed_thumbnail"],
        sponsorblock=settings["sponsorblock"],
        split_chapters=settings["split_chapters"],
        rate_limit=settings["rate_limit"],
        concurrent_fragments=settings["concurrent_fragments"],
        cookies_from_browser=settings["cookies_from_browser"],
        title_filter=item.get("title_filter") or None,
    )
    return enqueue_download(req)


def watchlist_scheduler() -> None:
    while True:
        time.sleep(60)
        try:
            items = load_json(WATCHLIST_FILE, [])
            now_ts = time.time()
            changed = False
            for item in items:
                if not item.get("enabled", True):
                    continue
                interval_sec = max(5, int(item.get("interval_minutes", 60))) * 60
                last_checked = float(item.get("last_checked_ts", 0))
                if now_ts - last_checked >= interval_sec:
                    sync_watchlist_item(item)
                    item["last_checked_ts"] = now_ts
                    item["last_checked"] = datetime.now().strftime("%Y-%m-%d %H:%M")
                    changed = True
            if changed:
                save_json(WATCHLIST_FILE, items)
        except Exception:
            pass


for _ in range(5):
    threading.Thread(target=queue_worker, daemon=True).start()
threading.Thread(target=watchlist_scheduler, daemon=True).start()


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "version": "3.0.0",
        "ffmpeg": shutil.which("ffmpeg") is not None,
        "yt_dlp_version": getattr(yt_dlp.version, "__version__", "unknown"),
        "default_output_dir": str(DEFAULT_OUTPUT_DIR),
    }


@app.get("/api/settings")
def read_settings() -> dict[str, Any]:
    return get_default_settings()


@app.post("/api/settings")
def write_settings(payload: SettingsUpdate) -> dict[str, Any]:
    global active_workers_sem, current_max_concurrent
    current = get_default_settings()
    updates = {k: v for k, v in payload.model_dump().items() if v is not None}
    if "max_concurrent" in updates:
        mc = max(1, min(5, int(updates["max_concurrent"])))
        updates["max_concurrent"] = mc
        if mc != current_max_concurrent:
            current_max_concurrent = mc
            active_workers_sem = threading.Semaphore(mc)
    current.update(updates)
    save_json(SETTINGS_FILE, current)
    return current


@app.post("/api/update-ytdlp")
def update_ytdlp() -> dict[str, Any]:
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-U", "yt-dlp"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0:
            raise HTTPException(status_code=500, detail=proc.stderr.strip() or "pip update failed.")
        ver_proc = subprocess.run(
            [sys.executable, "-c", "import yt_dlp; print(yt_dlp.version.__version__)"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        new_ver = ver_proc.stdout.strip() or "updated"
        return {"status": "updated", "version": new_ver, "message": f"yt-dlp is now {new_ver} (restart app to apply in memory)."}
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Update timed out.")


@app.get("/api/presets")
def list_presets() -> list[dict[str, Any]]:
    custom = load_json(PRESETS_FILE, [])
    return DEFAULT_PRESETS + custom


@app.post("/api/presets")
def create_preset(payload: PresetCreate) -> dict[str, Any]:
    custom = load_json(PRESETS_FILE, [])
    item = {
        "id": f"custom_{uuid.uuid4().hex[:8]}",
        "builtin": False,
        **payload.model_dump(),
    }
    custom.append(item)
    save_json(PRESETS_FILE, custom)
    return item


@app.delete("/api/presets/{preset_id}")
def delete_preset(preset_id: str) -> dict[str, str]:
    custom = load_json(PRESETS_FILE, [])
    filtered = [p for p in custom if p.get("id") != preset_id]
    save_json(PRESETS_FILE, filtered)
    return {"status": "deleted"}


@app.get("/api/watchlist")
def list_watchlist() -> list[dict[str, Any]]:
    return load_json(WATCHLIST_FILE, [])


@app.post("/api/watchlist")
def add_watchlist(payload: WatchlistCreate) -> dict[str, Any]:
    items = load_json(WATCHLIST_FILE, [])
    entry = {
        "id": uuid.uuid4().hex[:8],
        **payload.model_dump(),
        "last_checked": "Never",
        "last_checked_ts": 0,
    }
    items.insert(0, entry)
    save_json(WATCHLIST_FILE, items)
    return entry


@app.delete("/api/watchlist/{item_id}")
def delete_watchlist(item_id: str) -> dict[str, str]:
    items = load_json(WATCHLIST_FILE, [])
    save_json(WATCHLIST_FILE, [i for i in items if i.get("id") != item_id])
    return {"status": "deleted"}


@app.post("/api/watchlist/{item_id}/sync")
def sync_one_watchlist(item_id: str) -> dict[str, Any]:
    items = load_json(WATCHLIST_FILE, [])
    for item in items:
        if item.get("id") == item_id:
            job_id = sync_watchlist_item(item)
            item["last_checked_ts"] = time.time()
            item["last_checked"] = datetime.now().strftime("%Y-%m-%d %H:%M")
            save_json(WATCHLIST_FILE, items)
            return {"status": "queued", "job_id": job_id}
    raise HTTPException(status_code=404, detail="Watchlist item not found.")


@app.post("/api/watchlist/sync-all")
def sync_all_watchlist() -> dict[str, Any]:
    items = load_json(WATCHLIST_FILE, [])
    job_ids = []
    now_ts = time.time()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    for item in items:
        if item.get("enabled", True):
            job_ids.append(sync_watchlist_item(item))
            item["last_checked_ts"] = now_ts
            item["last_checked"] = now_str
    save_json(WATCHLIST_FILE, items)
    return {"status": "queued", "count": len(job_ids), "job_ids": job_ids}


@app.get("/api/library")
def list_library(q: str = "", media_type: str = Query("all", alias="type")) -> dict[str, Any]:
    settings = get_default_settings()
    base = Path(settings["output_dir"]).expanduser().resolve()
    if not base.exists():
        return {"root": str(base), "items": []}

    query_l = q.strip().lower()
    items = []
    for root, _, files in os.walk(base):
        for fname in files:
            p = Path(root) / fname
            ext = p.suffix.lower()
            if ext not in MEDIA_EXTS:
                continue
            kind = "audio" if ext in MEDIA_AUDIO_EXTS else "video"
            if media_type in {"audio", "video"} and kind != media_type:
                continue
            rel = p.relative_to(base).as_posix()
            if query_l and query_l not in rel.lower():
                continue
            st = p.stat()
            items.append(
                {
                    "name": p.name,
                    "folder": str(p.parent),
                    "rel_path": rel,
                    "type": kind,
                    "ext": ext.lstrip(".").upper(),
                    "size_mb": round(st.st_size / (1024 * 1024), 2),
                    "mtime": st.st_mtime,
                    "modified": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                }
            )
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return {"root": str(base), "items": items[:300]}


@app.get("/api/media")
def stream_media(path: str) -> FileResponse:
    target = resolve_safe_media_path(path)
    mime, _ = mimetypes.guess_type(str(target))
    return FileResponse(path=str(target), media_type=mime or "application/octet-stream", filename=target.name)


@app.delete("/api/library")
def delete_library_file(path: str) -> dict[str, str]:
    target = resolve_safe_media_path(path)
    target.unlink()
    return {"status": "deleted", "path": path}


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
    opts: dict[str, Any] = {
        "extract_flat": "in_playlist",
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
    }
    apply_cookies_opt(opts, req.cookies_from_browser)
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
            if not thumb_url and vid_id and "youtube" in req.url.lower():
                thumb_url = f"https://i.ytimg.com/vi/{vid_id}/mqdefault.jpg"
            items.append(
                {
                    "index": idx,
                    "id": vid_id,
                    "title": entry.get("title") or f"Item {idx}",
                    "duration": entry.get("duration"),
                    "channel": entry.get("channel") or entry.get("uploader") or "",
                    "thumbnail": thumb_url,
                }
            )
        return {
            "is_playlist": True,
            "title": info.get("title") or "Playlist",
            "channel": info.get("channel") or info.get("uploader") or "",
            "total_count": len(items),
            "total_duration": total_duration,
            "items": items,
        }

    vid_id = info.get("id") or ""
    thumb_url = info.get("thumbnail") or (
        f"https://i.ytimg.com/vi/{vid_id}/mqdefault.jpg" if vid_id and "youtube" in req.url.lower() else ""
    )
    dur = info.get("duration") or 0
    return {
        "is_playlist": False,
        "title": info.get("title") or "Media Item",
        "channel": info.get("channel") or info.get("uploader") or "",
        "total_count": 1,
        "total_duration": int(dur) if isinstance(dur, (int, float)) else 0,
        "items": [
            {
                "index": 1,
                "id": vid_id,
                "title": info.get("title") or "Media Item",
                "duration": info.get("duration"),
                "channel": info.get("channel") or info.get("uploader") or "",
                "thumbnail": thumb_url,
            }
        ],
    }


@app.post("/api/formats")
def inspect_formats(req: InspectRequest) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
    }
    apply_cookies_opt(opts, req.cookies_from_browser)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(req.url, download=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Could not fetch formats: {exc}")

    if not info:
        raise HTTPException(status_code=404, detail="No format info found.")

    raw_fmts = info.get("formats") or []
    cleaned = []
    for f in raw_fmts:
        fid = f.get("format_id")
        if not fid:
            continue
        vcodec = f.get("vcodec") or "none"
        acodec = f.get("acodec") or "none"
        if vcodec == "none" and acodec == "none":
            continue
        size = f.get("filesize") or f.get("filesize_approx") or 0
        cleaned.append(
            {
                "format_id": fid,
                "ext": f.get("ext") or "",
                "resolution": f.get("resolution") or ("audio only" if vcodec == "none" else ""),
                "fps": f.get("fps") or "",
                "vcodec": vcodec,
                "acodec": acodec,
                "tbr": round(f["tbr"], 1) if f.get("tbr") else None,
                "size_mb": round(size / (1024 * 1024), 2) if size else None,
                "note": f.get("format_note") or "",
            }
        )
    cleaned.reverse()
    return {"title": info.get("title") or "Media", "formats": cleaned[:60]}


@app.post("/api/download")
def start_download(req: DownloadRequest) -> dict[str, Any]:
    job_id = enqueue_download(req)
    return {"job_id": job_id}


@app.post("/api/download/batch")
def start_batch_download(req: BatchDownloadRequest) -> dict[str, Any]:
    clean_urls = [u.strip() for u in req.urls if u.strip()]
    if not clean_urls:
        raise HTTPException(status_code=422, detail="Please provide at least one URL.")
    job_ids = []
    base_data = req.model_dump(exclude={"urls"})
    for url in clean_urls[:50]:
        single = DownloadRequest(url=url, **base_data)
        job_ids.append(enqueue_download(single))
    return {"count": len(job_ids), "job_ids": job_ids}


@app.get("/api/jobs")
def list_jobs() -> list[dict[str, Any]]:
    with jobs_lock:
        ordered = sorted(jobs.values(), key=lambda j: j["created_at"], reverse=True)
        return [
            {
                **j,
                "zip_url": f"/api/jobs/{j['id']}/zip" if j.get("zip_path") else None,
            }
            for j in ordered[:40]
        ]


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict[str, str]:
    evt = cancel_events.get(job_id)
    if not evt:
        raise HTTPException(status_code=404, detail="Job not found.")
    evt.set()
    update_job(job_id, message="Cancelling...")
    return {"status": "cancelling"}


@app.post("/api/jobs/{job_id}/retry")
def retry_job(job_id: str) -> dict[str, Any]:
    saved = job_requests.get(job_id)
    if not saved:
        raise HTTPException(status_code=404, detail="Original job request not found.")
    new_id = enqueue_download(DownloadRequest(**saved))
    return {"job_id": new_id}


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
