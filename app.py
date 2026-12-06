import asyncio
import base64
import hmac
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlparse

import yt_dlp
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

YOUTUBE_ALLOWED_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
    "music.youtube.com",
}

QUALITY_FORMATS = {
    "best": "bv*+ba/b",
    "1080": "bv*[height<=1080]+ba/b[height<=1080]/bv*+ba/b",
    "720": "bv*[height<=720]+ba/b[height<=720]/bv*+ba/b",
    "480": "bv*[height<=480]+ba/b[height<=480]/bv*+ba/b",
    "360": "bv*[height<=360]+ba/b[height<=360]/bv*+ba/b",
}

MIME_BY_EXT = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".opus": "audio/ogg",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
}

MAX_CONCURRENT = max(1, int(os.environ.get("MAX_CONCURRENT_DOWNLOADS", "1")))
MAX_FILESIZE_MB = max(10, int(os.environ.get("MAX_FILESIZE_MB", "350")))
POT_PROVIDER_URL = os.environ.get("POT_PROVIDER_URL", "http://127.0.0.1:4416").strip()

download_semaphore = asyncio.Semaphore(MAX_CONCURRENT)

app = FastAPI(title="Harbor Work YouTube yt-dlp Backend", version="1.0.0")


class DownloadRequest(BaseModel):
    url: str = Field(..., min_length=10, max_length=2048)
    mode: Literal["video", "audio"] = "video"
    quality: Literal["best", "1080", "720", "480", "360"] = "720"


class InfoRequest(BaseModel):
    url: str = Field(..., min_length=10, max_length=2048)


def verify_api_key(authorization: str | None = Header(default=None)) -> None:
    expected = os.environ.get("YTDLP_API_KEY", "").strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="YTDLP_API_KEY is not configured on the backend.",
        )
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token.")
    provided = authorization[7:].strip()
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Invalid Bearer token.")


def validate_youtube_url(raw_url: str) -> str:
    candidate = raw_url.strip()
    if not candidate or len(candidate) > 2048 or any(ch.isspace() for ch in candidate):
        raise HTTPException(status_code=400, detail="Enter a valid YouTube URL.")
    try:
        parsed = urlparse(candidate)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid URL syntax.") from exc

    if parsed.scheme not in {"http", "https"}:
        raise HTTPException(status_code=400, detail="Only HTTP/HTTPS URLs are supported.")
    if parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="Embedded URL credentials are not allowed.")

    host = (parsed.hostname or "").lower()
    if host not in YOUTUBE_ALLOWED_HOSTS:
        raise HTTPException(
            status_code=400,
            detail="Only YouTube URLs are accepted by this endpoint.",
        )
    return candidate


def sanitize_filename(raw_title: str, ext: str) -> str:
    clean_ext = re.sub(r"[^a-zA-Z0-9]", "", ext or "mp4").lower() or "mp4"
    ascii_title = (
        re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", raw_title or "youtube-media")
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    ascii_title = re.sub(r"\s+", " ", ascii_title).strip(" ._-")
    if not ascii_title:
        ascii_title = "youtube-media"
    return f"{ascii_title[:120]}.{clean_ext}"


def build_extractor_args() -> dict[str, list[str]]:
    args: dict[str, list[str]] = {}
    if POT_PROVIDER_URL:
        args["youtubepot-bgutilhttp"] = [f"base_url={POT_PROVIDER_URL}"]

    manual_pot = os.environ.get("YT_PO_TOKEN", "").strip()
    if manual_pot:
        yt_args = [f"po_token=web.gvs+{manual_pot}", "player_client=web,mweb"]
        args["youtube"] = yt_args

    return args


def write_optional_cookies(temp_dir: str) -> str | None:
    cookies_b64 = os.environ.get("YT_COOKIES_B64", "").strip()
    if not cookies_b64:
        return None
    try:
        decoded = base64.b64decode(cookies_b64, validate=True)
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail="YT_COOKIES_B64 on the server is not valid base64.",
        ) from exc

    cookie_path = Path(temp_dir) / "cookies.txt"
    cookie_path.write_bytes(decoded)
    os.chmod(cookie_path, 0o600)
    return str(cookie_path)


