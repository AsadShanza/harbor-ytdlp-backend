import asyncio
import base64
import hmac
import os
import re
import shutil
import tempfile
import urllib.error
import urllib.request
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

FALLBACK_POT_CLIENTS = ["mweb", "tv", "web_safari", "ios_producer"]

MAX_CONCURRENT = max(1, int(os.environ.get("MAX_CONCURRENT_DOWNLOADS", "1")))
MAX_FILESIZE_MB = max(10, int(os.environ.get("MAX_FILESIZE_MB", "350")))
POT_PROVIDER_URL = os.environ.get("POT_PROVIDER_URL", "http://127.0.0.1:4416").strip().rstrip("/")

download_semaphore = asyncio.Semaphore(MAX_CONCURRENT)

app = FastAPI(title="Harbor Work YouTube yt-dlp Backend", version="1.1.0")


class DownloadRequest(BaseModel):
    url: str = Field(..., min_length=10, max_length=2048)
    mode: Literal["video", "audio"] = "video"
    quality: Literal["best", "1080", "720", "480", "360"] = "720"


class InfoRequest(BaseModel):
    url: str = Field(..., min_length=10, max_length=2048)


class YtdlpDiagnosticLogger:
    """Captures safe yt-dlp / PO Token diagnostics without logging secrets or cookies."""

    def __init__(self) -> None:
        self.pot_active = False
        self.pot_errors: list[str] = []

    def _sanitize(self, msg: str) -> str:
        # Strip any accidental query tokens, cookies, or auth headers before printing
        cleaned = re.sub(r"(?i)(cookie|authorization|bearer|sapisid|sid)=[^\s;]+", r"\1=[REDACTED]", msg)
        return cleaned[:300]

    def debug(self, msg: str) -> None:
        lower = msg.lower()
        if "bgutil" in lower or "[pot]" in lower or "po token" in lower:
            self.pot_active = True
            print(f"[ytdlp-diag] {self._sanitize(msg)}", flush=True)

    def info(self, msg: str) -> None:
        lower = msg.lower()
        if "bgutil" in lower or "[pot]" in lower or "po token" in lower:
            self.pot_active = True
            print(f"[ytdlp-diag] {self._sanitize(msg)}", flush=True)

    def warning(self, msg: str) -> None:
        lower = msg.lower()
        if "bgutil" in lower or "pot" in lower or "po token" in lower:
            self.pot_errors.append(self._sanitize(msg))
        print(f"[ytdlp-warn] {self._sanitize(msg)}", flush=True)

    def error(self, msg: str) -> None:
        print(f"[ytdlp-err] {self._sanitize(msg)}", flush=True)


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


def ping_pot_provider() -> dict[str, Any]:
    if not POT_PROVIDER_URL:
        return {"configured": False, "reachable": False}
    ping_url = f"{POT_PROVIDER_URL}/ping"
    try:
        req = urllib.request.Request(ping_url, method="GET")
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            return {
                "configured": True,
                "reachable": 200 <= resp.status < 300,
            }
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return {"configured": True, "reachable": False}


def get_configured_player_clients() -> list[str]:
    raw = os.environ.get("YT_PLAYER_CLIENTS", "").strip()
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def build_extractor_args(
    player_clients_override: list[str] | None = None,
) -> dict[str, dict[str, list[str]]]:
    """Build extractor_args matching yt-dlp Python API (dict[ie_key, dict[arg, list[str]]])."""
    args: dict[str, dict[str, list[str]]] = {}
    yt_args: dict[str, list[str]] = {}

    if POT_PROVIDER_URL:
        args["youtubepot-bgutilhttp"] = {
            "base_url": [POT_PROVIDER_URL],
        }
        yt_args["fetch_pot"] = ["always"]

    clients = (
        player_clients_override
        if player_clients_override is not None
        else get_configured_player_clients()
    )
    if clients:
        yt_args["player_client"] = clients

    manual_pot = os.environ.get("YT_PO_TOKEN", "").strip()
    if manual_pot:
        yt_args["po_token"] = [
            f"web.gvs+{manual_pot}",
            f"mweb.gvs+{manual_pot}",
        ]
        if "player_client" not in yt_args:
            yt_args["player_client"] = ["mweb", "web"]

    if yt_args:
        args["youtube"] = yt_args

    return args


