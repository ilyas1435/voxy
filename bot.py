#!/usr/bin/env python3
"""Telegram bot front-end for script.py (only the configured chat is accepted)."""

import asyncio
import hashlib
import importlib.util
import json
import os
import re
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo

try:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
except ImportError:
    InlineKeyboardButton = None
    InlineKeyboardMarkup = None

try:
    from telegram.ext import Application, CallbackQueryHandler, MessageHandler, filters
except ImportError:
    Application = None
    CallbackQueryHandler = None
    MessageHandler = None
    filters = None


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPT_PATH = os.path.join(BASE_DIR, "script.py")
CONFIG_PATH = os.path.join(BASE_DIR, "telegram.json")
STATE_FILE_NAME = "bot_state.json"
OUTPUT_ROOT_NAME = "voxy_output"
PACIFIC_TZ = ZoneInfo("America/Los_Angeles")


def _load_archive_uploader():
    """Load archive_uploader.py from the bot directory without relying on sys.path."""
    path = os.path.join(BASE_DIR, "archive_uploader.py")
    spec = importlib.util.spec_from_file_location("voxy_archive_uploader", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"archive_uploader.py not found at {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["voxy_archive_uploader"] = module
    spec.loader.exec_module(module)
    return module


archive_uploader = _load_archive_uploader()


def _load_article_extractor():
    """Load article_extractor.py from the bot directory."""
    path = os.path.join(BASE_DIR, "article_extractor.py")
    spec = importlib.util.spec_from_file_location("voxy_article_extractor", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"article_extractor.py not found at {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["voxy_article_extractor"] = module
    spec.loader.exec_module(module)
    return module


article_extractor = _load_article_extractor()


def _load_translator():
    path = os.path.join(BASE_DIR, "translator.py")
    if not os.path.isfile(path):
        return None
    spec = importlib.util.spec_from_file_location("voxy_translator", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"translator.py not found at {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["voxy_translator"] = module
    spec.loader.exec_module(module)
    return module


translator = _load_translator()


def _load_web_module():
    """Load the optional aiohttp web UI module from the bot directory."""
    path = os.path.join(BASE_DIR, "web.py")
    if not os.path.isfile(path):
        return None
    spec = importlib.util.spec_from_file_location("voxy_web", path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules["voxy_web"] = module
    spec.loader.exec_module(module)
    return module


def caption_wants_translate(text):
    if translator is not None:
        return bool(translator.parse_translate_flag(text)[1])
    import re
    return bool(re.search(r"(?<![\w.])(?:ترجم|tr|t)(?![\w.])", str(text or ""), re.IGNORECASE))


BOT_TOKEN = ""
ALLOWED_CHAT_ID = ""
DOWNLOAD_BASE_URL = ""
_telegram_bot = None


def get_web_notification_target():
    """Return (telegram_bot, chat_id) for web job notifications when connected."""
    telegram_bot = globals().get("_telegram_bot")
    chat_id = str(ALLOWED_CHAT_ID or "").strip()
    if telegram_bot is not None and chat_id:
        return telegram_bot, chat_id
    return None, None

WELCOME_TEXT = (
    "👋 أرسل ملف .txt أو .zip أو رابط مقال (أو عدة روابط مفصولة بفاصلة) "
    "وسأحوّلها إلى صوت وأحفظ الناتج عندي.\n"
    "⚡ أضف now أو 1 بعد الرابط لتنفيذه أولاً ثم استئناف العمل الحالي.\n"
    "📋 /queue أو /status لمتابعة قائمة الانتظار، /files للملفات الجاهزة، "
    "/key لتفاصيل المفاتيح، /clear لمسح المنتظرين، "
    "/clean لحذف الملفات المنتهية والسجل (مع استثناء الجاري والمنتظر)، "
    "/zip لتجميع كل ملفات MP3 المنفردة في ملف ZIP واحد.\n"
    "☁️ /archive_api لضبط مفاتيح Archive.org، /archive لرفع الملفات الجاهزة."
)
UNSUPPORTED_TEXT = "⚠️ أرسل ملف .txt أو .zip أو رابط مقال http(s) فقط."

_processing_lock = None
_running_tasks = set()
_web_runner = None
_job_queue = None
_worker_task = None
_current_job = None
_priority_jobs = []
_paused_jobs = []
_url_ingest_lock = None
_archive_input_state = None

# Run script.py's main() with its own Telegram notifications suppressed, so the
# bot's final summary is the only notification for a bot-triggered job.
SCRIPT_WRAPPER = r'''
import os, sys
script_path = sys.argv[1]
sys.argv = [script_path]
with open(script_path, "r", encoding="utf-8") as f:
    code = compile(f.read(), script_path, "exec")
ns = {"__name__": "voxy_script", "__file__": script_path, "__builtins__": __builtins__}
exec(code, ns)
# Disable script.py's own Telegram integration completely for bot runs.
ns["TELEGRAM_FILE"] = os.devnull
ns["load_telegram_config"] = lambda *a, **k: None
ns["prepare_telegram_config"] = lambda *a, **k: None
ns["send_telegram_message"] = lambda text: False
main_fn = ns.get("main")
if callable(main_fn):
    main_fn()
'''


def load_config(path=None):
    """Read bot_token and chat_id from telegram.json."""
    config_path = path or CONFIG_PATH
    with open(config_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("telegram.json must contain a JSON object")
    token = str(data.get("bot_token") or "").strip()
    chat_id = str(data.get("chat_id") or "").strip()
    if not token or token.startswith("PUT_"):
        raise ValueError("bot_token is missing in telegram.json")
    if not chat_id or chat_id.startswith("PUT_"):
        raise ValueError("chat_id is missing in telegram.json")
    return token, chat_id


def load_download_base_url(path=None):
    """Read the optional download_base_url from telegram.json (empty if unset)."""
    config_path = path or CONFIG_PATH
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, TypeError):
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("download_base_url") or "").strip()


def sanitize_job_name(file_name, allow_batch=True):
    """Return a safe basename for an input job, or None if unsupported."""
    if not isinstance(file_name, str):
        return None
    name = os.path.basename(file_name.replace("\\", "/")).strip()
    if not name or name in (".", ".."):
        return None
    stem, ext = os.path.splitext(name)
    allowed = {".txt", ".zip"}
    if allow_batch:
        allowed.add(article_extractor.MANIFEST_EXTENSION)
    if not stem or ext.lower() not in allowed:
        return None
    return name


def sanitize_upload_name(file_name):
    """Return a safe .txt/.zip basename, or None if the file is not accepted."""
    return sanitize_job_name(file_name, allow_batch=False)


def output_path_for_job(file_name, base_dir=None, translate=False, direct_mp3=False):
    """Expected result path produced by script.py for this input filename."""
    base = base_dir or BASE_DIR
    stem = os.path.splitext(os.path.basename(file_name))[0]
    if translate and not stem.endswith("-ar"):
        stem += "-ar"
    ext = ".mp3" if direct_mp3 else ".zip"
    return os.path.join(base, OUTPUT_ROOT_NAME, stem + ext)


def output_zip_path(file_name, base_dir=None, translate=False):
    """Backward-compatible zip output path helper."""
    return output_path_for_job(
        file_name, base_dir=base_dir, translate=translate, direct_mp3=False
    )


def resolve_output_path(file_name, base_dir=None, translate=False, direct_mp3=False):
    """Return the actual output path, including multipart direct MP3 names."""
    expected = output_path_for_job(
        file_name, base_dir=base_dir, translate=translate, direct_mp3=direct_mp3
    )
    if direct_mp3 and not os.path.isfile(expected):
        stem = expected[:-4]
        folder = os.path.dirname(expected)
        prefix = os.path.basename(stem) + "_part"
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            names = []
        for name in names:
            if name.startswith(prefix) and name.endswith(".mp3"):
                candidate = os.path.join(folder, name)
                if os.path.isfile(candidate):
                    return candidate
    return expected


def was_successful(returncode, log, output_zip):
    if returncode != 0 or not os.path.isfile(output_zip):
        return False
    try:
        if os.path.getsize(output_zip) <= 0:
            return False
    except OSError:
        return False
    text = log or ""
    return ("Completed " in text) or ("Skipped " in text and "already completed" in text)


def format_file_size(size):
    try:
        value = float(size)
    except (TypeError, ValueError):
        return "0 B"
    units = ("B", "KB", "MB", "GB", "TB")
    idx = 0
    while value >= 1024.0 and idx < len(units) - 1:
        value /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(value)} B"
    return f"{value:.2f} {units[idx]}"


def format_elapsed_time(seconds):
    try:
        total = int(max(0.0, float(seconds)))
    except (TypeError, ValueError):
        total = 0
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def format_remaining_time(seconds):
    try:
        total = int(max(0.0, float(seconds)))
    except (TypeError, ValueError):
        total = 0
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}س {minutes}د"
    if minutes:
        return f"{minutes}د"
    return f"{secs}ث"


def load_key_wait_info(base_dir=None, now_ts=None):
    """Return active key-wait info from db.json, or None when not waiting."""
    base = base_dir or BASE_DIR
    db_path = os.path.join(base, "db.json")
    try:
        with open(db_path, "r", encoding="utf-8") as f:
            db = json.load(f)
    except (OSError, ValueError, TypeError):
        return None
    state = db.get("state") if isinstance(db, dict) else None
    if not isinstance(state, dict):
        return None
    try:
        started = float(state.get("wait_started_epoch") or 0)
        reset_at = float(state.get("next_key_reset_at") or 0)
    except (TypeError, ValueError):
        return None
    now = time.time() if now_ts is None else float(now_ts)
    if started <= 0 or reset_at <= now:
        return None
    reset_dt = datetime.fromtimestamp(reset_at, timezone.utc)
    return {
        "reset_at": reset_at,
        "reset_text": reset_dt.strftime("%Y-%m-%d %H:%M UTC"),
        "remaining_seconds": reset_at - now,
        "remaining_text": format_remaining_time(reset_at - now),
    }


def pacific_today(now_ts=None):
    ts = time.time() if now_ts is None else now_ts
    return datetime.fromtimestamp(ts, PACIFIC_TZ).strftime("%Y-%m-%d")


def next_pacific_midnight_epoch(now_ts=None):
    ts = time.time() if now_ts is None else now_ts
    now = datetime.fromtimestamp(ts, PACIFIC_TZ)
    next_day = now.date() + timedelta(days=1)
    midnight = datetime(next_day.year, next_day.month, next_day.day, tzinfo=PACIFIC_TZ)
    return midnight.timestamp()


def format_utc_epoch(epoch):
    try:
        dt = datetime.fromtimestamp(float(epoch), timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M UTC")
    except (TypeError, ValueError, OSError):
        return "غير معروف"


def collect_keys_status(base_dir=None, now_ts=None):
    """Collect per-key status from api_keys.json + db.json without exposing secrets.

    Returns a dict with counts and a list of per-key dicts in file order.
    """
    base = base_dir or BASE_DIR
    keys_path = os.path.join(base, "api_keys.json")
    db_path = os.path.join(base, "db.json")
    try:
        with open(keys_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        keys = data.get("api_keys", []) if isinstance(data, dict) else data
        if not isinstance(keys, list):
            return None
        keys = [k.strip() for k in keys if isinstance(k, str) and k.strip()]
        if not keys:
            return None
        db = {}
        if os.path.isfile(db_path):
            with open(db_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                db = loaded
    except (OSError, ValueError, TypeError):
        return None

    now = time.time() if now_ts is None else float(now_ts)
    today = pacific_today(now)
    settings = db.get("settings") if isinstance(db.get("settings"), dict) else {}
    token_limit = settings.get("token_limit_per_key", 0) or 0
    disabled_raw = settings.get("disabled_key_fingerprints", [])
    disabled_keys = set(disabled_raw) if isinstance(disabled_raw, list) else set()
    records = db.get("keys") if isinstance(db.get("keys"), dict) else {}
    reset_at = next_pacific_midnight_epoch(now)

    items = []
    counts = {"active": 0, "temporarily_unavailable": 0, "invalid_dead": 0}
    for index, key in enumerate(keys, start=1):
        fp = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
        rec = records.get(fp)
        if not isinstance(rec, dict):
            rec = {}
        status = "active"
        until = None
        reason = ""
        if rec.get("invalid"):
            status = "invalid"
            reason = "مفتاح تالف / غير مصرح به"
        elif rec.get("date") != today:
            status = "active"
        else:
            if rec.get("exhausted"):
                try:
                    until = float(rec.get("exhausted_until") or 0)
                except (TypeError, ValueError):
                    until = 0.0
                if until <= 0:
                    until = reset_at
                if now < until:
                    status = "exhausted"
                    reason = "حصة اليوم مستنفدة"
            if status == "active":
                try:
                    cooldown_until = float(rec.get("cooldown_until") or 0)
                except (TypeError, ValueError):
                    cooldown_until = 0.0
                if cooldown_until > now:
                    status = "cooldown"
                    until = cooldown_until
                    reason = "تبريد مؤقت بعد 429"
            if status == "active" and token_limit > 0:
                try:
                    used = float(rec.get("used_tokens_today", 0) or 0)
                except (TypeError, ValueError):
                    used = 0
                if used >= token_limit:
                    status = "token_limit"
                    until = reset_at
                    reason = "بلغ حد التوكنز اليومي"
        disabled = fp in disabled_keys
        if disabled:
            status = "disabled"
            reason = "معطّل يدوياً من الواجهة"
            until = None
        if status == "invalid":
            counts["invalid_dead"] += 1
        elif status == "active":
            counts["active"] += 1
        else:
            counts["temporarily_unavailable"] += 1
        items.append({
            "index": index,
            "fingerprint": fp,
            "disabled": disabled,
            "status": status,
            "reason": reason,
            "until": until,
            "until_text": format_utc_epoch(until) if until else "",
            "remaining_seconds": max(0.0, until - now) if until else 0.0,
            "requests_today": rec.get("requests_today", 0) or 0,
            "tokens_today": rec.get("used_tokens_today", 0) or 0,
        })
    return {
        "total": len(keys),
        "active": counts["active"],
        "temporary_unavailable": counts["temporarily_unavailable"],
        "invalid_dead": counts["invalid_dead"],
        "keys": items,
        "now": now,
    }


def summarize_keys_status(base_dir=None, now_ts=None):
    """Return (active, quota_exhausted, invalid_dead) using script.py's db rules.

    Matches script.py: invalid keys are permanent; exhausted/cooldown/token-limit
    keys are temporarily unavailable and reset with the Pacific quota day.
    """
    info = collect_keys_status(base_dir, now_ts)
    if info is None:
        return None
    return (
        info["active"],
        info["temporary_unavailable"],
        info["invalid_dead"],
    )


def format_hours_until(seconds):
    """Format a remaining duration in Arabic as a rounded-up number of hours."""
    try:
        remaining = max(0.0, float(seconds))
    except (TypeError, ValueError):
        remaining = 0.0
    if remaining < 3600:
        return "بعد أقل من ساعة"
    hours = int(remaining // 3600)
    if remaining % 3600:
        hours += 1
    if hours == 1:
        return "بعد ساعة"
    if hours == 2:
        return "بعد ساعتين"
    if 3 <= hours <= 10:
        return f"بعد {hours} ساعات"
    return f"بعد {hours} ساعة"


def build_keys_message(base_dir=None, now_ts=None):
    info = collect_keys_status(base_dir, now_ts)
    if info is None:
        return "⚠️ تعذر قراءة حالة المفاتيح."
    lines = [
        f"🔑 حالة المفاتيح ({info['total']} مفتاح):",
        f"✅ نشط: {info['active']} | ⏸️ مستنفد مؤقتاً: {info['temporary_unavailable']} | ⛔ تالف: {info['invalid_dead']}",
    ]
    if info["temporary_unavailable"]:
        next_until = None
        for item in info["keys"]:
            if item["status"] in ("exhausted", "cooldown", "token_limit") and item.get("until"):
                if next_until is None or item["until"] < next_until:
                    next_until = item["until"]
        if next_until is not None:
            lines.append(
                f"🔄 التجديد القادم: {format_hours_until(next_until - info['now'])}"
            )
    else:
        lines.append("🔄 التجديد القادم: لا يوجد")
    return "\n".join(lines)

def format_processing_message(file_name, size):
    return f"⏳ جاري معالجة: {file_name} ({format_file_size(size)})"


def format_queued_message(file_name, size, position):
    return f"🕒 في الطابور (رقم {position}): {file_name} ({format_file_size(size)})"


def now_text():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def state_path(base_dir=None):
    return os.path.join(base_dir or BASE_DIR, STATE_FILE_NAME)


def default_state():
    return {"version": 1, "current": None, "queue": [], "paused": [], "files": {}}


def load_state(base_dir=None):
    """Read persistent bot state (current job, queue, completed files)."""
    state = default_state()
    try:
        with open(state_path(base_dir), "r", encoding="utf-8") as f:
            loaded = json.load(f)
    except (OSError, ValueError, TypeError):
        return state
    if not isinstance(loaded, dict):
        return state
    if isinstance(loaded.get("current"), dict):
        state["current"] = loaded["current"]
    if isinstance(loaded.get("queue"), list):
        state["queue"] = [item for item in loaded["queue"] if isinstance(item, dict)]
    if isinstance(loaded.get("paused"), list):
        state["paused"] = [item for item in loaded["paused"] if isinstance(item, dict)]
    if isinstance(loaded.get("files"), dict):
        state["files"] = loaded["files"]
    return state


def save_state(state, base_dir=None):
    path = state_path(base_dir)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def clear_state(base_dir=None):
    path = state_path(base_dir)
    for target in (path, path + ".tmp"):
        try:
            if os.path.exists(target):
                os.remove(target)
        except OSError:
            pass


def serialize_runtime_item(item):
    if not isinstance(item, dict):
        return None
    progress = item.get("progress")
    return {
        "file_name": item.get("file_name", ""),
        "size": item.get("upload_size", 0),
        "chat_id": item.get("chat_id"),
        "message_id": item.get("message_id"),
        "started_at": item.get("started_at", ""),
        "queued_at": item.get("queued_at", ""),
        "priority": bool(item.get("priority")),
        "translate": bool(item.get("translate")),
        "direct_mp3": bool(item.get("direct_mp3")),
        "progress": dict(progress) if isinstance(progress, dict) else None,
    }


PROCESSING_CHUNKS_RE = re.compile(
    r"^\[(\d+)/(\d+)\]\s+Processing\s+(.+?)\s+\((\d+)\s+chunk\(s\)"
)
CHUNK_SAVED_RE = re.compile(r"(?:Saved chunk|Chunk)\s+(\d+)/(\d+)")


def update_progress_from_line(progress, line):
    """Parse one script.py output line into an updated progress dict (or None)."""
    text = (line or "").strip()
    if not text:
        return None
    match = PROCESSING_CHUNKS_RE.match(text)
    if match:
        book_index, book_total, book_name, total = match.groups()
        return {
            "book_index": int(book_index),
            "book_total": int(book_total),
            "book_name": os.path.basename(book_name),
            "done": 0,
            "total": int(total),
            "updated_at": now_text(),
        }
    match = CHUNK_SAVED_RE.search(text)
    if match:
        done, total = (int(match.group(1)), int(match.group(2)))
        updated = dict(progress) if isinstance(progress, dict) else {}
        # Existing chunk lines are replayed on resume; keep progress monotonic
        # for the same book so /status never appears to move backwards.
        if isinstance(progress, dict) and progress.get("total") == total:
            try:
                done = max(done, int(progress.get("done", 0)))
            except (TypeError, ValueError):
                pass
        updated.update({
            "done": done,
            "total": total,
            "updated_at": now_text(),
        })
        return updated
    return None


def format_progress_text(progress):
    if not isinstance(progress, dict):
        return None
    try:
        done = int(progress.get("done", 0))
        total = int(progress.get("total", 0))
    except (TypeError, ValueError):
        return None
    if total <= 0:
        return None
    done = max(0, min(done, total))
    percent = int(done * 100 / total)
    lines = []
    try:
        book_index = int(progress.get("book_index", 1))
        book_total = int(progress.get("book_total", 1))
    except (TypeError, ValueError):
        book_index, book_total = 1, 1
    if book_total > 1:
        book_name = progress.get("book_name") or ""
        prefix = f"📚 الكتاب {book_index}/{book_total}"
        if book_name:
            prefix += f": {book_name}"
        lines.append(prefix)
    lines.append(f"📊 التقدم: {done}/{total} جزء ({percent}%)")
    return "\n".join(lines)


def queue_runtime_items():
    try:
        queued_items = list(get_job_queue()._queue)
    except AttributeError:
        queued_items = []
    items = [item for item in _priority_jobs if isinstance(item, dict)]
    items.extend(item for item in queued_items if isinstance(item, dict))
    return items


def paused_runtime_items():
    """Paused jobs in the order they will resume (most recent first)."""
    return [item for item in reversed(_paused_jobs) if isinstance(item, dict)]


def persist_runtime_state(file_record=None, base_dir=None):
    """Write current/queue runtime snapshot into bot_state.json atomically."""
    state = load_state(base_dir)
    state["current"] = serialize_runtime_item(_current_job) if isinstance(_current_job, dict) else None
    state["queue"] = [serialize_runtime_item(item) for item in queue_runtime_items()]
    state["paused"] = [serialize_runtime_item(item) for item in paused_runtime_items()]
    if file_record is not None:
        file_name, record = file_record
        files = state.setdefault("files", {})
        if not isinstance(files, dict):
            files = {}
            state["files"] = files
        files[file_name] = record
    save_state(state, base_dir)
    return state


def make_file_record(file_name, success, output_zip, log="", base_dir=None, download_base_url=None):
    base = base_dir or BASE_DIR
    if download_base_url is None:
        download_base_url = DOWNLOAD_BASE_URL or load_download_base_url()
    if success:
        try:
            size = os.path.getsize(output_zip)
        except OSError:
            size = 0
        return {
            "file_name": file_name,
            "status": "completed",
            "output": display_output_path(output_zip, base),
            "size": size,
            "download_url": build_download_link(download_base_url, output_zip),
            "error": "",
            "updated_at": now_text(),
        }
    return {
        "file_name": file_name,
        "status": "failed",
        "output": "",
        "size": 0,
        "download_url": "",
        "error": short_error_reason(log),
        "updated_at": now_text(),
    }


def load_pending_from_state(base_dir=None):
    state = load_state(base_dir)
    pending = []
    current = state.get("current")
    if isinstance(current, dict) and current.get("file_name"):
        pending.append(dict(current))
    for item in state.get("paused", []):
        if isinstance(item, dict) and item.get("file_name"):
            pending.append(dict(item))
    for item in state.get("queue", []):
        if isinstance(item, dict) and item.get("file_name"):
            pending.append(dict(item))
    return pending


def list_available_files(base_dir=None, download_base_url=None):
    """Completed outputs from state plus zips/mp3s already in voxy_output/."""
    base = base_dir or BASE_DIR
    if download_base_url is None:
        download_base_url = DOWNLOAD_BASE_URL or load_download_base_url()
    state = load_state(base)
    files_state = state.get("files") if isinstance(state.get("files"), dict) else {}
    entries = []
    seen_paths = set()
    for input_name in sorted(files_state):
        rec = files_state.get(input_name)
        if not isinstance(rec, dict) or rec.get("status") != "completed":
            continue
        rel = str(rec.get("output") or "").replace("\\", "/")
        if not rel:
            continue
        abs_path = os.path.join(base, *rel.split("/"))
        if not os.path.isfile(abs_path):
            continue
        try:
            size = os.path.getsize(abs_path)
        except OSError:
            size = 0
        url = build_download_link(download_base_url, abs_path)
        entries.append({
            "input": input_name,
            "output": rel,
            "size": size,
            "download_url": url or rec.get("download_url", ""),
            "local_only": not url,
        })
        seen_paths.add(os.path.abspath(abs_path))

    output_dir = os.path.join(base, OUTPUT_ROOT_NAME)
    if os.path.isdir(output_dir):
        for root, _dirs, names in os.walk(output_dir):
            for name in sorted(names):
                if not name.lower().endswith((".zip", ".mp3")):
                    continue
                abs_path = os.path.join(root, name)
                if not os.path.isfile(abs_path) or os.path.abspath(abs_path) in seen_paths:
                    continue
                try:
                    size = os.path.getsize(abs_path)
                except OSError:
                    size = 0
                rel = display_output_path(abs_path, base)
                url = build_download_link(download_base_url, abs_path)
                entries.append({
                    "input": "",
                    "output": rel,
                    "size": size,
                    "download_url": url,
                    "local_only": not url,
                })
                seen_paths.add(os.path.abspath(abs_path))
    return entries


def build_files_message(base_dir=None, download_base_url=None):
    entries = list_available_files(base_dir, download_base_url)
    if not entries:
        return "📂 لا توجد ملفات جاهزة للتحميل حالياً."
    lines = ["📂 الملفات الجاهزة للتحميل:"]
    for entry in entries:
        name = os.path.basename(entry["output"])
        lines.append(f"• {name} ({format_file_size(entry['size'])})")
        if entry.get("download_url"):
            lines.append(f"  🔗 {entry['download_url']}")
        else:
            lines.append(f"  📁 {entry['output']}")
    return "\n".join(lines)


def completed_files_count(base_dir=None):
    entries = list_available_files(base_dir, download_base_url="")
    return len(entries)


def parse_command(text):
    """Return the lower-case /command (without @botname), or '' for plain text."""
    text = (text or "").strip()
    if not text.startswith("/"):
        return ""
    return text.split()[0].split("@", 1)[0].lower()


def get_job_queue():
    global _job_queue
    if _job_queue is None:
        _job_queue = asyncio.Queue()
    return _job_queue


def reset_queue_state():
    """Reset queue globals (useful in tests and clean shutdowns)."""
    global _job_queue, _worker_task, _current_job, _url_ingest_lock, _archive_input_state
    _job_queue = None
    _worker_task = None
    _current_job = None
    _priority_jobs.clear()
    _paused_jobs.clear()
    _url_ingest_lock = None
    _archive_input_state = None
    _running_tasks.clear()


def get_queue_snapshot():
    """Return (current_file_name_or_None, list_of_pending_file_names)."""
    pending = []
    for item in queue_runtime_items():
        pending.append(item.get("file_name", ""))
    paused_names = [item.get("file_name", "") for item in paused_runtime_items()]
    # Paused jobs resume before normal waiting jobs, so show them first.
    pending = pending[:len(_priority_jobs)] + paused_names + pending[len(_priority_jobs):]
    current = None
    if isinstance(_current_job, dict):
        current = _current_job.get("file_name")
    if current is None and pending:
        current = pending.pop(0)
    return current, pending


def build_queue_status_message(current_file, pending_files, files_count=None,
                               current_progress=None, wait_info=None):
    lines = ["📋 حالة قائمة الانتظار:"]
    if current_file:
        lines.append(f"⏳ قيد المعالجة: {current_file}")
        progress_text = format_progress_text(current_progress)
        if progress_text:
            lines.append(progress_text)
        if isinstance(wait_info, dict) and wait_info.get("reset_text"):
            lines.append("⏸️ متوقف مؤقتًا: لا توجد مفاتيح متاحة حاليًا")
            lines.append(
                f"🔄 موعد تجديد المفاتيح: {wait_info['reset_text']} "
                f"(متبقي {wait_info.get('remaining_text', '')})"
            )
            lines.append("▶️ سيستأنف تلقائيًا بعد التجديد.")
    else:
        lines.append("✅ لا توجد ملفات قيد المعالجة حالياً.")
    if pending_files:
        lines.append("🕒 في الانتظار:")
        start_pos = 2 if current_file else 1
        for pos, name in enumerate(pending_files, start=start_pos):
            lines.append(f"{pos}. {name}")
    elif current_file:
        lines.append("📭 في الانتظار: لا يوجد")
    if files_count is not None:
        lines.append(f"📁 ملفات جاهزة للتحميل: {files_count} — استخدم /files")
    return "\n".join(lines)


def drain_pending_jobs():
    """Remove and return waiting items without touching current/paused jobs."""
    queue = get_job_queue()
    cleared_items = []
    while _priority_jobs:
        cleared_items.append(_priority_jobs.pop(0))
    while True:
        try:
            item = queue.get_nowait()
        except asyncio.QueueEmpty:
            break
        cleared_items.append(item)
        try:
            queue.task_done()
        except ValueError:
            pass
    return cleared_items


def clear_pending_jobs():
    """Remove all waiting jobs from the queue without touching current/paused jobs."""
    return len(drain_pending_jobs())


def is_bot_busy():
    """True while a job is running, paused, or waiting in the queue."""
    queue = get_job_queue()
    worker_active = _worker_task is not None and not _worker_task.done()
    return bool(
        _current_job is not None
        or worker_active
        or not queue.empty()
        or _priority_jobs
        or _paused_jobs
    )


def _request_preempt_current():
    """Ask the running script subprocess to stop so a priority job can run."""
    current = _current_job
    if not isinstance(current, dict):
        return False
    current["preempt_requested"] = True
    proc = current.get("proc")
    if proc is not None:
        try:
            if getattr(proc, "returncode", None) is None:
                proc.terminate()
        except Exception:
            pass
    return True


def enqueue_job(bot, chat_id, file_name, upload_size=0, priority=False, translate=False,
                direct_mp3=False):
    """Add a file to the FIFO queue; priority jobs jump ahead and preempt."""
    global _worker_task, _current_job
    queue = get_job_queue()
    worker_active = _worker_task is not None and not _worker_task.done()
    timestamp = now_text()
    item = {
        "bot": bot,
        "chat_id": chat_id,
        "file_name": file_name,
        "upload_size": upload_size,
        "message_id": None,
        "was_queued": worker_active,
        "priority": bool(priority),
        "translate": bool(translate),
        "direct_mp3": bool(direct_mp3),
        "preempt_requested": False,
        "proc": None,
        "ready": asyncio.Event(),
        "queued_at": timestamp,
        "started_at": "" if worker_active else timestamp,
    }

    if not worker_active:
        # The first job becomes the running job immediately (so /clear can never
        # remove it) and is handed directly to the worker.
        _current_job = item
        task = asyncio.create_task(queue_worker(item))
        _worker_task = task
        _running_tasks.add(task)
        task.add_done_callback(_running_tasks.discard)
        return False, 0, item

    if priority:
        _priority_jobs.append(item)
        _request_preempt_current()
        return True, 1, item

    position = (1 if _current_job is not None else 0) + len(_priority_jobs) + queue.qsize() + 1
    queue.put_nowait(item)
    return True, position, item


def format_paused_message(file_name):
    return (
        f"⏸️ تم تعليق المعالجة مؤقتًا: {file_name} "
        "— سيستأنف تلقائيًا بعد العملية العاجلة."
    )


async def queue_worker(first_item=None):
    """Process queued files one-by-one, with urgent preemption support."""
    global _worker_task, _current_job, _job_queue
    queue = get_job_queue()
    try:
        while True:
            if first_item is not None:
                item = first_item
                first_item = None
                from_queue = False
                if not item.get("started_at"):
                    item["started_at"] = now_text()
                persist_runtime_state()
            else:
                if _priority_jobs:
                    item = _priority_jobs.pop(0)
                    from_queue = False
                elif _paused_jobs:
                    item = _paused_jobs.pop()
                    from_queue = False
                    item["resuming_paused"] = True
                else:
                    try:
                        item = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    from_queue = True
                _current_job = item
                item["started_at"] = now_text()
                persist_runtime_state()
            result = None
            try:
                ready = item.get("ready")
                if ready is not None:
                    await ready.wait()
                if item.get("preempt_requested"):
                    result = "preempted"
                else:
                    if item.get("was_queued") or item.get("resuming_paused"):
                        await edit_status_message(
                            item["bot"],
                            item["chat_id"],
                            item.get("message_id"),
                            format_processing_message(
                                item["file_name"], item.get("upload_size", 0)
                            ),
                        )
                    result = await process_upload(item)
                if result == "preempted" or item.get("preempt_requested"):
                    item["preempt_requested"] = False
                    item["resuming_paused"] = False
                    item["proc"] = None
                    if _current_job is item:
                        _current_job = None
                    _paused_jobs.append(item)
                    await edit_status_message(
                        item["bot"],
                        item["chat_id"],
                        item.get("message_id"),
                        format_paused_message(item["file_name"]),
                    )
                    persist_runtime_state()
            except Exception as e:
                print(f"Queue worker error for {item.get('file_name')}: {type(e).__name__}")
            finally:
                if _current_job is item:
                    _current_job = None
                if from_queue:
                    try:
                        queue.task_done()
                    except ValueError:
                        pass
                persist_runtime_state()
    finally:
        if _worker_task is asyncio.current_task():
            _worker_task = None
            if _job_queue is queue and queue.empty() and not _priority_jobs and not _paused_jobs:
                _job_queue = None


def short_error_reason(log, max_chars=280):
    lines = [ln.strip() for ln in (log or "").splitlines() if ln.strip()]
    if not lines:
        return "بدون تفاصيل إضافية"
    keywords = ("error", "failed", "exception", "traceback", "fatal", "could not", "not found")
    reason = lines[-1]
    for line in reversed(lines):
        lower = line.lower()
        if any(word in lower for word in keywords):
            reason = line
            break
    reason = " ".join(reason.split())
    if len(reason) > max_chars:
        reason = reason[: max_chars - 3] + "..."
    return reason


def display_output_path(output_zip, base_dir=None):
    base = base_dir or BASE_DIR
    try:
        rel = os.path.relpath(output_zip, base)
    except ValueError:
        rel = output_zip
    return rel.replace(os.sep, "/")


def build_download_link(download_base_url, output_zip):
    """Join the configured base URL and the URL-encoded output zip filename."""
    base_url = str(download_base_url or "").strip().rstrip("/")
    if not base_url or not output_zip:
        return ""
    file_name = os.path.basename(output_zip)
    return f"{base_url}/{quote(file_name, safe='')}"


def build_key_status_line(base_dir=None):
    key_counts = summarize_keys_status(base_dir)
    if key_counts is None:
        return "🔑 المفاتيح: الحالة غير متاحة"
    active, quota_exhausted, invalid_dead = key_counts
    return (
        f"🔑 المفاتيح: {active} نشط | {quota_exhausted} مستنفد مؤقتاً | "
        f"{invalid_dead} تالف"
    )


def build_finished_summary(file_name, success, output_zip, elapsed_seconds, log, base_dir=None,
                           download_base_url=None):
    base = base_dir or BASE_DIR
    if download_base_url is None:
        download_base_url = DOWNLOAD_BASE_URL or load_download_base_url()
    if success:
        lines = [f"✅ اكتملت المعالجة: {file_name}"]
        try:
            size = os.path.getsize(output_zip)
        except OSError:
            size = 0
        lines.append(f"📁 الناتج: ({format_file_size(size)})")
        link = build_download_link(download_base_url, output_zip)
        if link:
            lines.append(link)
    else:
        lines = [f"❌ فشلت المعالجة: {file_name}", "📁 الناتج: غير متاح"]
        reason = short_error_reason(log)
        if reason:
            lines.append(f"⚠️ السبب: {reason}")
    lines.append(f"⏱️ الوقت: {format_elapsed_time(elapsed_seconds)}")
    lines.append(build_key_status_line(base))
    return "\n".join(lines)


def get_processing_lock():
    global _processing_lock
    if _processing_lock is None:
        _processing_lock = asyncio.Lock()
    return _processing_lock


async def run_script_for_file(file_name, on_line=None, item=None):
    """Run script.py asynchronously, streaming its output lines to on_line."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        "-c",
        SCRIPT_WRAPPER,
        SCRIPT_PATH,
        cwd=BASE_DIR,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    if isinstance(item, dict):
        item["proc"] = proc
    collected = []
    try:
        if proc.stdin is not None:
            try:
                stdin_line = file_name
                if isinstance(item, dict) and item.get("translate"):
                    stdin_line += " ترجم"
                if isinstance(item, dict) and item.get("direct_mp3"):
                    stdin_line += " mp3"
                proc.stdin.write((stdin_line + "\n").encode("utf-8"))
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace")
            collected.append(line)
            if on_line is not None:
                try:
                    on_line(line)
                except Exception:
                    pass
        returncode = await proc.wait()
    except Exception:
        proc.kill()
        await proc.wait()
        raise
    return returncode, "".join(collected)


async def send_summary(bot, chat_id, text):
    """Send the final result as a fresh message (never edit an older status message)."""
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            disable_web_page_preview=True,
        )
    except TypeError:
        # Fallback for telegram clients that do not accept link preview kwargs.
        try:
            await bot.send_message(chat_id=chat_id, text=text)
        except Exception as e:
            print(f"Failed to send Telegram summary: {type(e).__name__}")
    except Exception as e:
        print(f"Failed to send Telegram summary: {type(e).__name__}")


async def edit_status_message(bot, chat_id, message_id, text):
    """Edit the live status message; returns True on success."""
    if message_id is None:
        return False
    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            disable_web_page_preview=True,
        )
        return True
    except TypeError:
        # Older/newer python-telegram-bot may use link_preview_options instead.
        try:
            await bot.edit_message_text(
                chat_id=chat_id, message_id=message_id, text=text
            )
            return True
        except Exception as e:
            if type(e).__name__ == "BadRequest" and "message is not modified" in str(e).lower():
                return True
            print(f"Failed to edit Telegram message: {type(e).__name__}")
            return False
    except Exception as e:
        # Telegram returns BadRequest "message is not modified" when the text is
        # already identical (common after restoring jobs on restart). Treat it
        # as success so we do not send duplicate status messages.
        if type(e).__name__ == "BadRequest" and "message is not modified" in str(e).lower():
            return True
        print(f"Failed to edit Telegram message: {type(e).__name__}")
        return False


async def process_upload(item):
    """Run one file through script.py and report progress in state."""
    bot = item["bot"]
    chat_id = item["chat_id"]
    file_name = item["file_name"]
    translate = bool(item.get("translate"))
    direct_mp3 = bool(item.get("direct_mp3"))
    output_path = output_path_for_job(
        file_name, translate=translate, direct_mp3=direct_mp3
    )
    started = time.monotonic()

    def on_progress_line(line):
        previous = item.get("progress")
        updated = update_progress_from_line(previous, line)
        if updated is None:
            return
        comparable = {k: v for k, v in updated.items() if k != "updated_at"}
        old_comparable = (
            {k: v for k, v in previous.items() if k != "updated_at"}
            if isinstance(previous, dict) else None
        )
        if comparable == old_comparable:
            return
        item["progress"] = updated
        persist_runtime_state()

    try:
        returncode, log = await run_script_for_file(
            file_name, on_line=on_progress_line, item=item
        )
    except Exception as e:
        returncode = None
        log = f"Could not start script.py: {type(e).__name__}: {e}"
    finally:
        item["proc"] = None
    elapsed = time.monotonic() - started

    if item.get("preempt_requested"):
        print(f"--- script.py paused for priority job: {file_name} ---")
        return "preempted"

    print(f"--- script.py finished for {file_name} (exit {returncode}) ---")
    if log.strip():
        print(log.rstrip())

    actual_output = resolve_output_path(
        file_name, translate=translate, direct_mp3=direct_mp3
    )
    success = was_successful(returncode, log, actual_output)
    summary = build_finished_summary(file_name, success, actual_output, elapsed, log)
    record = make_file_record(file_name, success, actual_output, log)
    persist_runtime_state(file_record=(file_name, record))
    # Always send the final success/failure as a new message so it still
    # reaches the user even if the original status message was deleted.
    await send_summary(bot, chat_id, summary)


def _manifest_meta(manifest_name, base_dir):
    """Return (txt_files, translate_flag) for a .voxybatch manifest."""
    if not str(manifest_name or "").lower().endswith(article_extractor.MANIFEST_EXTENSION):
        return [], False
    path = os.path.join(base_dir, os.path.basename(str(manifest_name)))
    try:
        with open(path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
    except (OSError, ValueError, TypeError):
        return [], False
    if not isinstance(manifest, dict):
        return [], False
    names = []
    for raw_name in manifest.get("files") or []:
        clean = os.path.basename(str(raw_name))
        if clean and clean.lower().endswith(".txt"):
            names.append(clean)
    return names, bool(manifest.get("translate"))


def _manifest_input_names(manifest_name, base_dir):
    """Extracted txt files referenced by a .voxybatch manifest."""
    return _manifest_meta(manifest_name, base_dir)[0]


def _translated_companion_names(name):
    low = str(name or "").lower()
    stem, ext = os.path.splitext(os.path.basename(str(name or "")))
    if not stem:
        return []
    if low.endswith(".txt"):
        return [stem + "-ar.txt", stem + "-ar.zip", stem + "-ar.mp3"]
    if low.endswith(".zip"):
        return [stem + "-ar.zip"]
    if low.endswith(article_extractor.MANIFEST_EXTENSION):
        return [stem + "-ar.zip"]
    return []


def output_stem_is_protected(stem, protected_stems):
    """True if an output stem belongs to an active input (including multipart)."""
    low = str(stem or "").lower()
    if low in protected_stems:
        return True
    for protected in protected_stems:
        prefix = protected + "_part"
        if low.startswith(prefix):
            suffix = low[len(prefix):]
            if suffix.isdigit():
                return True
    return False


def protected_file_names(base_dir=None):
    """Names of files that are currently running, paused, or waiting."""
    base = base_dir or BASE_DIR
    entries = []
    if isinstance(_current_job, dict) and _current_job.get("file_name"):
        entries.append((_current_job["file_name"], bool(_current_job.get("translate"))))
    for item in queue_runtime_items():
        if item.get("file_name"):
            entries.append((item["file_name"], bool(item.get("translate"))))
    for item in _paused_jobs:
        if isinstance(item, dict) and item.get("file_name"):
            entries.append((item["file_name"], bool(item.get("translate"))))
    state = load_state(base)
    current = state.get("current")
    if isinstance(current, dict) and current.get("file_name"):
        entries.append((current["file_name"], bool(current.get("translate"))))
    for key in ("paused", "queue"):
        for item in state.get(key, []):
            if isinstance(item, dict) and item.get("file_name"):
                entries.append((item["file_name"], bool(item.get("translate"))))
    expanded = []
    for name, translate in entries:
        expanded.append(name)
        manifest_files, manifest_translate = _manifest_meta(name, base)
        expanded.extend(manifest_files)
        wants_translate = bool(translate or manifest_translate)
        if wants_translate:
            for companion in _translated_companion_names(name):
                expanded.append(companion)
            for txt_name in manifest_files:
                expanded.extend(_translated_companion_names(txt_name))
    unique = []
    for name in expanded:
        clean_name = os.path.basename(str(name))
        if clean_name and clean_name not in unique:
            unique.append(clean_name)
    return unique


def clean_inputs_and_outputs(base_dir=None, protected_names=None):
    """Delete finished inputs/outputs while keeping running/queued jobs.

    Returns (deleted, freed, failed). Active and queued inputs and their output
    zips are skipped; tracking records for finished files are dropped while
    active/queued state is preserved.
    """
    base = base_dir or BASE_DIR
    if protected_names is None:
        protected_names = protected_file_names(base)
    protected = {os.path.basename(str(n)) for n in protected_names if n}
    protected_stems = {
        os.path.splitext(name)[0].lower() for name in protected
        if name.lower().endswith((".txt", ".zip", ".voxybatch", ".mp3"))
    }
    deleted = 0
    freed = 0
    failed = 0

    def remove_file(path):
        nonlocal deleted, freed, failed
        try:
            size = os.path.getsize(path)
            os.remove(path)
        except OSError:
            failed += 1
            return
        deleted += 1
        freed += size

    try:
        entries = os.listdir(base)
    except OSError:
        entries = []
    for name in entries:
        if not name.lower().endswith((".txt", ".zip", article_extractor.MANIFEST_EXTENSION)):
            continue
        if name in protected:
            continue
        path = os.path.join(base, name)
        if os.path.isfile(path):
            remove_file(path)

    output_dir = os.path.join(base, OUTPUT_ROOT_NAME)
    if os.path.isdir(output_dir):
        for root, _dirs, files in os.walk(output_dir):
            for name in files:
                if not name.lower().endswith((".zip", ".mp3")):
                    continue
                stem = os.path.splitext(name)[0].lower()
                if name in protected or output_stem_is_protected(stem, protected_stems):
                    continue
                path = os.path.join(root, name)
                if os.path.isfile(path):
                    remove_file(path)

    state = load_state(base)
    files_state = state.get("files")
    if isinstance(files_state, dict):
        state["files"] = {
            name: rec for name, rec in files_state.items()
            if name in protected
        }
    if (
        not state.get("current")
        and not state.get("queue")
        and not state.get("paused")
        and not state.get("files")
    ):
        clear_state(base)
    else:
        save_state(state, base)
    return deleted, freed, failed


def create_articles_zip(base_dir=None, download_base_url=None):
    """Bundle standalone voxy_output MP3s into one zip, remove them, and record it."""
    base = base_dir or BASE_DIR
    if download_base_url is None:
        download_base_url = DOWNLOAD_BASE_URL or load_download_base_url()
    output_dir = os.path.join(base, OUTPUT_ROOT_NAME)
    protected_names = protected_file_names(base)
    protected = {os.path.basename(str(n)) for n in protected_names if n}
    protected_stems = {
        os.path.splitext(name)[0].lower() for name in protected
        if name.lower().endswith((".txt", ".zip", ".voxybatch", ".mp3"))
    }
    mp3_paths = []
    if os.path.isdir(output_dir):
        for name in sorted(os.listdir(output_dir)):
            if not name.lower().endswith(".mp3"):
                continue
            if name in protected:
                continue
            stem = os.path.splitext(name)[0].lower()
            if output_stem_is_protected(stem, protected_stems):
                continue
            path = os.path.join(output_dir, name)
            if os.path.isfile(path):
                mp3_paths.append(path)
    if not mp3_paths:
        return {"created": False, "count": 0}

    os.makedirs(output_dir, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base_name = f"articles-{timestamp}"
    zip_path = os.path.join(output_dir, base_name + ".zip")
    counter = 2
    while os.path.exists(zip_path):
        zip_path = os.path.join(output_dir, f"{base_name}-{counter}.zip")
        counter += 1
    tmp_zip = zip_path + ".tmp"
    if os.path.exists(tmp_zip):
        os.remove(tmp_zip)
    members = [os.path.basename(path) for path in mp3_paths]
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_STORED) as zf:
            for path, member in zip(mp3_paths, members):
                zf.write(path, arcname=member)
        with zipfile.ZipFile(tmp_zip, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                raise RuntimeError(f"Corrupted zip entry: {bad}")
            if sorted(zf.namelist()) != sorted(members):
                raise RuntimeError("Zip entry count mismatch")
        os.replace(tmp_zip, zip_path)
    except Exception:
        if os.path.exists(tmp_zip):
            try:
                os.remove(tmp_zip)
            except OSError:
                pass
        raise

    removed = set()
    for path in mp3_paths:
        try:
            os.remove(path)
            removed.add(os.path.abspath(path))
        except OSError as e:
            print(f"Warning: could not remove {path}: {e}")

    state = load_state(base)
    files_state = state.get("files")
    if isinstance(files_state, dict):
        kept = {}
        for key, rec in files_state.items():
            rel = str(rec.get("output") or "").replace("\\", "/") if isinstance(rec, dict) else ""
            abs_rec = (
                os.path.abspath(os.path.join(base, *rel.split("/")))
                if rel else ""
            )
            if abs_rec in removed:
                continue
            kept[key] = rec
        state["files"] = kept
    else:
        state["files"] = {}
    zip_name = os.path.basename(zip_path)
    record = make_file_record(
        zip_name, True, zip_path, base_dir=base,
        download_base_url=download_base_url,
    )
    state["files"][zip_name] = record
    save_state(state, base)
    try:
        size = os.path.getsize(zip_path)
    except OSError:
        size = 0
    link = build_download_link(download_base_url, zip_path)
    return {
        "created": True,
        "count": len(mp3_paths),
        "name": zip_name,
        "path": zip_path,
        "size": size,
        "download_url": link,
        "removed": len(removed),
    }


async def send_status_message(bot, chat_id, text):
    try:
        sent = await bot.send_message(chat_id=chat_id, text=text)
        return getattr(sent, "message_id", None)
    except Exception as e:
        print(f"Failed to send Telegram status message: {type(e).__name__}")
        return None


async def restore_pending_jobs(application):
    """Reload persisted current+queued jobs on startup and resume them FIFO."""
    pending = load_pending_from_state()
    if not pending:
        return
    bot = application.bot
    reset_queue_state()
    restored = 0
    for rec in pending:
        file_name = sanitize_job_name(rec.get("file_name", ""))
        if not file_name:
            continue
        path = os.path.join(BASE_DIR, file_name)
        if not os.path.isfile(path):
            continue
        chat_id = rec.get("chat_id")
        if chat_id in (None, "", "web"):
            chat_id = ALLOWED_CHAT_ID
        try:
            upload_size = os.path.getsize(path)
        except OSError:
            upload_size = int(rec.get("size", 0) or 0)
        worker_active, position, item = enqueue_job(
            bot, chat_id, file_name, upload_size,
            priority=bool(rec.get("priority")),
            translate=bool(rec.get("translate")),
            direct_mp3=bool(rec.get("direct_mp3")),
        )
        if not worker_active:
            text = format_processing_message(file_name, upload_size)
        else:
            text = format_queued_message(file_name, upload_size, restored + 1)
        message_id = rec.get("message_id")
        edited = False
        if message_id is not None:
            edited = await edit_status_message(bot, chat_id, message_id, text)
        if not edited:
            message_id = await send_status_message(bot, chat_id, text)
        if isinstance(rec.get("progress"), dict):
            item["progress"] = dict(rec["progress"])
        item["message_id"] = message_id
        item["ready"].set()
        restored += 1
        persist_runtime_state()
    if restored == 0:
        persist_runtime_state()


def get_archive_manager():
    """Return the shared Archive.org upload manager (patchable in tests)."""
    return archive_uploader.default_manager


def build_archive_cancel_keyboard():
    if InlineKeyboardButton is None or InlineKeyboardMarkup is None:
        return None
    try:
        button = InlineKeyboardButton("Cancel", callback_data="archive_cancel")
        return InlineKeyboardMarkup([[button]])
    except Exception:
        return None


async def _try_delete_message(message):
    """Best-effort removal of credential messages from the chat."""
    delete_fn = getattr(message, "delete", None)
    if callable(delete_fn):
        try:
            await delete_fn()
        except Exception:
            pass


def build_archive_files_message(entries):
    lines = ["☁️ اختر ملفات الرفع إلى Archive.org (أرقام مفصولة بفاصلة):"]
    for position, entry in enumerate(entries, start=1):
        name = os.path.basename(str(entry.get("output", "")))
        lines.append(
            f"{position}. {name} ({format_file_size(entry.get('size', 0))})"
        )
    lines.append("مثال: 1 أو 1, 3")
    return "\n".join(lines)


async def start_archive_api_setup(message, text):
    """Handle /archive_api and optionally direct key arguments."""
    global _archive_input_state
    parts = (text or "").strip().split()
    if len(parts) >= 3:
        access, secret = parts[1], parts[2]
        try:
            archive_uploader.save_credentials(access, secret, base_dir=BASE_DIR)
        except ValueError:
            await message.reply_text("⚠️ المفاتيح غير صالحة. أعد /archive_api.")
            return
        _archive_input_state = None
        await _try_delete_message(message)
        await message.reply_text("✅ تم حفظ مفاتيح Archive.org في archive_config.json.")
        return
    if len(parts) == 2:
        _archive_input_state = {
            "mode": "archive_secret",
            "access_key": parts[1],
        }
        await message.reply_text("🔐 أرسل secret_key الخاص بـ Archive.org:")
        return
    _archive_input_state = {"mode": "archive_access"}
    await message.reply_text(
        "🔑 أرسل access_key الخاص بـ Archive.org:\n"
        "أو استخدم: /archive_api ACCESS_KEY SECRET_KEY"
    )


async def start_archive_command(message):
    """Handle /archive: require credentials, then list available files."""
    global _archive_input_state
    config = archive_uploader.load_config(BASE_DIR)
    if not archive_uploader.config_has_credentials(config):
        _archive_input_state = {"mode": "archive_access"}
        await message.reply_text(
            "⚠️ مفاتيح Archive.org غير مضبوطة.\n"
            "🔑 أرسل access_key الآن (أو استخدم /archive_api):"
        )
        return
    entries = list_available_files(BASE_DIR)
    if not entries:
        await message.reply_text("📂 لا توجد ملفات جاهزة للرفع إلى Archive.org حالياً.")
        return
    _archive_input_state = {"mode": "archive_select", "entries": entries}
    await message.reply_text(build_archive_files_message(entries))


async def watch_archive_batch(bot, chat_id, batch_id):
    """Wait for an Archive.org batch and send the final fresh message."""
    manager = get_archive_manager()
    try:
        await manager.wait(batch_id)
        result = manager.format_result_message(batch_id)
    except Exception as exc:
        result = f"❌ فشل رفع Archive.org: {type(exc).__name__}"
    await send_summary(bot, chat_id, result)


async def process_archive_input(message, context, text):
    """Consume plain text while waiting for Archive keys or file selection.

    Returns True when the text was consumed by the Archive flow.
    """
    global _archive_input_state
    state = _archive_input_state
    if not isinstance(state, dict):
        return False
    stripped = (text or "").strip()
    if not stripped:
        return False
    if stripped.lower() in ("cancel", "إلغاء"):
        _archive_input_state = None
        await message.reply_text("🛑 تم إلغاء عملية Archive.org.")
        return True
    mode = state.get("mode")
    if mode == "archive_access":
        tokens = stripped.split()
        if len(tokens) >= 2:
            try:
                archive_uploader.save_credentials(
                    tokens[0], tokens[1], base_dir=BASE_DIR
                )
            except ValueError:
                await message.reply_text("⚠️ المفاتيح غير صالحة. أرسل access_key مرة أخرى.")
                return True
            _archive_input_state = None
            await _try_delete_message(message)
            await message.reply_text(
                "✅ تم حفظ مفاتيح Archive.org في archive_config.json."
            )
            return True
        if len(tokens) != 1:
            await message.reply_text("⚠️ أرسل access_key صحيحاً بدون مسافات.")
            return True
        _archive_input_state = {
            "mode": "archive_secret",
            "access_key": tokens[0],
        }
        await message.reply_text("🔐 أرسل secret_key الخاص بـ Archive.org:")
        return True
    if mode == "archive_secret":
        tokens = stripped.split()
        if len(tokens) != 1:
            await message.reply_text("⚠️ أرسل secret_key صحيحاً بدون مسافات.")
            return True
        try:
            archive_uploader.save_credentials(
                state.get("access_key", ""), tokens[0], base_dir=BASE_DIR
            )
        except ValueError:
            await message.reply_text("⚠️ المفاتيح غير صالحة. استخدم /archive_api.")
            return True
        _archive_input_state = None
        await _try_delete_message(message)
        await message.reply_text("✅ تم حفظ مفاتيح Archive.org في archive_config.json.")
        return True
    if mode == "archive_select":
        entries = state.get("entries") or []
        try:
            indices = archive_uploader.parse_file_selection(stripped, len(entries))
        except ValueError:
            await message.reply_text(
                "⚠️ اختيار غير صالح. أرسل رقم ملف أو أرقاماً مفصولة بفاصلة مثل: 1, 3"
            )
            return True
        selected = [entries[i] for i in indices]
        _archive_input_state = None
        paths = []
        for entry in selected:
            rel = str(entry.get("output") or "").replace("\\", "/").lstrip("/")
            path = os.path.join(BASE_DIR, *[part for part in rel.split("/") if part])
            if not os.path.isfile(path):
                await message.reply_text(
                    f"❌ الملف لم يعد موجوداً: {os.path.basename(rel)}"
                )
                return True
            paths.append(path)
        manager = get_archive_manager()
        try:
            batch_id = manager.start_batch(paths, base_dir=BASE_DIR)
        except Exception as exc:
            await message.reply_text(f"❌ تعذر بدء الرفع: {type(exc).__name__}: {exc}")
            return True
        chat = getattr(message, "chat", None)
        chat_id = getattr(chat, "id", ALLOWED_CHAT_ID)
        task = asyncio.create_task(watch_archive_batch(context.bot, chat_id, batch_id))
        _running_tasks.add(task)
        task.add_done_callback(_running_tasks.discard)
        names = "\n".join(f"• {os.path.basename(p)}" for p in paths)
        await message.reply_text(
            f"☁️ بدأ رفع {len(paths)} ملف إلى Archive.org:\n{names}\n"
            f"🆔 {batch_id}\n📊 تابع التقدم عبر /status"
        )
        return True
    _archive_input_state = None
    return False


async def handle_callback(update, context):
    """Handle inline Archive.org Cancel buttons."""
    query = getattr(update, "callback_query", None)
    if query is None:
        return
    allowed = is_allowed_update(update)
    if not allowed:
        callback_message = getattr(query, "message", None)
        chat = getattr(callback_message, "chat", None)
        allowed = chat is not None and str(getattr(chat, "id", "")) == str(ALLOWED_CHAT_ID)
    if not allowed:
        return
    data = str(getattr(query, "data", "") or "")
    if not data.startswith("archive_cancel"):
        return
    batch_id = data.split(":", 1)[1] if ":" in data else None
    cancelled = get_archive_manager().cancel(batch_id)
    try:
        answer = getattr(query, "answer", None)
        if callable(answer):
            await answer(
                "🛑 تم إلغاء الرفع." if cancelled else "لا يوجد رفع نشط."
            )
    except Exception:
        pass
    callback_message = getattr(query, "message", None)
    if callback_message is not None:
        try:
            bot = getattr(context, "bot", None)
            edit_markup = getattr(bot, "edit_message_reply_markup", None)
            if callable(edit_markup):
                await edit_markup(
                    chat_id=getattr(callback_message.chat, "id", None),
                    message_id=getattr(callback_message, "message_id", None),
                    reply_markup=None,
                )
        except Exception:
            pass


def get_url_ingest_lock():
    global _url_ingest_lock
    if _url_ingest_lock is None:
        _url_ingest_lock = asyncio.Lock()
    return _url_ingest_lock


def format_article_extraction_report(result):
    lines = []
    files = result.get("files") or []
    if files:
        suffix = " ⚡ أولوية عاجلة" if result.get("priority") else ""
        lines.append(f"📄 تم استخراج {len(files)} مقال من الروابط.{suffix}".rstrip())
        if len(files) > 1:
            lines.append("📦 سيتم تجميع كل الملفات الصوتية في ملف zip واحد.")
        elif result.get("direct_mp3"):
            lines.append("🎧 سيتم إخراج المقال كملف MP3 مباشر بدون zip.")
        if result.get("translate"):
            lines.append("🌐 سيتم ترجمة المحتوى إلى العربية.")
    for error in result.get("errors") or []:
        url = error.get("url", "")
        reason = error.get("error", "")
        lines.append(f"⚠️ تعذر استخراج {url}: {reason}")
    return "\n".join(lines)


async def handle_url_message(message, context, text):
    """Extract article URL(s), save txt/manifest, and queue conversion."""
    parsed = article_extractor.parse_article_request(text)
    if parsed is None:
        return False
    async with get_url_ingest_lock():
        try:
            result = await asyncio.to_thread(
                article_extractor.prepare_articles, text, BASE_DIR
            )
        except Exception as exc:
            await message.reply_text(
                f"❌ تعذر تجهيز الروابط: {type(exc).__name__}"
            )
            return True
    if not result.get("files") or not result.get("job_file"):
        lines = ["❌ تعذر استخراج محتوى المقال من الروابط:"]
        for error in result.get("errors") or []:
            lines.append(f"• {error.get('url', '')}: {error.get('error', '')}")
        if len(lines) == 1:
            lines.append("• لم يتم العثور على مقال واضح في الصفحة.")
        await message.reply_text("\n".join(lines))
        return True
    await message.reply_text(format_article_extraction_report(result))
    job_file = result["job_file"]
    path = os.path.join(BASE_DIR, job_file)
    if not os.path.isfile(path):
        await message.reply_text("❌ تعذر العثور على الملف الناتج من استخراج المقال.")
        return True
    try:
        upload_size = os.path.getsize(path)
    except OSError:
        upload_size = 0
    chat = getattr(message, "chat", None)
    chat_id = getattr(chat, "id", None)
    if chat_id is None:
        chat_id = str(ALLOWED_CHAT_ID)
    priority = bool(result.get("priority"))
    translate = bool(result.get("translate", parsed.get("translate")))
    direct_mp3 = bool(
        result.get("direct_mp3")
        if "direct_mp3" in result
        else (len(result.get("files") or []) == 1 and job_file.lower().endswith(".txt"))
    )
    worker_active, position, item = enqueue_job(
        context.bot, chat_id, job_file, upload_size,
        priority=priority, translate=translate, direct_mp3=direct_mp3,
    )
    try:
        if not worker_active:
            status_text = format_processing_message(job_file, upload_size)
        elif priority:
            status_text = (
                f"⚡ في الطابور العاجل: {job_file} "
                f"({format_file_size(upload_size)})"
            )
        else:
            status_text = format_queued_message(job_file, upload_size, position)
        sent = await message.reply_text(status_text)
        item["message_id"] = getattr(sent, "message_id", None)
    finally:
        persist_runtime_state()
        item["ready"].set()
    return True


def is_allowed_update(update):
    message = getattr(update, "message", None)
    chat = getattr(update, "effective_chat", None)
    if chat is None and message is not None:
        chat = getattr(message, "chat", None)
    return chat is not None and str(getattr(chat, "id", "")) == str(ALLOWED_CHAT_ID)


async def handle_document(message, context, document):
    file_name = sanitize_upload_name(getattr(document, "file_name", ""))
    if not file_name:
        await message.reply_text(UNSUPPORTED_TEXT)
        return

    dest_path = os.path.join(BASE_DIR, file_name)
    tmp_path = dest_path + ".download.tmp"
    try:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        tg_file = await document.get_file()
        await tg_file.download_to_drive(custom_path=tmp_path)
        os.replace(tmp_path, dest_path)
    except Exception as e:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        print(f"Failed to download Telegram file: {type(e).__name__}")
        await message.reply_text("❌ تعذر تحميل الملف، حاول تاني.")
        return

    try:
        upload_size = os.path.getsize(dest_path)
    except OSError:
        upload_size = 0

    chat = getattr(message, "chat", None)
    chat_id = getattr(chat, "id", None)
    if chat_id is None:
        chat_id = str(ALLOWED_CHAT_ID)

    caption = getattr(message, "caption", None) or getattr(document, "caption", None) or ""
    translate = caption_wants_translate(caption)
    worker_active, position, item = enqueue_job(
        context.bot, chat_id, file_name, upload_size, translate=translate
    )
    try:
        if not worker_active:
            status_text = format_processing_message(file_name, upload_size)
        else:
            status_text = format_queued_message(file_name, upload_size, position)
        sent = await message.reply_text(status_text)
        item["message_id"] = getattr(sent, "message_id", None)
    finally:
        persist_runtime_state()
        # Always release the worker even if replying failed.
        item["ready"].set()


async def handle_message(update, context):
    # Strictly ignore every chat except the configured chat_id.
    if not is_allowed_update(update):
        return

    message = getattr(update, "message", None)
    if message is None:
        return

    document = getattr(message, "document", None)
    if document is not None:
        await handle_document(message, context, document)
        return

    text = (getattr(message, "text", None) or "").strip()
    command = parse_command(text)
    if command in ("/start", "/help"):
        await message.reply_text(WELCOME_TEXT)
    elif command in ("/queue", "/status"):
        current_file, pending_files = get_queue_snapshot()
        current_progress = None
        if isinstance(_current_job, dict):
            current_progress = _current_job.get("progress")
        if not current_file and not pending_files:
            state = load_state()
            current_rec = state.get("current")
            if isinstance(current_rec, dict):
                current_file = current_rec.get("file_name")
                current_progress = current_rec.get("progress")
            pending_files = [
                item.get("file_name", "")
                for item in state.get("queue", [])
                if isinstance(item, dict) and item.get("file_name")
            ]
        wait_info = load_key_wait_info() if current_file else None
        status_text = build_queue_status_message(
            current_file, pending_files, completed_files_count(),
            current_progress, wait_info
        )
        reply_kwargs = {}
        if command == "/status":
            archive_section = get_archive_manager().build_status_section()
            if archive_section:
                status_text = f"{status_text}\n\n{archive_section}"
                keyboard = build_archive_cancel_keyboard()
                if keyboard is not None:
                    reply_kwargs["reply_markup"] = keyboard
        if reply_kwargs:
            try:
                await message.reply_text(status_text, **reply_kwargs)
            except TypeError:
                await message.reply_text(status_text)
        else:
            await message.reply_text(status_text)
    elif command == "/files":
        await message.reply_text(build_files_message())
    elif command == "/zip":
        try:
            info = await asyncio.to_thread(create_articles_zip)
        except Exception as e:
            print(f"Failed to create articles zip: {type(e).__name__}")
            await message.reply_text("❌ تعذر إنشاء ملف ZIP للملفات المنفردة.")
        else:
            if not info.get("created"):
                await message.reply_text("📂 لا توجد ملفات MP3 منفردة لتجميعها حالياً.")
            else:
                lines = [
                    f"🗜️ تم تجميع {info['count']} ملف MP3 في ملف ZIP واحد.",
                    f"📦 {info['name']} ({format_file_size(info.get('size', 0))})",
                ]
                if info.get("download_url"):
                    lines.append(f"🔗 {info['download_url']}")
                else:
                    lines.append(f"📁 {display_output_path(info['path'])}")
                removed = int(info.get("removed", info.get("count", 0)))
                if removed == info.get("count"):
                    lines.append("🗑️ تم حذف ملفات MP3 المنفردة.")
                elif removed > 0:
                    lines.append(f"🗑️ تم حذف {removed} من ملفات MP3 المنفردة.")
                else:
                    lines.append("⚠️ لم يتم حذف ملفات MP3 المنفردة.")
                await message.reply_text("\n".join(lines))
    elif command == "/archive_api":
        await start_archive_api_setup(message, text)
    elif command == "/archive":
        await start_archive_command(message)
    elif command == "/url":
        parts = text.split(None, 1)
        request_text = parts[1].strip() if len(parts) > 1 else ""
        if not request_text or article_extractor.parse_article_request(request_text) is None:
            await message.reply_text(
                "⚠️ أرسل رابط مقال بعد الأمر، مثل:\n"
                "/url https://example.com/article now"
            )
        else:
            await handle_url_message(message, context, request_text)
    elif command == "/key":
        await message.reply_text(build_keys_message())
    elif command == "/clear":
        current_file, _ = get_queue_snapshot()
        cleared_items = drain_pending_jobs()
        cleared = len(cleared_items)
        for item in cleared_items:
            if isinstance(item, dict) and item.get("message_id") is not None:
                await edit_status_message(
                    item.get("bot") or context.bot,
                    item.get("chat_id"),
                    item.get("message_id"),
                    f"🗑️ تم إلغاء الانتظار: {item.get('file_name', '')}",
                )
        persist_runtime_state()
        if cleared:
            reply = f"🧹 تم مسح {cleared} ملف من قائمة الانتظار."
        else:
            reply = "📭 قائمة الانتظار فاضية."
        if current_file:
            reply += f"\n⏳ العملية الحالية مستمرة: {current_file}"
        await message.reply_text(reply)
    elif command == "/clean":
        protected = protected_file_names()
        deleted, freed, failed = clean_inputs_and_outputs(
            protected_names=protected
        )
        if deleted:
            reply = f"🧹 تم حذف {deleted} ملف وتحرير {format_file_size(freed)} من المساحة."
        elif protected:
            reply = "🧹 لا توجد ملفات منتهية للحذف حالياً."
        else:
            reply = "🧹 لا توجد ملفات منتهية أو نواتج للحذف."
        if protected:
            reply += f"\n⏭️ تم استثناء {len(protected)} ملف قيد المعالجة أو في الانتظار."
        reply += "\n🗂️ تم مسح سجل الملفات المنتهية."
        if failed:
            reply += f"\n⚠️ فشل حذف {failed} ملف."
        await message.reply_text(reply)
    elif text:
        if article_extractor.parse_article_request(text) is not None:
            if await handle_url_message(message, context, text):
                return
        if await process_archive_input(message, context, text):
            return
        await message.reply_text(UNSUPPORTED_TEXT)


def main():
    global BOT_TOKEN, ALLOWED_CHAT_ID, DOWNLOAD_BASE_URL, _web_runner
    if Application is None or MessageHandler is None or filters is None:
        print("Error: python-telegram-bot is not installed. Run: pip install python-telegram-bot")
        return 1
    if not os.path.isfile(SCRIPT_PATH):
        print(f"Error: script.py not found next to bot.py ({SCRIPT_PATH})")
        return 1
    try:
        BOT_TOKEN, ALLOWED_CHAT_ID = load_config()
    except Exception as e:
        print(f"Error: could not load telegram.json: {e}")
        return 1
    DOWNLOAD_BASE_URL = load_download_base_url()
    web_module = None
    try:
        web_module = _load_web_module()
    except Exception as e:
        print(f"Warning: could not load web UI module: {type(e).__name__}")

    async def post_init(app):
        global _web_runner, _telegram_bot
        _telegram_bot = app.bot
        await restore_pending_jobs(app)
        if web_module is None:
            return
        try:
            _web_runner = await web_module.start_web_server(
                sys.modules[__name__], host="0.0.0.0", port=8090
            )
        except Exception as e:
            print(f"Warning: could not start web UI: {type(e).__name__}")

    async def post_shutdown(app):
        global _web_runner
        if _web_runner is None:
            return
        try:
            await _web_runner.cleanup()
        except Exception:
            pass
        _web_runner = None

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    if CallbackQueryHandler is not None:
        application.add_handler(CallbackQueryHandler(handle_callback))
    application.add_handler(MessageHandler(filters.ALL, handle_message))
    print("voxy Telegram bot started. Waiting for .txt or .zip files...")
    application.run_polling()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
