"""Minimal, ephemeral yt-dlp web downloader.

Modes:
  - both  : video + audio (144p to 1440p)
  - video : video only / silent (144p to 1440p)
  - audio : audio only (best original, or MP3/M4A/Opus with ffmpeg)

Storage policy:
  Every request runs inside its own isolated temporary directory with
  yt-dlp caching and cookies disabled, and the entire directory is
  deleted immediately after the download stream ends (or fails).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote, urlsplit

from flask import Flask, Response, jsonify, redirect, render_template, request, session, url_for

# ---------------------------------------------------------------------------
# Configuration (overridable via environment variables)
# ---------------------------------------------------------------------------

ALLOWED_MODES = ("both", "video", "audio")
ALLOWED_QUALITIES = (144, 240, 360, 480, 720, 1080, 1440)
ALLOWED_AUDIO_FORMATS = ("best", "mp3", "m4a", "opus")

MAX_URL_LENGTH = 2048
MAX_COOKIES_BYTES = 512 * 1024  # 512 KiB max Netscape cookies.txt upload
MAX_FILESIZE_MB = max(10, int(os.getenv("MAX_FILESIZE_MB", "500")))
DOWNLOAD_TIMEOUT_SECONDS = max(30, int(os.getenv("DOWNLOAD_TIMEOUT_SECONDS", "300")))
MAX_CONCURRENT_DOWNLOADS = max(1, int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "2")))
STALE_DIR_MAX_AGE_SECONDS = max(60, int(os.getenv("STALE_DIR_MAX_AGE_SECONDS", "900")))
STREAM_CHUNK_BYTES = 262144  # 256 KiB

CACHE_ROOT = Path(
    os.getenv("EPHEMERAL_ROOT") or (Path(tempfile.gettempdir()) / "ytdlp_web_ephemeral")
)

ADMIN_STATE_DIR = Path(
    os.getenv("ADMIN_STATE_DIR") or (Path(tempfile.gettempdir()) / "ytdlp_web_admin_state")
)
SHARED_COOKIES_PATH = ADMIN_STATE_DIR / "cookies.txt"
SHARED_COOKIES_META_PATH = ADMIN_STATE_DIR / "cookies_meta.json"

ADMIN_SESSION_TTL_SECONDS = max(300, int(os.getenv("ADMIN_SESSION_TTL_SECONDS", "3600")))
BANDWIDTH_LIMIT_GB = max(0.1, float(os.getenv("BANDWIDTH_LIMIT_GB", "5")))
BANDWIDTH_CACHE_TTL_SECONDS = max(30, int(os.getenv("BANDWIDTH_CACHE_TTL_SECONDS", "300")))
RENDER_BANDWIDTH_API = "https://api.render.com/v1/metrics/bandwidth"
MAX_LOGIN_FAILS_PER_IP = 5
MAX_LOGIN_FAILS_GLOBAL = 25
LOGIN_WINDOW_SECONDS = 900  # 15 minutes

_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *{f"COM{i}" for i in range(1, 10)},
    *{f"LPT{i}" for i in range(1, 10)},
}

_ACTIVE_DIRS: set[Path] = set()
_ACTIVE_LOCK = threading.Lock()
_COOKIES_LOCK = threading.Lock()
_LOGIN_LOCK = threading.Lock()
_BANDWIDTH_LOCK = threading.Lock()
_BANDWIDTH_CACHE: dict = {"expires_at": 0.0, "data": None}
_LOGIN_FAILS_BY_IP: dict[str, list[float]] = {}
_LOGIN_FAILS_GLOBAL: list[float] = []
_DOWNLOAD_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_DOWNLOADS)
_NO_WINDOW_FLAG = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Ensure common media MIME types are always registered.
mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("video/webm", ".webm")
mimetypes.add_type("video/x-matroska", ".mkv")
mimetypes.add_type("audio/mpeg", ".mp3")
mimetypes.add_type("audio/mp4", ".m4a")
mimetypes.add_type("audio/opus", ".opus")
mimetypes.add_type("audio/ogg", ".ogg")
mimetypes.add_type("audio/webm", ".weba")

# ---------------------------------------------------------------------------
# Tool discovery
# ---------------------------------------------------------------------------


def find_ytdlp_cmd() -> Optional[list[str]]:
    """Return command prefix to run yt-dlp, preferring installed package or PATH."""
    configured = os.getenv("YTDLP_PATH", "").strip()
    if configured:
        p = Path(configured)
        if p.is_file():
            return [str(p.resolve())]
    exe = shutil.which("yt-dlp")
    if exe:
        return [str(Path(exe).resolve())]
    if importlib.util.find_spec("yt_dlp") is not None:
        return [sys.executable, "-m", "yt_dlp"]
    return None


def find_ffmpeg_path() -> Optional[str]:
    """Return resolved ffmpeg executable path if available."""
    configured = os.getenv("FFMPEG_LOCATION", "").strip()
    if configured:
        p = Path(configured)
        if p.is_file():
            return str(p.resolve())
        candidate = p / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        if candidate.is_file():
            return str(candidate.resolve())
    exe = shutil.which("ffmpeg")
    return str(Path(exe).resolve()) if exe else None


# ---------------------------------------------------------------------------
# Ephemeral temp storage & guaranteed cleanup
# ---------------------------------------------------------------------------


def ensure_cache_root() -> Path:
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    return CACHE_ROOT


def create_job_dir() -> Path:
    root = ensure_cache_root()
    sweep_stale_dirs()
    job_dir = Path(tempfile.mkdtemp(prefix="job_", dir=str(root))).resolve()
    (job_dir / "out").mkdir(exist_ok=True)
    (job_dir / ".cache").mkdir(exist_ok=True)
    with _ACTIVE_LOCK:
        _ACTIVE_DIRS.add(job_dir)
    return job_dir


def _shred_file(path: Path) -> None:
    """Overwrite a sensitive ephemeral file (e.g. cookies.txt) with zeros and unlink."""
    try:
        if not path.is_file():
            return
        size = path.stat().st_size
        with path.open("r+b") as fh:
            remaining = size
            zero_block = b"\x00" * 65536
            while remaining > 0:
                chunk = min(remaining, len(zero_block))
                fh.write(zero_block[:chunk])
                remaining -= chunk
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
    except OSError:
        pass
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def remove_job_dir(job_dir: Path) -> None:
    resolved = job_dir.resolve()
    root = CACHE_ROOT.resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        return
    try:
        # Shred any ephemeral cookies file before removing the directory tree.
        _shred_file(resolved / "cookies.txt")
        shutil.rmtree(resolved, ignore_errors=True)
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE_DIRS.discard(resolved)


def sweep_stale_dirs(max_age_seconds: int = STALE_DIR_MAX_AGE_SECONDS) -> int:
    """Delete any orphaned temp directories left by crashes or interrupted runs."""
    if not CACHE_ROOT.exists():
        return 0
    removed = 0
    now = time.time()
    with _ACTIVE_LOCK:
        active = set(_ACTIVE_DIRS)
    for child in CACHE_ROOT.iterdir():
        if not child.is_dir():
            continue
        resolved = child.resolve()
        if resolved in active:
            continue
        try:
            age = now - child.stat().st_mtime
            if max_age_seconds == 0 or age >= max_age_seconds:
                _shred_file(resolved / "cookies.txt")
                shutil.rmtree(resolved, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


def make_cleanup_callback(job_dir: Path, release_slot: Callable[[], None]) -> Callable[[], None]:
    """Build an idempotent cleanup function that deletes files and frees the slot."""
    lock = threading.Lock()
    done = {"flag": False}

    def cleanup() -> None:
        with lock:
            if done["flag"]:
                return
            done["flag"] = True
        try:
            remove_job_dir(job_dir)
        finally:
            release_slot()

    return cleanup


# ---------------------------------------------------------------------------
# Validation, sanitization, and error redaction
# ---------------------------------------------------------------------------


def _is_global_ip(raw_ip: str) -> bool:
    addr = ipaddress.ip_address(raw_ip)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_global


def validate_public_url(raw_url: str, resolve_dns: bool = True) -> str:
    """Validate that a submitted URL is a safe, public HTTP(S) media link."""
    url = (raw_url or "").strip()
    if not url:
        raise ValueError("Please enter a media URL.")
    if len(url) > MAX_URL_LENGTH:
        raise ValueError("The URL is too long.")
    if "\\" in url or any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError("The URL contains invalid characters.")

    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Only http:// and https:// URLs are supported.")
    if not parsed.hostname:
        raise ValueError("Please enter a valid media URL with a hostname.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URLs with embedded credentials are not allowed.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid port in URL.") from exc
    if port not in (None, 80, 443):
        raise ValueError("Only standard HTTP/HTTPS ports (80 and 443) are allowed.")

    host = parsed.hostname.strip().lower()
    if host in ("localhost",) or host.endswith(".localhost") or host.endswith(".local"):
        raise ValueError("Private or local addresses are not allowed.")

    # Reject literal non-global IPs even when DNS resolution is disabled.
    try:
        if not _is_global_ip(host):
            raise ValueError("Private or local IP addresses are not allowed.")
    except ValueError as exc:
        if "not allowed" in str(exc):
            raise

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ValueError("Could not resolve the hostname in that URL.") from exc
        if not infos:
            raise ValueError("Could not resolve the hostname in that URL.")
        for info in infos:
            ip_str = info[4][0]
            if not _is_global_ip(ip_str):
                raise ValueError("Private or local addresses are not allowed.")

    return url


def validate_options(
    mode: str,
    quality_raw: str,
    audio_format: str,
    has_ffmpeg: bool,
) -> tuple[str, Optional[int], str]:
    """Validate download mode, resolution (144p–1440p), and audio format."""
    norm_mode = (mode or "both").strip().lower()
    if norm_mode not in ALLOWED_MODES:
        raise ValueError("Choose Video + Audio, Video Only, or Audio Only.")

    norm_audio = (audio_format or "best").strip().lower()
    if norm_mode == "audio":
        if norm_audio not in ALLOWED_AUDIO_FORMATS:
            raise ValueError("Choose a valid audio format (Best, MP3, M4A, or Opus).")
        if norm_audio != "best" and not has_ffmpeg:
            raise ValueError(
                "FFmpeg is not installed on this server, so audio conversion is unavailable. "
                "Select 'Best Available (Original)' instead."
            )
        return norm_mode, None, norm_audio

    try:
        quality = int((quality_raw or "720").strip())
    except ValueError as exc:
        raise ValueError("Choose a resolution between 144p and 1440p.") from exc
    if quality not in ALLOWED_QUALITIES:
        raise ValueError("Choose a resolution between 144p and 1440p.")
    return norm_mode, quality, "best"


def sanitize_title(raw_title: str, max_len: int = 120) -> str:
    """Create a safe cross-platform base filename while keeping readable text."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]+', " ", (raw_title or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = "media"
    if cleaned.split(".")[0].upper() in _WINDOWS_RESERVED:
        cleaned = f"_{cleaned}"
    return cleaned[:max_len].rstrip(" .") or "media"


