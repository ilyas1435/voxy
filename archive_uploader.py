#!/usr/bin/env python3
"""Archive.org S3-style uploader (config, planning, streaming, and task state).

This module is intentionally independent of Telegram/PTB so bot handlers can use
it cleanly and it can be tested in isolation.
"""

import asyncio
import inspect
import json
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import quote

try:
    import aiohttp
except ImportError:  # pragma: no cover - runtime environment has aiohttp
    aiohttp = None


CONFIG_FILE_NAME = "archive_config.json"
DEFAULT_CONFIG = {
    "access_key": "",
    "secret_key": "",
    "default_collection": "opensource",
    "default_creator": "",
    "default_language": "ara",
    "default_subject": "",
    "description_template": "Uploaded via Telegram Bot",
}
MAX_CONCURRENCY = 3
CHUNK_SIZE = 1024 * 1024
S3_BASE_URL = "https://s3.us.archive.org"
DETAILS_BASE_URL = "https://archive.org/details"

MEDIATYPE_EXTENSIONS = {
    "movies": {
        ".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".mpg", ".mpeg",
        ".wmv", ".flv", ".ts", ".3gp", ".ogv",
    },
    "audio": {
        ".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac", ".opus", ".wma",
        ".aiff", ".aif", ".alac",
    },
    "texts": {
        ".txt", ".pdf", ".epub", ".doc", ".docx", ".rtf", ".odt", ".md",
        ".djvu", ".html", ".htm", ".tex", ".csv",
    },
    "software": {
        ".exe", ".msi", ".deb", ".rpm", ".apk", ".dmg", ".iso", ".pkg",
        ".app", ".bin", ".jar",
    },
    "image": {
        ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".svg", ".tif",
        ".tiff", ".ico", ".heic",
    },
    "data": {
        ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".json",
        ".xml", ".yaml", ".yml", ".db", ".sqlite",
    },
}


class UploadCancelled(Exception):
    """Raised inside a streaming upload when the user cancels a batch."""


def config_path(base_dir=None):
    """Return the path to archive_config.json (next to the bot by default)."""
    base = base_dir or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, CONFIG_FILE_NAME)


def normalize_config(raw):
    """Fill missing config keys with defaults, preserving supplied values."""
    cfg = dict(DEFAULT_CONFIG)
    if isinstance(raw, dict):
        for key in DEFAULT_CONFIG:
            if key in raw and raw[key] is not None:
                cfg[key] = str(raw[key])
    return cfg