def write_optional_cookies(temp_dir: str) -> str | None:
    cookies_b64 = os.environ.get("YT_COOKIES_B64", "").strip()
    if not cookies_b64:
        return None

    if cookies_b64.lstrip().startswith(("# Netscape", "# HTTP Cookie")):
        raise HTTPException(
            status_code=500,
            detail="YT_COOKIES_B64 must be base64-encoded cookies.txt, not raw cookie text.",
        )

    compact_b64 = re.sub(r"\s+", "", cookies_b64)
    try:
        decoded_bytes = base64.b64decode(compact_b64, validate=True)
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail="YT_COOKIES_B64 on the server is not valid base64.",
        ) from exc

    try:
        decoded_text = decoded_bytes.decode("utf-8").replace("\r\n", "\n")
    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=500,
            detail="YT_COOKIES_B64 decoded bytes are not valid UTF-8 Netscape cookies.",
        ) from exc

    has_netscape_header = any(
        line.startswith(("# Netscape HTTP Cookie File", "# HTTP Cookie File"))
        for line in decoded_text.splitlines()[:5]
    )
    has_cookie_rows = any(
        line and not line.startswith("#") and line.count("\t") >= 6
        for line in decoded_text.splitlines()
    )
    if not has_netscape_header and not has_cookie_rows:
        raise HTTPException(
            status_code=500,
            detail="YT_COOKIES_B64 does not contain valid Netscape cookies.txt rows.",
        )

    cookie_path = Path(temp_dir) / "cookies.txt"
    cookie_path.write_text(decoded_text, encoding="utf-8")
    os.chmod(cookie_path, 0o600)
    return str(cookie_path)


def is_bot_check_error(msg: str) -> bool:
    lower = msg.lower()
    return (
        "sign in to confirm" in lower
        or "not a bot" in lower
        or "login_required" in lower
    )


def get_optional_proxy() -> str | None:
    raw = os.environ.get("YT_PROXY", "").strip()
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail="YT_PROXY on the server is not a valid URL.",
        ) from exc
    if parsed.scheme.lower() not in {"http", "https", "socks5", "socks5h"} or not parsed.hostname:
        raise HTTPException(
            status_code=500,
            detail="YT_PROXY must use http, https, socks5, or socks5h scheme.",
        )
    return raw


def clear_partial_downloads(temp_dir: str) -> None:
    for entry in Path(temp_dir).iterdir():
        if entry.is_file() and entry.name != "cookies.txt":
            entry.unlink(missing_ok=True)


def run_ytdlp_info(url: str, temp_dir: str) -> dict[str, Any]:
    cookie_file = write_optional_cookies(temp_dir)
    proxy_url = get_optional_proxy()
    configured_clients = get_configured_player_clients()
    attempts: list[list[str] | None] = [None]
    if not configured_clients:
        attempts.append(FALLBACK_POT_CLIENTS)

    last_exc: Exception | None = None
    for clients_override in attempts:
        logger = YtdlpDiagnosticLogger()
        opts: dict[str, Any] = {
            "quiet": True,
            "logger": logger,
            "noplaylist": True,
            "skip_download": True,
            "js_runtimes": {"node": {}},
            "remote_components": ["ejs:github"],
            "extractor_args": build_extractor_args(clients_override),
        }
        if cookie_file:
            opts["cookiefile"] = cookie_file
        if proxy_url:
            opts["proxy"] = proxy_url

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            return {
                "id": info.get("id"),
                "title": info.get("title"),
                "uploader": info.get("uploader"),
                "duration": info.get("duration"),
                "thumbnail": info.get("thumbnail"),
            }
        except yt_dlp.utils.DownloadError as exc:
            last_exc = exc
            if is_bot_check_error(str(exc)) and clients_override is None and len(attempts) > 1:
                continue
            raise

    assert last_exc is not None
    raise last_exc