def build_download_filename(title: str, ext: str, mode: str, quality: Optional[int]) -> str:
    base = sanitize_title(title)
    safe_ext = re.sub(r"[^a-zA-Z0-9]", "", (ext or "").lstrip(".").lower()) or "bin"
    if mode == "audio":
        suffix = "audio"
    elif mode == "video":
        suffix = f"video-only {quality}p"
    else:
        suffix = f"{quality}p"
    return f"{base} [{suffix}].{safe_ext}"


def build_content_disposition(filename: str) -> str:
    ascii_base = filename.encode("ascii", "ignore").decode("ascii").strip()
    ascii_base = ascii_base.replace('"', "").replace("\r", "").replace("\n", "")
    if not ascii_base or ascii_base.startswith("."):
        ext = Path(filename).suffix.encode("ascii", "ignore").decode("ascii")
        ascii_base = f"download{ext or '.bin'}"
    return f'attachment; filename="{ascii_base}"; filename*=UTF-8\'\'{quote(filename)}'


def validate_cookies_bytes(raw: bytes) -> bytes:
    """Validate an optional Netscape-format cookies.txt upload."""
    if not raw:
        return b""
    if len(raw) > MAX_COOKIES_BYTES:
        raise ValueError("The cookies.txt file is too large (maximum 512 KB).")
    if b"\x00" in raw:
        raise ValueError("Invalid cookies file. Upload a plain-text Netscape cookies.txt file.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Cookies file must be UTF-8 plain text (Netscape cookies.txt format).") from exc

    has_header = False
    valid_rows = 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if "netscape http cookie file" in stripped.lower() or stripped.lower() == "# http cookie file":
            has_header = True
            continue
        if stripped.startswith("#") and not stripped.startswith("#HttpOnly_"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7:
            valid_rows += 1

    if valid_rows == 0:
        raise ValueError(
            "No valid cookie entries found. Export cookies in Netscape cookies.txt format."
        )
    if not has_header:
        # Normalize header so yt-dlp parses standard 7-column cookie rows reliably.
        return ("# Netscape HTTP Cookie File\n" + text).encode("utf-8")
    return raw


def write_ephemeral_cookies(job_dir: Path, data: bytes) -> Path:
    """Save validated cookies strictly inside job_dir with owner-only permissions."""
    cookies_path = (job_dir / "cookies.txt").resolve()
    cookies_path.relative_to(job_dir.resolve())
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(str(cookies_path), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
    except Exception:
        _shred_file(cookies_path)
        raise
    try:
        os.chmod(cookies_path, 0o600)
    except OSError:
        pass
    return cookies_path


# ---------------------------------------------------------------------------
# Admin authentication & shared server-side cookies management
# ---------------------------------------------------------------------------


def _admin_credentials() -> tuple[str, str]:
    username = os.getenv("ADMIN_USERNAME", "").strip()
    password = os.getenv("ADMIN_PASSWORD", "")
    return username, password


def _is_admin_configured() -> bool:
    username, password = _admin_credentials()
    return bool(username and password)


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _verify_admin_credentials(username: str, password: str) -> bool:
    expected_user, expected_pass = _admin_credentials()
    if not expected_user or not expected_pass:
        return False
    user_ok = hmac.compare_digest(_digest(username or ""), _digest(expected_user))
    pass_ok = hmac.compare_digest(_digest(password or ""), _digest(expected_pass))
    return user_ok and pass_ok


def _client_ip_key() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "").strip()
    if forwarded:
        return forwarded.split(",")[0].strip()[:64] or "unknown"
    return (request.remote_addr or "unknown")[:64]


def _prune_timestamps(items: list[float], cutoff: float) -> list[float]:
    return [ts for ts in items if ts >= cutoff]


def _is_login_rate_limited(client_key: str) -> bool:
    cutoff = time.time() - LOGIN_WINDOW_SECONDS
    with _LOGIN_LOCK:
        global_list = _prune_timestamps(_LOGIN_FAILS_GLOBAL, cutoff)
        _LOGIN_FAILS_GLOBAL[:] = global_list
        if len(global_list) >= MAX_LOGIN_FAILS_GLOBAL:
            return True
        ip_list = _prune_timestamps(_LOGIN_FAILS_BY_IP.get(client_key, []), cutoff)
        if ip_list:
            _LOGIN_FAILS_BY_IP[client_key] = ip_list
        else:
            _LOGIN_FAILS_BY_IP.pop(client_key, None)
        return len(ip_list) >= MAX_LOGIN_FAILS_PER_IP


def _record_login_failure(client_key: str) -> None:
    now = time.time()
    cutoff = now - LOGIN_WINDOW_SECONDS
    with _LOGIN_LOCK:
        _LOGIN_FAILS_GLOBAL[:] = _prune_timestamps(_LOGIN_FAILS_GLOBAL, cutoff) + [now]
        ip_list = _prune_timestamps(_LOGIN_FAILS_BY_IP.get(client_key, []), cutoff) + [now]
        _LOGIN_FAILS_BY_IP[client_key] = ip_list


def _clear_login_failures(client_key: str) -> None:
    with _LOGIN_LOCK:
        _LOGIN_FAILS_BY_IP.pop(client_key, None)


def _count_cookie_rows(data: bytes) -> int:
    text = data.decode("utf-8", "replace")
    count = 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#") and not stripped.startswith("#HttpOnly_"):
            continue
        if len(line.split("\t")) >= 7:
            count += 1
    return count


def _ensure_admin_state_dir() -> Path:
    ADMIN_STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(ADMIN_STATE_DIR, 0o700)
    except OSError:
        pass
    return ADMIN_STATE_DIR


def _save_shared_cookies(data: bytes, source: str = "Admin upload") -> dict:
    """Atomically save validated cookies for server-wide downloads (owner-only 0600)."""
    validated = validate_cookies_bytes(data)
    if not validated:
        raise ValueError("Please select a non-empty Netscape cookies.txt file.")
    meta = {
        "active": True,
        "size_bytes": len(validated),
        "entry_count": _count_cookie_rows(validated),
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "source": source,
    }
    with _COOKIES_LOCK:
        state_dir = _ensure_admin_state_dir()
        tmp_path = state_dir / f".cookies_{secrets.token_hex(6)}.tmp"
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(validated)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            os.replace(tmp_path, SHARED_COOKIES_PATH)
        except Exception:
            _shred_file(tmp_path)
            raise
        try:
            os.chmod(SHARED_COOKIES_PATH, 0o600)
        except OSError:
            pass
        meta_tmp = state_dir / f".meta_{secrets.token_hex(6)}.tmp"
        meta_tmp.write_text(json.dumps(meta), encoding="utf-8")
        os.replace(meta_tmp, SHARED_COOKIES_META_PATH)
    return meta


def _delete_shared_cookies() -> None:
    with _COOKIES_LOCK:
        _shred_file(SHARED_COOKIES_PATH)
        try:
            SHARED_COOKIES_META_PATH.unlink(missing_ok=True)
        except OSError:
            pass


def _get_shared_cookies_status() -> dict:
    """Return non-sensitive metadata only (never exposes cookie contents)."""
    with _COOKIES_LOCK:
        if not SHARED_COOKIES_PATH.is_file():
            return {"active": False, "size_bytes": 0, "entry_count": 0, "updated_at": "", "source": ""}
        try:
            if SHARED_COOKIES_META_PATH.is_file():
                meta = json.loads(SHARED_COOKIES_META_PATH.read_text(encoding="utf-8"))
                if isinstance(meta, dict):
                    meta["active"] = True
                    return meta
        except (OSError, ValueError):
            pass
        raw = SHARED_COOKIES_PATH.read_bytes()
        return {
            "active": True,
            "size_bytes": len(raw),
            "entry_count": _count_cookie_rows(raw),
            "updated_at": datetime.fromtimestamp(
                SHARED_COOKIES_PATH.stat().st_mtime, tz=timezone.utc
            ).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "source": "Saved on server",
        }


def _load_shared_cookies_into_job(job_dir: Path) -> Optional[Path]:
    """Copy master shared cookies into an isolated job_dir so yt-dlp never mutates the master."""
    with _COOKIES_LOCK:
        if not SHARED_COOKIES_PATH.is_file():
            return None
        try:
            data = SHARED_COOKIES_PATH.read_bytes()
        except OSError:
            return None
    if not data:
        return None
    return write_ephemeral_cookies(job_dir, data)


def _seed_shared_cookies_from_env() -> None:
    """Optionally seed shared cookies from YTDLP_COOKIES_B64 on startup."""
    encoded = os.getenv("YTDLP_COOKIES_B64", "").strip()
    if not encoded:
        return
    with _COOKIES_LOCK:
        already_exists = SHARED_COOKIES_PATH.is_file()
    if already_exists:
        return
    try:
        decoded = base64.b64decode(encoded, validate=True)
        _save_shared_cookies(decoded, source="Environment variable (YTDLP_COOKIES_B64)")
    except Exception:
        # Never log or echo raw cookie material on invalid env configuration.
        return


def _get_or_create_csrf() -> str:
    token = session.get("csrf")
    if not token or not isinstance(token, str):
        token = secrets.token_hex(32)
        session["csrf"] = token
    return token


def _verify_csrf() -> bool:
    expected = session.get("csrf", "")
    supplied = request.form.get("csrf_token", "")
    if not expected or not supplied:
        return False
    return hmac.compare_digest(str(expected), str(supplied))


def _is_admin_authenticated() -> bool:
    if not _is_admin_configured():
        return False
    if not session.get("admin_ok"):
        return False
    exp = float(session.get("admin_exp") or 0)
    if time.time() > exp:
        session.pop("admin_ok", None)
        session.pop("admin_exp", None)
        return False
    return True


# ---------------------------------------------------------------------------
# Monthly Render outbound bandwidth lookup (read-only, cached)
# ---------------------------------------------------------------------------


def _format_bandwidth_gb(gb: float) -> str:
    if gb >= 1:
        return f"{gb:.2f} GB"
    mb = gb * 1000.0
    if mb >= 1:
        return f"{mb:.0f} MB"
    return "0 MB"


def _compute_bandwidth_summary(used_bytes: int, limit_gb: float, month_label: str) -> dict:
    used_gb = max(0.0, used_bytes / 1e9)
    remaining_gb = max(0.0, limit_gb - used_gb)
    percent = min(100.0, (used_gb / limit_gb) * 100.0) if limit_gb > 0 else 0.0
    return {
        "used_bytes": int(max(0, used_bytes)),
        "used_gb": used_gb,
        "remaining_gb": remaining_gb,
        "limit_gb": limit_gb,
        "percent": round(percent, 1),
        "used_label": _format_bandwidth_gb(used_gb),
        "remaining_label": _format_bandwidth_gb(remaining_gb),
        "limit_label": f"{limit_gb:g} GB",
        "month_label": month_label,
        "low": remaining_gb <= (limit_gb * 0.15),
    }


def fetch_render_bandwidth(now_dt: Optional[datetime] = None) -> Optional[dict]:
    """Query Render's monthly outbound bandwidth API (returns None if unconfigured/unavailable)."""
    api_key = os.getenv("RENDER_API_KEY", "").strip()
    service_id = os.getenv("RENDER_SERVICE_ID", "").strip()
    if not api_key or not service_id:
        return None

    now_ts = time.time()
    with _BANDWIDTH_LOCK:
        cached = _BANDWIDTH_CACHE.get("data")
        if now_ts < float(_BANDWIDTH_CACHE.get("expires_at") or 0.0):
            return cached

    current = now_dt or datetime.now(timezone.utc)
    month_start = current.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    query = urllib.parse.urlencode(
        {
            "startTime": month_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "endTime": current.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "resource": service_id,
        }
    )
    req = urllib.request.Request(
        f"{RENDER_BANDWIDTH_API}?{query}",
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="GET",
    )
    summary: Optional[dict] = None
    try:
        with urllib.request.urlopen(req, timeout=4) as resp:
            if resp.status == 200:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
                total_bytes = 0
                if isinstance(payload, list):
                    for series in payload:
                        if not isinstance(series, dict):
                            continue
                        for point in series.get("values") or []:
                            if not isinstance(point, dict):
                                continue
                            raw_val = point.get("bytes", point.get("value", 0))
                            try:
                                total_bytes += int(raw_val)
                            except (TypeError, ValueError):
                                continue
                summary = _compute_bandwidth_summary(
                    total_bytes,
                    BANDWIDTH_LIMIT_GB,
                    current.strftime("%B %Y"),
                )
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        # Keep previous cached value briefly if Render API hiccups.
        summary = cached

    ttl = BANDWIDTH_CACHE_TTL_SECONDS if summary is not None else 60
    with _BANDWIDTH_LOCK:
        _BANDWIDTH_CACHE["data"] = summary
        _BANDWIDTH_CACHE["expires_at"] = now_ts + ttl
    return summary


def redact_error(message: str) -> str:
    """Strip URLs, headers, tokens, cookies, and internal filesystem paths."""
    text = str(message or "").strip()
    text = re.sub(r"https?://\S+", "[url]", text)
    text = re.sub(
        r"(?i)(cookie|set-cookie|authorization|password|token|proxy|sapisid|login_info|hsid|ssid|sid)[:=]\s*\S+",
        "[redacted]",
        text,
    )
    text = re.sub(r"[A-Za-z]:\\[^\s\"']+", "[path]", text)
    text = re.sub(r"/(?:tmp|var|home|app|usr|opt)/[^\s\"']+", "[path]", text)
    return text[:400]


def friendly_ytdlp_error(
    stderr: str,
    stdout: str,
    mode: str,
    quality: Optional[int],
    used_cookies: bool = False,
) -> str:
    combined = (stderr + "\n" + stdout).lower()
    raw_lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
    error_lines = [ln for ln in raw_lines if ln.upper().startswith("ERROR:")]
    detail = redact_error(error_lines[-1] if error_lines else (raw_lines[-1] if raw_lines else ""))

    if "larger than max-filesize" in combined or "file is larger than" in combined:
        return f"This file exceeds the server's {MAX_FILESIZE_MB} MB limit. Try a lower resolution."
    if "requested format is not available" in combined:
        if mode == "video" and quality:
            return (
                f"No video-only stream is available at or below {quality}p for this link. "
                "Try Video + Audio or a different resolution."
            )
        if quality:
            return f"No stream is available at or below {quality}p for this link. Try another quality."
        return "The requested format is not available for this link."
    if "sign in to confirm" in combined or "not a bot" in combined:
        if used_cookies:
            return (
                "The source site still blocked the request with the uploaded cookies. "
                "Your cookies.txt may be expired or missing the required session cookies."
            )
        return (
            "The source site blocked this server request with a bot/sign-in check. "
            "If the normal download does not work, expand 'Optional: Download with cookies' below "
            "and attach a temporary cookies.txt file (it is deleted immediately after)."
        )
    if "this content isn't available" in combined or "page needs to be reloaded" in combined:
        hint = (
            " YouTube often shows this when cookies are expired, rotated, or used from a datacenter IP."
            if used_cookies
            else ""
        )
        return f"The source site did not serve this media.{hint}" + (f" ({detail})" if detail else "")
    if "private video" in combined or "login" in combined or "members-only" in combined or "age-restricted" in combined:
        if used_cookies:
            return (
                "The uploaded cookies did not grant access to this media. "
                "Check that the cookies are current and authorized."
                + (f" ({detail})" if detail else "")
            )
        return (
            "This media requires sign-in or is restricted. "
            "You can optionally upload a temporary cookies.txt below for media your account can view."
        )
    if "unsupported url" in combined:
        return "This URL is not supported by yt-dlp."
    if "video unavailable" in combined or "has been removed" in combined or "http error 404" in combined:
        base_msg = "The media is unavailable or has been removed."
        if used_cookies:
            base_msg = (
                "The source site reported this media as unavailable "
                "(this can also happen if uploaded cookies are stale, mismatched, or blocked from the server IP)."
            )
        return base_msg + (f" ({detail})" if detail else "")
    if "timed out" in combined or "timeout" in combined:
        return "The source site timed out. Please try again later."
    if "429" in combined or "too many requests" in combined or "rate limit" in combined:
        return "The source site is rate-limiting requests. Please wait and try again."
    if "ffmpeg" in combined:
        return "FFmpeg is required to process or merge this selection on the server."

    return f"Download failed: {detail or 'Download failed.'}"


# ---------------------------------------------------------------------------
# yt-dlp format & command builder
# ---------------------------------------------------------------------------


def build_format_selector(mode: str, quality: Optional[int], has_ffmpeg: bool) -> str:
    """Return a strict yt-dlp -f expression for the requested mode and cap."""
    if mode == "audio":
        return "ba/b"
    if quality is None:
        raise ValueError("Resolution is required for video downloads.")
    if mode == "video":
        return (
            f"bv[height<={quality}][ext=mp4]/"
            f"bv[height<={quality}]/"
            f"bv[width<={quality}][ext=mp4]/"
            f"bv[width<={quality}]"
        )
    # mode == "both"
    if has_ffmpeg:
        return (
            f"bv[height<={quality}][ext=mp4][vcodec^=avc]+ba[ext=m4a]/"
            f"bv[height<={quality}][ext=mp4]+ba[ext=m4a]/"
            f"bv[height<={quality}]+ba/"
            f"b[height<={quality}]/"
            f"bv[width<={quality}][ext=mp4][vcodec^=avc]+ba[ext=m4a]/"
            f"bv[width<={quality}][ext=mp4]+ba[ext=m4a]/"
            f"bv[width<={quality}]+ba/"
            f"b[width<={quality}]"
        )
    return f"b[height<={quality}]/b[width<={quality}]"


def build_ytdlp_command(
    ytdlp_cmd: list[str],
    url: str,
    mode: str,
    quality: Optional[int],
    audio_format: str,
    job_dir: Path,
    ffmpeg_path: Optional[str],
    cookies_path: Optional[Path] = None,
) -> list[str]:
    """Construct a safe argument list (never uses a shell)."""
    out_dir = job_dir / "out"
    has_ffmpeg = bool(ffmpeg_path)
    cookie_args = ["--cookies", str(cookies_path)] if cookies_path is not None else ["--no-cookies"]
    cmd = list(ytdlp_cmd) + [
        "--ignore-config",
        "--no-config-locations",
        "--no-plugin-dirs",
        "--no-cache-dir",
        *cookie_args,
        "--no-cookies-from-browser",
        "--no-playlist",
        "--playlist-end", "1",
        "--no-warnings",
        "--no-color",
        "--no-progress",
        "--no-overwrites",
        "--no-part",
        "--windows-filenames",
        "--socket-timeout", "20",
        "--retries", "2",
        "--fragment-retries", "2",
        "--max-filesize", f"{MAX_FILESIZE_MB}M",
        "--encoding", "utf-8",
        "--no-write-info-json",
        "--no-write-thumbnail",
        "--no-write-subs",
        "--no-write-auto-subs",
        "--no-write-description",
        "--no-simulate",
        "--print", "before_dl:TITLE|%(title)s",
        "--print", "after_move:FILE|%(filepath)s",
        "-f", build_format_selector(mode, quality, has_ffmpeg),
        "-P", str(out_dir),
        "-o", "media.%(ext)s",
    ]
    if ffmpeg_path:
        cmd += ["--ffmpeg-location", ffmpeg_path]
    if shutil.which("deno"):
        cmd += ["--js-runtimes", "deno"]
    elif shutil.which("node"):
        cmd += ["--js-runtimes", "node"]
    if mode == "audio" and audio_format != "best":
        cmd += ["-x", "--audio-format", audio_format]
    cmd += ["--", url]
    return cmd


def _terminate_process_tree(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            proc.terminate()
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        proc.wait(timeout=3)
    except Exception:
        try:
            if os.name == "nt":
                proc.kill()
            else:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            pass
        try:
            proc.wait(timeout=2)
        except Exception:
            pass


def run_ytdlp_download(
    url: str,
    mode: str,
    quality: Optional[int],
    audio_format: str,
    job_dir: Path,
    cookies_path: Optional[Path] = None,
) -> tuple[Path, str]:
    """Execute yt-dlp inside job_dir and return (output_file, title)."""
    ytdlp_cmd = find_ytdlp_cmd()
    if not ytdlp_cmd:
        raise RuntimeError("yt-dlp is not installed on this server.")
    ffmpeg_path = find_ffmpeg_path()

    cmd = build_ytdlp_command(
        ytdlp_cmd=ytdlp_cmd,
        url=url,
        mode=mode,
        quality=quality,
        audio_format=audio_format,
        job_dir=job_dir,
        ffmpeg_path=ffmpeg_path,
        cookies_path=cookies_path,
    )

    # Trap any yt-dlp/ffmpeg scratch or cache files strictly inside job_dir.
    env = os.environ.copy()
    env["TMPDIR"] = str(job_dir)
    env["TEMP"] = str(job_dir)
    env["TMP"] = str(job_dir)
    env["XDG_CACHE_HOME"] = str(job_dir / ".cache")
    env["PYTHONUTF8"] = "1"

    popen_kwargs: dict = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "stdin": subprocess.DEVNULL,
        "env": env,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = _NO_WINDOW_FLAG
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    try:
        stdout_b, stderr_b = proc.communicate(timeout=DOWNLOAD_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        _terminate_process_tree(proc)
        try:
            proc.communicate(timeout=2)
        except Exception:
            pass
        raise RuntimeError(
            f"Download timed out after {DOWNLOAD_TIMEOUT_SECONDS} seconds. Try a lower resolution."
        ) from exc

    stdout = stdout_b.decode("utf-8", "replace")
    stderr = stderr_b.decode("utf-8", "replace")

    if proc.returncode != 0:
        raise RuntimeError(
            friendly_ytdlp_error(stderr, stdout, mode, quality, used_cookies=cookies_path is not None)
        )

    title = "media"
    reported_path: Optional[Path] = None
    for line in stdout.splitlines():
        if line.startswith("TITLE|") and title == "media":
            candidate_title = line[6:].strip()
            if candidate_title and candidate_title != "NA":
                title = candidate_title
        elif line.startswith("FILE|"):
            raw = line[5:].strip()
            if raw:
                reported_path = Path(raw)

    out_dir = (job_dir / "out").resolve()
    final_path = _resolve_output_file(out_dir, reported_path)
    if final_path is None:
        if "max-filesize" in (stdout + stderr).lower() or "larger than" in (stdout + stderr).lower():
            raise RuntimeError(
                f"This file exceeds the server's {MAX_FILESIZE_MB} MB limit. Try a lower resolution."
            )
        raise RuntimeError("No output file was produced. The media may not support this selection.")

    max_bytes = MAX_FILESIZE_MB * 1024 * 1024
    if final_path.stat().st_size > max_bytes:
        raise RuntimeError(
            f"The combined file exceeds the server's {MAX_FILESIZE_MB} MB limit. Try a lower resolution."
        )
    if final_path.stat().st_size == 0:
        raise RuntimeError("The downloaded file was empty. Please try again.")

    return final_path, title


def _resolve_output_file(out_dir: Path, reported_path: Optional[Path]) -> Optional[Path]:
    ignored_suffixes = (".part", ".ytdl", ".temp")
    if reported_path is not None:
        try:
            resolved = reported_path.resolve()
            resolved.relative_to(out_dir)
            if resolved.is_file() and not resolved.name.lower().endswith(ignored_suffixes):
                return resolved
        except (ValueError, OSError):
            pass

    candidates = [
        p.resolve()
        for p in out_dir.iterdir()
        if p.is_file() and not p.name.lower().endswith(ignored_suffixes)
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_size)


# ---------------------------------------------------------------------------
# Flask application
# ---------------------------------------------------------------------------


def create_app() -> Flask:
    app = Flask(__name__)
    # Allow form fields plus an optional cookies.txt upload (validated <= 512 KB).
    app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024
    app.secret_key = os.getenv("ADMIN_SECRET_KEY") or secrets.token_hex(32)
    app.config["SESSION_COOKIE_NAME"] = "ytdlp_admin"
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = (
        os.getenv("SESSION_COOKIE_SECURE", "true" if os.getenv("RENDER") else "false").lower() == "true"
    )

    # Clean any leftovers from an earlier unclean shutdown and seed optional env cookies.
    sweep_stale_dirs(max_age_seconds=0)
    _seed_shared_cookies_from_env()

    @app.after_request
    def apply_security_headers(response: Response) -> Response:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self'; "
            "form-action 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'"
        )
        return response

    def render_home(
        *,
        error: str = "",
        url_value: str = "",
        mode_value: str = "both",
        quality_value: str = "720",
        audio_format_value: str = "best",
        status_code: int = 200,
    ) -> tuple[str, int]:
        has_ffmpeg = bool(find_ffmpeg_path())
        return (
            render_template(
                "index.html",
                error=error,
                url_value=url_value,
                mode_value=mode_value if mode_value in ALLOWED_MODES else "both",
                quality_value=quality_value if quality_value in {str(q) for q in ALLOWED_QUALITIES} else "720",
                audio_format_value=audio_format_value if audio_format_value in ALLOWED_AUDIO_FORMATS else "best",
                qualities=ALLOWED_QUALITIES,
                has_ffmpeg=has_ffmpeg,
                max_filesize_mb=MAX_FILESIZE_MB,
                download_token=secrets.token_hex(8),
                bandwidth=fetch_render_bandwidth(),
            ),
            status_code,
        )

    def render_admin(
        *,
        error: str = "",
        notice: str = "",
        status_code: int = 200,
    ) -> tuple[str, int]:
        configured = _is_admin_configured()
        authenticated = _is_admin_authenticated() if configured else False
        return (
            render_template(
                "admin.html",
                configured=configured,
                authenticated=authenticated,
                csrf_token=_get_or_create_csrf(),
                error=error,
                notice=notice,
                cookie_status=_get_shared_cookies_status() if authenticated else None,
                max_cookies_kb=MAX_COOKIES_BYTES // 1024,
                env_seed_set=bool(os.getenv("YTDLP_COOKIES_B64", "").strip()),
            ),
            status_code,
        )

    @app.get("/")
    def index():
        return render_home()

    @app.get("/admin")
    def admin():
        if not _is_admin_configured():
            return render_admin(status_code=503)
        notice_code = request.args.get("notice", "")
        notice_map = {
            "saved": "Cookies uploaded and activated for all downloads.",
            "deleted": "Saved cookies were overwritten and deleted from the server.",
            "logged_out": "Signed out of the admin page.",
        }
        return render_admin(notice=notice_map.get(notice_code, ""))

    @app.post("/admin/login")
    def admin_login():
        if not _is_admin_configured():
            return render_admin(status_code=503)
        if not _verify_csrf():
            return render_admin(error="Session expired or invalid request token. Please try again.", status_code=403)
        client_key = _client_ip_key()
        if _is_login_rate_limited(client_key):
            return render_admin(
                error="Too many failed sign-in attempts. Please wait 15 minutes and try again.",
                status_code=429,
            )
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        if not _verify_admin_credentials(username, password):
            _record_login_failure(client_key)
            return render_admin(error="Invalid username or password.", status_code=401)

        _clear_login_failures(client_key)
        session.clear()
        session["admin_ok"] = True
        session["admin_exp"] = time.time() + ADMIN_SESSION_TTL_SECONDS
        session["csrf"] = secrets.token_hex(32)
        return redirect(url_for("admin"))

    @app.post("/admin/logout")
    def admin_logout():
        if not _verify_csrf():
            return render_admin(error="Invalid request token. Please refresh and try again.", status_code=403)
        session.clear()
        return redirect(url_for("admin", notice="logged_out"))

    @app.post("/admin/cookies")
    def admin_upload_cookies():
        if not _is_admin_configured():
            return render_admin(status_code=503)
        if not _is_admin_authenticated():
            return render_admin(error="Please sign in first.", status_code=401)
        if not _verify_csrf():
            return render_admin(error="Invalid request token. Please refresh and try again.", status_code=403)
        uploaded = request.files.get("cookies_file")
        if not uploaded or not (uploaded.filename or "").strip():
            return render_admin(error="Please choose a Netscape cookies.txt file to upload.", status_code=400)
        try:
            raw_cookies = uploaded.read(MAX_COOKIES_BYTES + 1)
            _save_shared_cookies(raw_cookies, source="Admin upload")
        except ValueError as exc:
            return render_admin(error=str(exc), status_code=400)
        except OSError:
            return render_admin(error="Could not save the cookies file on the server.", status_code=500)
        return redirect(url_for("admin", notice="saved"))

    @app.post("/admin/cookies/delete")
    def admin_delete_cookies():
        if not _is_admin_configured():
            return render_admin(status_code=503)
        if not _is_admin_authenticated():
            return render_admin(error="Please sign in first.", status_code=401)
        if not _verify_csrf():
            return render_admin(error="Invalid request token. Please refresh and try again.", status_code=403)
        _delete_shared_cookies()
        return redirect(url_for("admin", notice="deleted"))

    @app.get("/health")
    def health():
        with _ACTIVE_LOCK:
            active_count = len(_ACTIVE_DIRS)
        return jsonify(
            {
                "status": "ok",
                "yt_dlp": bool(find_ytdlp_cmd()),
                "ffmpeg": bool(find_ffmpeg_path()),
                "deno": bool(shutil.which("deno")),
                "storage_policy": "ephemeral-immediate-delete",
                "active_downloads": active_count,
                "max_filesize_mb": MAX_FILESIZE_MB,
            }
        )

    @app.post("/download")
    def download():
        raw_url = request.form.get("url", "")
        raw_mode = request.form.get("mode", "both")
        raw_quality = request.form.get("quality", "720")
        raw_audio_fmt = request.form.get("audio_format", "best")
        raw_token = request.form.get("download_token", "")
        safe_token = raw_token if re.fullmatch(r"[a-f0-9]{8,32}", raw_token) else ""

        has_ffmpeg = bool(find_ffmpeg_path())
        cookies_bytes = b""
        try:
            url = validate_public_url(raw_url, resolve_dns=True)
            mode, quality, audio_format = validate_options(
                raw_mode, raw_quality, raw_audio_fmt, has_ffmpeg=has_ffmpeg
            )
            uploaded = request.files.get("cookies_file")
            if uploaded and (uploaded.filename or "").strip():
                raw_cookies = uploaded.read(MAX_COOKIES_BYTES + 1)
                cookies_bytes = validate_cookies_bytes(raw_cookies)
        except ValueError as exc:
            return render_home(
                error=str(exc),
                url_value=raw_url.strip(),
                mode_value=raw_mode,
                quality_value=raw_quality,
                audio_format_value=raw_audio_fmt,
                status_code=400,
            )

        if not _DOWNLOAD_SLOTS.acquire(blocking=False):
            return render_home(
                error="The server is currently busy handling other downloads. Please try again in a moment.",
                url_value=url,
                mode_value=mode,
                quality_value=str(quality or 720),
                audio_format_value=audio_format,
                status_code=429,
            )

        slot_lock = threading.Lock()
        slot_released = {"flag": False}

        def release_slot() -> None:
            with slot_lock:
                if slot_released["flag"]:
                    return
                slot_released["flag"] = True
            _DOWNLOAD_SLOTS.release()

        try:
            job_dir = create_job_dir()
        except OSError:
            release_slot()
            return render_home(
                error="Could not allocate temporary storage on the server.",
                url_value=url,
                mode_value=mode,
                quality_value=str(quality or 720),
                audio_format_value=audio_format,
                status_code=500,
            )

        cleanup = make_cleanup_callback(job_dir, release_slot)

        cookies_path: Optional[Path] = None
        try:
            if cookies_bytes:
                cookies_path = write_ephemeral_cookies(job_dir, cookies_bytes)
                cookies_bytes = b""
            else:
                # Copy admin-managed cookies into job_dir so concurrent runs never corrupt the master file.
                cookies_path = _load_shared_cookies_into_job(job_dir)
            output_path, title = run_ytdlp_download(
                url=url,
                mode=mode,
                quality=quality,
                audio_format=audio_format,
                job_dir=job_dir,
                cookies_path=cookies_path,
            )
            # Shred per-job cookies copy immediately once yt-dlp exits, even before streaming finishes.
            if cookies_path is not None:
                _shred_file(cookies_path)
            file_size = output_path.stat().st_size
            file_handle = output_path.open("rb")
        except Exception as exc:
            cleanup()
            return render_home(
                error=redact_error(str(exc)),
                url_value=url,
                mode_value=mode,
                quality_value=str(quality or 720),
                audio_format_value=audio_format,
                status_code=502,
            )

        download_name = build_download_filename(title, output_path.suffix, mode, quality)
        mime_type = mimetypes.guess_type(output_path.name)[0] or "application/octet-stream"

        def stream_and_purge():
            try:
                while True:
                    chunk = file_handle.read(STREAM_CHUNK_BYTES)
                    if not chunk:
                        break
                    yield chunk
            finally:
                # Close handle BEFORE deleting on Windows, then wipe entire job_dir.
                try:
                    file_handle.close()
                finally:
                    cleanup()

        response = Response(stream_and_purge(), mimetype=mime_type, direct_passthrough=True)
        response.headers["Content-Disposition"] = build_content_disposition(download_name)
        response.headers["Content-Length"] = str(file_size)
        if safe_token:
            # Non-persistent client-side completion signal so the UI resets cleanly.
            response.set_cookie(
                "dl_done",
                safe_token,
                max_age=30,
                samesite="Lax",
                path="/",
                secure=request.is_secure or request.headers.get("X-Forwarded-Proto") == "https",
            )
        # Belt-and-suspenders: runs even if the WSGI server aborts before iterating.
        response.call_on_close(cleanup)
        return response

    @app.errorhandler(413)
    def handle_too_large(_err):
        return render_home(error="Request payload is too large.", status_code=413)

    return app


app = create_app()

if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8080"))
    try:
        from waitress import serve
    except ImportError:
        app.run(host=host, port=port, threaded=True)
    else:
        serve(app, host=host, port=port, threads=8)