def load_config(base_dir=None):
    """Load archive_config.json, falling back to defaults if absent/invalid."""
    try:
        with open(config_path(base_dir), "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError, TypeError):
        return dict(DEFAULT_CONFIG)
    return normalize_config(raw)


def save_config(config, base_dir=None):
    """Write archive_config.json atomically with owner-only permissions."""
    path = config_path(base_dir)
    cfg = normalize_config(config)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    return path


def config_has_credentials(config):
    """True when both Archive.org S3 keys look configured."""
    if not isinstance(config, dict):
        return False
    access = str(config.get("access_key") or "").strip()
    secret = str(config.get("secret_key") or "").strip()
    return bool(access and secret and not access.startswith("PUT_") and not secret.startswith("PUT_"))


def save_credentials(access_key, secret_key, base_dir=None):
    """Save Archive.org credentials while keeping other config defaults."""
    access = str(access_key or "").strip()
    secret = str(secret_key or "").strip()
    if not access or not secret:
        raise ValueError("access_key and secret_key are required")
    cfg = load_config(base_dir)
    cfg["access_key"] = access
    cfg["secret_key"] = secret
    save_config(cfg, base_dir)
    return cfg


def parse_file_selection(text, count):
    """Parse '1' or '1, 3' into zero-based unique indices (validated)."""
    if not isinstance(text, str) or count <= 0:
        raise ValueError("empty selection")
    cleaned = text.replace("،", ",").strip()
    if not cleaned:
        raise ValueError("empty selection")
    result = []
    seen = set()
    for part in cleaned.split(","):
        token = part.strip()
        if not token or not token.isdigit():
            raise ValueError("invalid number")
        number = int(token)
        if number < 1 or number > count:
            raise ValueError("out of range")
        idx = number - 1
        if idx not in seen:
            result.append(idx)
            seen.add(idx)
    if not result:
        raise ValueError("empty selection")
    return result


def guess_mediatype(filename):
    """Auto-detect Archive.org mediatype from the file extension."""
    ext = os.path.splitext(str(filename or ""))[1].lower()
    for mediatype, extensions in MEDIATYPE_EXTENSIONS.items():
        if ext in extensions:
            return mediatype
    return "data"


def encode_metadata_value(value):
    """Encode non-ASCII x-archive-meta values as uri(URL_ENCODED_STRING)."""
    if value is None:
        return ""
    text = str(value)
    if not text:
        return ""
    try:
        text.encode("ascii")
        return text
    except UnicodeEncodeError:
        return f"uri({quote(text, safe='')})"


def sanitize_identifier_base(filename):
    """Build a lowercase ASCII base suitable for an Archive.org identifier."""
    stem = os.path.splitext(os.path.basename(str(filename or "")))[0]
    cleaned = stem.lower()
    cleaned = re.sub(r"[^a-z0-9]+", "-", cleaned)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-")
    if not cleaned:
        cleaned = "telegram-upload"
    return cleaned


def generate_identifier(filename, existing_ids=None, timestamp=None):
    """Generate a valid unique identifier ending with a compact timestamp."""
    existing = set(existing_ids or [])
    if timestamp is None:
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    else:
        timestamp = str(timestamp)
    suffix = f"-{timestamp}"
    base = sanitize_identifier_base(filename)
    max_base_len = max(1, 100 - len(suffix))
    base = base[:max_base_len].rstrip("-") or "item"
    identifier = f"{base}{suffix}"
    if len(identifier) < 5:
        identifier = f"item-{identifier}"
    candidate = identifier[:100]
    counter = 2
    while candidate in existing:
        extra = f"-{counter}"
        candidate = f"{base[:max(1, 100 - len(suffix) - len(extra))].rstrip('-')}{suffix}{extra}"[:100]
        counter += 1
    return candidate


def upload_url(identifier, filename):
    """Return the Archive.org S3 PUT URL for one file in an item."""
    encoded_name = quote(os.path.basename(str(filename)), safe="")
    return f"{S3_BASE_URL}/{identifier}/{encoded_name}"


def build_upload_headers(config, filename, size, queue_derive=0, title=None):
    """Build per-file Archive.org S3 headers, encoding non-ASCII metadata."""
    cfg = normalize_config(config)
    filename = os.path.basename(str(filename))
    title = filename if title is None else title
    headers = {
        "Authorization": f"LOW {cfg['access_key']}:{cfg['secret_key']}",
        "x-archive-auto-make-bucket": "1",
        "x-archive-size-hint": str(int(size)),
        "x-archive-queue-derive": "1" if queue_derive else "0",
        "x-archive-meta-mediatype": encode_metadata_value(guess_mediatype(filename)),
        "x-archive-meta-title": encode_metadata_value(title),
        "Content-Length": str(int(size)),
        "Content-Type": "application/octet-stream",
    }
    optional_meta = {
        "collection": cfg.get("default_collection", ""),
        "creator": cfg.get("default_creator", ""),
        "language": cfg.get("default_language", ""),
        "subject": cfg.get("default_subject", ""),
        "description": cfg.get("description_template", ""),
    }
    for key, value in optional_meta.items():
        encoded = encode_metadata_value(value)
        if encoded:
            headers[f"x-archive-meta-{key}"] = encoded
    return headers


def format_bytes(size):
    """Human-readable byte size for upload status lines."""
    try:
        value = float(size)
    except (TypeError, ValueError):
        value = 0.0
    if value < 1024:
        return f"{int(value)} B"
    if value < 1024 * 1024:
        return f"{value / 1024:.1f} KB"
    if value < 1024 * 1024 * 1024:
        return f"{value / (1024 * 1024):.1f} MB"
    return f"{value / (1024 * 1024 * 1024):.2f} GB"


def format_speed(bytes_per_second):
    """Format upload speed as MB/s or KB/s."""
    try:
        value = max(0.0, float(bytes_per_second))
    except (TypeError, ValueError):
        value = 0.0
    if value >= 1024 * 1024:
        return f"{value / (1024 * 1024):.1f} MB/s"
    return f"{value / 1024:.1f} KB/s"


def format_eta(seconds):
    """Format estimated remaining upload time compactly."""
    if seconds is None:
        return "--"
    try:
        value = max(0, int(round(float(seconds))))
    except (TypeError, ValueError):
        return "--"
    hours, rem = divmod(value, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def build_batch_plan(file_paths, config, existing_ids=None, timestamp=None):
    """Validate selected files and prepare identifier/metadata/upload tasks."""
    paths = [os.path.abspath(str(p)) for p in file_paths]
    if not paths:
        raise ValueError("no files selected")
    files = []
    for path in paths:
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        size = os.path.getsize(path)
        if size <= 0:
            raise ValueError(f"empty file: {os.path.basename(path)}")
        files.append({"path": path, "filename": os.path.basename(path), "size": size})

    cfg = normalize_config(config)
    first_name = files[0]["filename"]
    identifier = generate_identifier(
        first_name, existing_ids=existing_ids, timestamp=timestamp
    )
    mediatype = guess_mediatype(first_name)
    title = first_name
    batch = {
        "id": identifier,
        "identifier": identifier,
        "mediatype": mediatype,
        "title": title,
        "status": "queued",
        "created_at": time.time(),
        "started_monotonic": time.monotonic(),
        "cancel_event": asyncio.Event(),
        "files": [],
        "upload_tasks": [],
        "error": "",
        "task": None,
        "_config": cfg,
    }
    total_files = len(files)
    for index, info in enumerate(files):
        metadata = build_upload_headers(
            cfg,
            info["filename"],
            info["size"],
            queue_derive=1 if index == total_files - 1 else 0,
            title=title,
        )
        batch["files"].append({
            "path": info["path"],
            "filename": info["filename"],
            "size": info["size"],
            "uploaded": 0,
            "percent": 0.0,
            "status": "queued",
            "error": "",
            "speed_bps": 0.0,
            "eta_seconds": None,
            "url": upload_url(identifier, info["filename"]),
            "headers": metadata,
        })
    return batch


class ArchiveUploadManager:
    """Track active Archive.org batches and stream files concurrently."""

    def __init__(self, max_concurrency=MAX_CONCURRENCY, session_factory=None):
        self.max_concurrency = max(1, min(int(max_concurrency), 10))
        self._session_factory = session_factory
        self._batches = {}

    def get_batch(self, batch_id):
        return self._batches.get(batch_id)

    def active_batches(self):
        return [
            batch for batch in self._batches.values()
            if batch.get("status") in ("queued", "uploading", "cancelling")
        ]

    def has_active(self):
        return bool(self.active_batches())

    def start_batch(self, file_paths, config=None, base_dir=None, timestamp=None):
        cfg = config if config is not None else load_config(base_dir)
        if not config_has_credentials(cfg):
            raise ValueError("Archive.org credentials are missing")
        existing = set(self._batches.keys())
        batch = build_batch_plan(
            file_paths, cfg, existing_ids=existing, timestamp=timestamp
        )
        batch_id = batch["id"]
        self._batches[batch_id] = batch
        batch["task"] = asyncio.create_task(self._run_batch(batch))
        return batch_id

    async def wait(self, batch_id):
        batch = self.get_batch(batch_id)
        if batch is None:
            return None
        task = batch.get("task")
        if task is not None:
            try:
                await task
            except asyncio.CancelledError:
                pass
        return batch

    def cancel(self, batch_id=None):
        """Cancel one active batch, or all active batches when id is omitted."""
        targets = []
        if batch_id is None:
            targets = self.active_batches()
        else:
            batch = self.get_batch(batch_id)
            if batch is not None and batch.get("status") in ("queued", "uploading", "cancelling"):
                targets = [batch]
        for batch in targets:
            batch["status"] = "cancelled"
            event = batch.get("cancel_event")
            if event is not None:
                event.set()
            for task in list(batch.get("upload_tasks") or []):
                if not task.done():
                    task.cancel()
        return len(targets)

    def _update_progress(self, task_state, uploaded, started_monotonic):
        task_state["uploaded"] = uploaded
        size = task_state["size"]
        task_state["percent"] = min(100.0, (uploaded / size) * 100.0) if size else 0.0
        elapsed = max(0.001, time.monotonic() - started_monotonic)
        speed = uploaded / elapsed
        task_state["speed_bps"] = speed
        if size > uploaded and speed > 0:
            task_state["eta_seconds"] = (size - uploaded) / speed
        elif uploaded >= size:
            task_state["eta_seconds"] = 0
        else:
            task_state["eta_seconds"] = None

    async def _stream_file(self, file_state, cancel_event, started_monotonic):
        path = file_state["path"]
        size = file_state["size"]
        uploaded = 0
        with open(path, "rb") as handle:
            while True:
                if cancel_event.is_set():
                    raise UploadCancelled()
                chunk = await asyncio.to_thread(handle.read, CHUNK_SIZE)
                if not chunk:
                    break
                if cancel_event.is_set():
                    raise UploadCancelled()
                yield chunk
                uploaded += len(chunk)
                # Update after aiohttp consumed the previous chunk so progress,
                # speed, and ETA reflect bytes actually sent over the network.
                self._update_progress(
                    file_state, min(uploaded, size), started_monotonic
                )
                if cancel_event.is_set():
                    raise UploadCancelled()

    async def _upload_file(self, batch, file_state):
        cancel_event = batch["cancel_event"]
        if cancel_event.is_set():
            file_state["status"] = "cancelled"
            return
        file_state["status"] = "uploading"
        started_monotonic = time.monotonic()
        try:
            stream = self._stream_file(file_state, cancel_event, started_monotonic)
            async with batch["_session"].put(
                file_state["url"],
                data=stream,
                headers=file_state["headers"],
            ) as response:
                status = getattr(response, "status", 0)
                body = ""
                try:
                    body = await response.text()
                except Exception:
                    body = ""
                if status < 200 or status >= 300:
                    message = f"HTTP {status}"
                    if body:
                        message += f": {body[:200]}"
                    raise RuntimeError(message)
            if cancel_event.is_set():
                file_state["status"] = "cancelled"
                return
            file_state["uploaded"] = file_state["size"]
            file_state["percent"] = 100.0
            file_state["speed_bps"] = file_state["uploaded"] / max(
                0.001, time.monotonic() - started_monotonic
            )
            file_state["eta_seconds"] = 0
            file_state["status"] = "completed"
        except (UploadCancelled, asyncio.CancelledError):
            file_state["status"] = "cancelled"
            if isinstance(asyncio.current_task(), asyncio.Task) and asyncio.current_task().cancelled():
                raise
        except Exception as exc:
            file_state["status"] = "failed"
            file_state["error"] = f"{type(exc).__name__}: {exc}"

    async def _run_batch(self, batch):
        batch["status"] = "uploading"
        session = None
        try:
            if self._session_factory is not None:
                session = self._session_factory()
            else:
                if aiohttp is None:
                    raise RuntimeError("aiohttp is required for Archive.org uploads")
                timeout = aiohttp.ClientTimeout(total=None, connect=60, sock_read=300)
                session = aiohttp.ClientSession(timeout=timeout)
            batch["_session"] = session
            semaphore = asyncio.Semaphore(self.max_concurrency)

            async def run_one(file_state):
                if batch["cancel_event"].is_set():
                    file_state["status"] = "cancelled"
                    return
                async with semaphore:
                    await self._upload_file(batch, file_state)

            tasks = [asyncio.create_task(run_one(f)) for f in batch["files"]]
            batch["upload_tasks"] = tasks
            await asyncio.gather(*tasks, return_exceptions=True)
        except Exception as exc:
            batch["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            close = getattr(session, "close", None) if session is not None else None
            if close is not None:
                try:
                    result = close()
                    if inspect.isawaitable(result):
                        await result
                except Exception:
                    pass
            if batch["cancel_event"].is_set():
                for file_state in batch["files"]:
                    if file_state["status"] in ("queued", "uploading"):
                        file_state["status"] = "cancelled"
                batch["status"] = "cancelled"
            elif batch["files"] and all(
                f["status"] == "completed" for f in batch["files"]
            ):
                batch["status"] = "completed"
            else:
                batch["status"] = "failed"
                failed = [f for f in batch["files"] if f["status"] == "failed"]
                if not batch["error"] and failed:
                    batch["error"] = failed[0].get("error") or "upload failed"
            batch["finished_at"] = time.time()
            batch.pop("_session", None)

    def format_status_section(self, batch=None):
        """Return the Archive.org section for /status, or '' if inactive."""
        batches = [batch] if batch is not None else self.active_batches()
        if batch is not None:
            if batch.get("status") not in ("queued", "uploading", "cancelling"):
                batches = []
        if not batches:
            return ""
        lines = ["☁️ Archive.org Uploads"]
        for current in batches:
            lines.append(f"📦 {current['identifier']}")
            for file_state in current["files"]:
                status = file_state.get("status")
                filename = file_state.get("filename", "")
                if status == "queued":
                    lines.append(
                        f"⏳ {filename} — 0% • 0 B / "
                        f"{format_bytes(file_state['size'])} • 0.0 KB/s • ETA --"
                    )
                    continue
                if status in ("failed", "cancelled"):
                    label = "فشل" if status == "failed" else "ملغي"
                    lines.append(f"❌ {filename} — {label}")
                    continue
                percent = int(file_state.get("percent", 0))
                uploaded = format_bytes(file_state.get("uploaded", 0))
                total = format_bytes(file_state.get("size", 0))
                speed = format_speed(file_state.get("speed_bps", 0))
                eta = format_eta(file_state.get("eta_seconds"))
                lines.append(
                    f"📤 {filename} — {percent}% • {uploaded} / {total} • "
                    f"{speed} • ETA {eta}"
                )
        return "\n".join(lines)

    def build_status_section(self):
        return self.format_status_section()

    def format_result_message(self, batch_id):
        batch = self.get_batch(batch_id)
        if batch is None:
            return "⚠️ لم يتم العثور على عملية الرفع."
        lines = []
        if batch["status"] == "completed":
            lines.append(f"✅ تم رفع الملفات إلى Archive.org: {batch['identifier']}")
            lines.append(f"🔗 {DETAILS_BASE_URL}/{batch['identifier']}")
        elif batch["status"] == "cancelled":
            lines.append(f"🛑 تم إلغاء الرفع: {batch['identifier']}")
        else:
            lines.append(f"❌ فشل رفع Archive.org: {batch['identifier']}")
            error = batch.get("error") or ""
            if error:
                lines.append(f"⚠️ السبب: {error[:280]}")
            failed = [
                f for f in batch["files"] if f.get("status") == "failed"
            ]
            for item in failed[:5]:
                lines.append(f"• {item['filename']}: {item.get('error', '')[:160]}")
        completed = sum(1 for f in batch["files"] if f.get("status") == "completed")
        lines.append(f"📁 الملفات المكتملة: {completed}/{len(batch['files'])}")
        return "\n".join(lines)


# Shared manager used by the Telegram bot.
default_manager = ArchiveUploadManager()
