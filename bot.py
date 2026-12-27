#!/usr/bin/env python3
"""Telegram bot front-end for script.py (only the configured chat is accepted)."""

import asyncio
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

try:
    from telegram.ext import Application, MessageHandler, filters
except ImportError:
    Application = None
    MessageHandler = None
    filters = None


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPT_PATH = os.path.join(BASE_DIR, "script.py")
CONFIG_PATH = os.path.join(BASE_DIR, "telegram.json")
OUTPUT_ROOT_NAME = "voxy_output"
PACIFIC_TZ = ZoneInfo("America/Los_Angeles")

BOT_TOKEN = ""
ALLOWED_CHAT_ID = ""
DOWNLOAD_BASE_URL = ""

WELCOME_TEXT = "👋 أرسل ملف .txt أو .zip وسأحوّله إلى صوت وأحفظ الناتج عندي."
UNSUPPORTED_TEXT = "⚠️ أرسل ملف .txt أو .zip فقط."

_processing_lock = None
_running_tasks = set()

# Run script.py's main() with its own Telegram notifications suppressed, so the
# bot's final summary is the only notification for a bot-triggered job.
SCRIPT_WRAPPER = r'''
import runpy, sys
script_path = sys.argv[1]
sys.argv = [script_path]
ns = runpy.run_path(script_path, run_name="voxy_script")
if "send_telegram_message" in ns:
    ns["send_telegram_message"] = lambda text: False
if "prepare_telegram_config" in ns:
    ns["prepare_telegram_config"] = lambda: None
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


def sanitize_upload_name(file_name):
    """Return a safe .txt/.zip basename, or None if the file is not accepted."""
    if not isinstance(file_name, str):
        return None
    name = os.path.basename(file_name.replace("\\", "/")).strip()
    if not name or name in (".", ".."):
        return None
    stem, ext = os.path.splitext(name)
    if not stem or ext.lower() not in (".txt", ".zip"):
        return None
    return name


def output_zip_path(file_name, base_dir=None):
    """Expected result path produced by script.py for this input filename."""
    base = base_dir or BASE_DIR
    stem = os.path.splitext(os.path.basename(file_name))[0]
    return os.path.join(base, OUTPUT_ROOT_NAME, stem + ".zip")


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


def pacific_today(now_ts=None):
    ts = time.time() if now_ts is None else now_ts
    return datetime.fromtimestamp(ts, PACIFIC_TZ).strftime("%Y-%m-%d")


def next_pacific_midnight_epoch(now_ts=None):
    ts = time.time() if now_ts is None else now_ts
    now = datetime.fromtimestamp(ts, PACIFIC_TZ)
    next_day = now.date() + timedelta(days=1)
    midnight = datetime(next_day.year, next_day.month, next_day.day, tzinfo=PACIFIC_TZ)
    return midnight.timestamp()


def summarize_keys_status(base_dir=None, now_ts=None):
    """Return (active, exhausted_or_unavailable, total) using script.py's db rules."""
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
    records = db.get("keys") if isinstance(db.get("keys"), dict) else {}

    active = 0
    for key in keys:
        fp = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
        rec = records.get(fp)
        if not isinstance(rec, dict):
            active += 1
            continue
        if rec.get("invalid"):
            continue
        if rec.get("date") != today:
            active += 1
            continue
        if rec.get("exhausted"):
            try:
                until = float(rec.get("exhausted_until") or 0)
            except (TypeError, ValueError):
                until = 0.0
            if until <= 0:
                until = next_pacific_midnight_epoch(now)
            if now < until:
                continue
        try:
            cooldown_until = float(rec.get("cooldown_until") or 0)
        except (TypeError, ValueError):
            cooldown_until = 0.0
        if cooldown_until > now:
            continue
        if token_limit > 0 and (rec.get("used_tokens_today", 0) or 0) >= token_limit:
            continue
        active += 1

    total = len(keys)
    return active, total - active, total


def format_started_message(file_name, size):
    return (
        f"📥 تم استلام الملف: {file_name}\n"
        f"📦 الحجم: {format_file_size(size)}\n"
        f"⏳ بدأت المعالجة..."
    )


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
        lines.append(
            f"📁 الناتج: {display_output_path(output_zip, base)} ({format_file_size(size)})"
        )
        link = build_download_link(download_base_url, output_zip)
        if link:
            lines.append(f"🔗 التحميل: {link}")
    else:
        lines = [f"❌ فشلت المعالجة: {file_name}", "📁 الناتج: غير متاح"]
    lines.append(f"⏱️ الوقت: {format_elapsed_time(elapsed_seconds)}")
    if not success:
        reason = short_error_reason(log)
        if reason:
            lines.append(f"⚠️ السبب: {reason}")
    key_counts = summarize_keys_status(base)
    if key_counts is None:
        lines.append("🔑 المفاتيح: الحالة غير متاحة")
    else:
        active, inactive, total = key_counts
        lines.append(
            f"🔑 المفاتيح: {active} نشط | {inactive} منتهي/مستنفد (الإجمالي {total})"
        )
    return "\n".join(lines)


def get_processing_lock():
    global _processing_lock
    if _processing_lock is None:
        _processing_lock = asyncio.Lock()
    return _processing_lock


async def run_script_for_file(file_name):
    """Run script.py asynchronously, passing the filename to its input() prompt."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        SCRIPT_WRAPPER,
        SCRIPT_PATH,
        cwd=BASE_DIR,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        stdout, _ = await proc.communicate((file_name + "\n").encode("utf-8"))
    except Exception:
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode, stdout.decode("utf-8", errors="replace")


async def send_summary(bot, chat_id, text):
    try:
        await bot.send_message(chat_id=chat_id, text=text)
    except Exception as e:
        print(f"Failed to send Telegram summary: {type(e).__name__}")


async def process_upload(bot, chat_id, file_name):
    """Wait for the current job, run script.py, then send one final summary."""
    async with get_processing_lock():
        output_zip = output_zip_path(file_name)
        started = time.monotonic()
        try:
            returncode, log = await run_script_for_file(file_name)
        except Exception as e:
            returncode = None
            log = f"Could not start script.py: {type(e).__name__}: {e}"
        elapsed = time.monotonic() - started

        print(f"--- script.py finished for {file_name} (exit {returncode}) ---")
        if log.strip():
            print(log.rstrip())

        success = was_successful(returncode, log, output_zip)
        summary = build_finished_summary(file_name, success, output_zip, elapsed, log)
        await send_summary(bot, chat_id, summary)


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

    await message.reply_text(format_started_message(file_name, upload_size))
    task = asyncio.create_task(process_upload(context.bot, chat_id, file_name))
    _running_tasks.add(task)
    task.add_done_callback(_running_tasks.discard)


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
    if text.startswith("/start") or text.startswith("/help"):
        await message.reply_text(WELCOME_TEXT)
    elif text:
        await message.reply_text(UNSUPPORTED_TEXT)


def main():
    global BOT_TOKEN, ALLOWED_CHAT_ID, DOWNLOAD_BASE_URL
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

    application = Application.builder().token(BOT_TOKEN).build()
    application.add_handler(MessageHandler(filters.ALL, handle_message))
    print("voxy Telegram bot started. Waiting for .txt or .zip files...")
    application.run_polling()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