def run_ytdlp_info(url: str, temp_dir: str) -> dict[str, Any]:
    cookie_file = write_optional_cookies(temp_dir)
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "js_runtimes": {"node": {}},
        "extractor_args": build_extractor_args(),
    }
    if cookie_file:
        opts["cookiefile"] = cookie_file

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)

    return {
        "id": info.get("id"),
        "title": info.get("title"),
        "uploader": info.get("uploader"),
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
    }


def run_ytdlp_download(
    url: str,
    mode: Literal["video", "audio"],
    quality: Literal["best", "1080", "720", "480", "360"],
    temp_dir: str,
) -> tuple[Path, str, str]:
    cookie_file = write_optional_cookies(temp_dir)
    outtmpl = str(Path(temp_dir) / "%(id)s.%(ext)s")

    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "outtmpl": outtmpl,
        "max_filesize": MAX_FILESIZE_MB * 1024 * 1024,
        "concurrent_fragment_downloads": 1,
        "retries": 3,
        "fragment_retries": 3,
        "js_runtimes": {"node": {}},
        "extractor_args": build_extractor_args(),
    }

    if cookie_file:
        opts["cookiefile"] = cookie_file

    if mode == "audio":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ]
    else:
        opts["format"] = QUALITY_FORMATS.get(quality, QUALITY_FORMATS["720"])
        opts["merge_output_format"] = "mp4"

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)

    media_files = [
        p
        for p in Path(temp_dir).iterdir()
        if p.is_file()
        and p.name != "cookies.txt"
        and not p.name.endswith(".part")
        and not p.name.endswith(".ytdl")
    ]
    if not media_files:
        raise RuntimeError("yt-dlp did not produce an output media file.")

    # Pick the largest produced file (merged mp4 or extracted mp3)
    output_path = max(media_files, key=lambda p: p.stat().st_size)
    ext = output_path.suffix.lower()
    mime_type = MIME_BY_EXT.get(
        ext,
        "audio/mpeg" if mode == "audio" else "video/mp4",
    )
    title = str(info.get("title") or info.get("id") or "youtube-media")
    filename = sanitize_filename(title, ext.lstrip("."))
    return output_path, filename, mime_type


def cleanup_dir(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "service": "harbor-work-ytdlp",
        "yt_dlp_version": yt_dlp.version.__version__,
        "pot_provider_url": bool(POT_PROVIDER_URL),
        "max_concurrent": MAX_CONCURRENT,
        "max_filesize_mb": MAX_FILESIZE_MB,
    }


@app.post("/info", dependencies=[Depends(verify_api_key)])
async def info(payload: InfoRequest) -> dict[str, Any]:
    clean_url = validate_youtube_url(payload.url)
    temp_dir = tempfile.mkdtemp(prefix="hw_ytinfo_")
    try:
        async with download_semaphore:
            return await asyncio.to_thread(run_ytdlp_info, clean_url, temp_dir)
    except yt_dlp.utils.DownloadError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        cleanup_dir(temp_dir)


@app.post("/download", dependencies=[Depends(verify_api_key)])
async def download(payload: DownloadRequest) -> FileResponse:
    clean_url = validate_youtube_url(payload.url)
    temp_dir = tempfile.mkdtemp(prefix="hw_ytdlp_")
    try:
        async with download_semaphore:
            output_path, filename, mime_type = await asyncio.to_thread(
                run_ytdlp_download,
                clean_url,
                payload.mode,
                payload.quality,
                temp_dir,
            )
    except yt_dlp.utils.DownloadError as exc:
        cleanup_dir(temp_dir)
        msg = str(exc)
        if "Sign in to confirm" in msg or "not a bot" in msg:
            raise HTTPException(
                status_code=424,
                detail=(
                    "YouTube requested bot verification on this server IP. "
                    "Verify the PO Token provider or configure YT_COOKIES_B64."
                ),
            ) from exc
        raise HTTPException(status_code=422, detail=msg) from exc
    except HTTPException:
        cleanup_dir(temp_dir)
        raise
    except Exception as exc:
        cleanup_dir(temp_dir)
        raise HTTPException(
            status_code=500,
            detail=f"YouTube download failed: {exc}",
        ) from exc

    headers = {
        "Content-Disposition": (
            f'attachment; filename="{filename}"; '
            f"filename*=UTF-8''{quote(filename)}"
        ),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    }

    return FileResponse(
        path=str(output_path),
        media_type=mime_type,
        filename=filename,
        headers=headers,
        background=BackgroundTask(cleanup_dir, temp_dir),
    )