def run_ytdlp_download(
    url: str,
    mode: Literal["video", "audio"],
    quality: Literal["best", "1080", "720", "480", "360"],
    temp_dir: str,
) -> tuple[Path, str, str]:
    cookie_file = write_optional_cookies(temp_dir)
    proxy_url = get_optional_proxy()
    outtmpl = str(Path(temp_dir) / "%(id)s.%(ext)s")
    configured_clients = get_configured_player_clients()
    attempts: list[list[str] | None] = [None]
    if not configured_clients:
        attempts.append(FALLBACK_POT_CLIENTS)

    info: dict[str, Any] | None = None
    for clients_override in attempts:
        clear_partial_downloads(temp_dir)
        logger = YtdlpDiagnosticLogger()
        opts: dict[str, Any] = {
            "quiet": True,
            "logger": logger,
            "noplaylist": True,
            "outtmpl": outtmpl,
            "max_filesize": MAX_FILESIZE_MB * 1024 * 1024,
            "concurrent_fragment_downloads": 1,
            "retries": 3,
            "fragment_retries": 3,
            "js_runtimes": {"node": {}},
            "remote_components": ["ejs:github"],
            "extractor_args": build_extractor_args(clients_override),
        }

        if cookie_file:
            opts["cookiefile"] = cookie_file
        if proxy_url:
            opts["proxy"] = proxy_url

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

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
            break
        except yt_dlp.utils.DownloadError as exc:
            if is_bot_check_error(str(exc)) and clients_override is None and len(attempts) > 1:
                continue
            raise

    if info is None:
        raise RuntimeError("yt-dlp failed to extract video info.")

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
async def health() -> dict[str, Any]:
    pot_status = await asyncio.to_thread(ping_pot_provider)
    cookies_configured = bool(os.environ.get("YT_COOKIES_B64", "").strip())
    proxy_configured = bool(os.environ.get("YT_PROXY", "").strip())
    manual_pot_configured = bool(os.environ.get("YT_PO_TOKEN", "").strip())
    return {
        "ok": True,
        "service": "harbor-work-ytdlp",
        "yt_dlp_version": yt_dlp.version.__version__,
        "pot_provider_url": pot_status["configured"],
        "pot_provider_reachable": pot_status["reachable"],
        "cookies_configured": cookies_configured,
        "proxy_configured": proxy_configured,
        "manual_po_token_configured": manual_pot_configured,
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
        msg = str(exc)
        if is_bot_check_error(msg):
            pot_status = await asyncio.to_thread(ping_pot_provider)
            cookies_configured = bool(os.environ.get("YT_COOKIES_B64", "").strip())
            proxy_configured = bool(os.environ.get("YT_PROXY", "").strip())
            raise HTTPException(
                status_code=424,
                detail=(
                    "YouTube requested bot verification on this server IP "
                    f"(bgutil_reachable={pot_status['reachable']}, proxy_configured={proxy_configured}, cookies_configured={cookies_configured}). "
                    "Configure YT_PROXY (clean residential proxy, no cookies needed) or YT_COOKIES_B64 on Render."
                ),
            ) from exc
        raise HTTPException(status_code=422, detail=msg) from exc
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
        if is_bot_check_error(msg):
            pot_status = await asyncio.to_thread(ping_pot_provider)
            cookies_configured = bool(os.environ.get("YT_COOKIES_B64", "").strip())
            proxy_configured = bool(os.environ.get("YT_PROXY", "").strip())
            raise HTTPException(
                status_code=424,
                detail=(
                    "YouTube requested bot verification on this server IP "
                    f"(bgutil_reachable={pot_status['reachable']}, proxy_configured={proxy_configured}, cookies_configured={cookies_configured}). "
                    "Configure YT_PROXY (clean residential proxy, no cookies needed) or YT_COOKIES_B64 on Render."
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
