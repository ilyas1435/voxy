import os
import glob
import time
import wave
import json
import shutil
import base64
import hashlib
import importlib.util
import subprocess
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo
import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_article_extractor():
    path = os.path.join(BASE_DIR, "article_extractor.py")
    if not os.path.isfile(path):
        return None
    spec = importlib.util.spec_from_file_location("voxy_article_extractor", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"article_extractor.py not found at {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["voxy_article_extractor"] = module
    spec.loader.exec_module(module)
    return module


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


article_extractor = _load_article_extractor()
translator = _load_translator()
INPUT_OPTIONS = {}
API_KEYS_FILE = os.path.join(BASE_DIR, "api_keys.json")
DB_FILE = os.path.join(BASE_DIR, "db.json")
JOBS_FILE = os.path.join(BASE_DIR, "jobs.json")
TELEGRAM_FILE = os.path.join(BASE_DIR, "telegram.json")

WORK_ROOT_NAME = "voxy_work"
OUTPUT_ROOT_NAME = "voxy_output"
BOOK_ZIPS_DIR_NAME = "_voxy_book_zips"  # per-book zips staged inside a zip job work dir
PACIFIC_TZ = ZoneInfo("America/Los_Angeles")  # Gemini daily quota reset timezone

MAX_CHARS_PER_CHUNK = 10000          # max characters per API request
MAX_AUDIO_SECONDS = 2 * 60 * 60     # max duration per output audio file (2 hours)
MP3_BITRATE = "32k"                 # MP3 quality
MIN_TAIL_SECONDS = 5 * 60           # merge last group with previous if shorter than this
SENTENCE_ENDINGS = ".!?؟…"

# Transient server errors (5xx/network) are retried with exponential backoff
# independently of key rotation. Key errors reset this budget; a chunk gives up
# only after this continuous transient failure window or safety failure cap.
TRANSIENT_RETRY_MAX_SECONDS = 30 * 60
TRANSIENT_MAX_FAILURES = 20
TRANSIENT_BACKOFF_START_SECONDS = 15
TRANSIENT_BACKOFF_MAX_SECONDS = 120

DEFAULT_SETTINGS = {
    # Model and voice can be changed in db.json without editing this script.
    "model": "gemini-3.8-flash-tts",
    "voice_name": "Charon",
    # MP3 bitrate in kbps (32 = small files with clear speech; 64/128 for higher quality).
    "mp3_bitrate": 32,
    # 0 = no token-based limit; keys are only skipped when the API rejects them
    # (e.g. 429) until the daily reset. Set a number to skip keys after that many
    # tokens have been used today.
    "token_limit_per_key": 0,
    # When every key is used up, wait and retry automatically so long server
    # runs can finish without manual intervention.
    "auto_wait_for_keys": True,
    # Maximum continuous wait (hours) while all keys are unavailable.
    "max_key_wait_hours": 48,
    # Delay between chunks after a successful request (0 = no delay).
    "delay_between_chunks_seconds": 0,
    # Minimum seconds between requests using the same API key (0 = disabled).
    "min_key_interval_seconds": 0,
}

current_key_index = 0
stop_everything = False
API_KEYS = []
DB = {}
JOBS = {}


def pacific_now(now_ts=None):
    ts = time.time() if now_ts is None else now_ts
    return datetime.fromtimestamp(ts, PACIFIC_TZ)


def today_str(now_ts=None):
    """Quota day in Gemini's reset timezone (Pacific Time)."""
    return pacific_now(now_ts).strftime("%Y-%m-%d")


def next_pacific_midnight_epoch(now_ts=None):
    """UTC epoch timestamp of the next midnight in Pacific Time."""
    now = pacific_now(now_ts)
    next_day = now.date() + timedelta(days=1)
    midnight = datetime(next_day.year, next_day.month, next_day.day, tzinfo=PACIFIC_TZ)
    return midnight.timestamp()


def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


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


# ---------------------------------------------------------------------------
# Optional Telegram notifications (telegram.json next to the script).
# Missing/empty config or send failures never stop the main work.
# ---------------------------------------------------------------------------
def display_path(path):
    if not path:
        return ""
    try:
        rel = os.path.relpath(path, os.getcwd())
    except ValueError:
        return path
    if rel == "." or rel == ".." or rel.startswith(".." + os.sep):
        return path
    return rel.replace(os.sep, "/")


def load_telegram_config():
    if not os.path.isfile(TELEGRAM_FILE):
        return None
    try:
        with open(TELEGRAM_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, TypeError) as e:
        print(f"Warning: could not read {TELEGRAM_FILE} ({e}); Telegram notifications skipped.")
        return None
    if not isinstance(data, dict) or data.get("enabled", True) is False:
        return None
    token = data.get("bot_token")
    chat_id = data.get("chat_id", "")
    if not isinstance(token, str) or not token.strip():
        return None
    if isinstance(chat_id, (int, float)):
        chat_id = str(int(chat_id))
    if not isinstance(chat_id, str):
        chat_id = ""
    return {"bot_token": token.strip(), "chat_id": chat_id.strip()}


def save_telegram_chat_id(chat_id):
    try:
        with open(TELEGRAM_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return False
        data["chat_id"] = str(chat_id)
        tmp_path = TELEGRAM_FILE + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, TELEGRAM_FILE)
        return True
    except (OSError, ValueError, TypeError):
        return False


def discover_telegram_chat_id(token):
    """Find a chat id from recent bot updates (user must have messaged the bot)."""
    try:
        url = f"https://api.telegram.org/bot{token}/getUpdates"
        response = requests.get(url, timeout=8)
        if response.status_code != 200:
            return ""
        data = response.json()
        if not isinstance(data, dict) or not data.get("ok"):
            return ""
        for update in reversed(data.get("result") or []):
            if not isinstance(update, dict):
                continue
            msg = (
                update.get("message")
                or update.get("edited_message")
                or update.get("channel_post")
                or update.get("my_chat_member")
                or {}
            )
            chat = msg.get("chat") if isinstance(msg, dict) else None
            if isinstance(chat, dict) and chat.get("id") is not None:
                return str(chat["id"])
    except Exception:
        return ""
    return ""


def prepare_telegram_config():
    cfg = load_telegram_config()
    if not cfg or cfg.get("chat_id"):
        return cfg
    chat_id = discover_telegram_chat_id(cfg["bot_token"])
    if chat_id:
        save_telegram_chat_id(chat_id)
        cfg["chat_id"] = chat_id
    return cfg


def send_telegram_message(text):
    cfg = load_telegram_config()
    if not cfg or not cfg.get("chat_id"):
        return False
    token = cfg["bot_token"]
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {"chat_id": cfg["chat_id"], "text": text}
    try:
        response = requests.post(url, json=payload, timeout=15)
        try:
            data = response.json()
            ok = isinstance(data, dict) and bool(data.get("ok"))
        except ValueError:
            ok = 200 <= response.status_code < 300
        if not ok:
            print(f"Warning: Telegram notification failed (status {response.status_code}); continuing.")
            return False
        return True
    except Exception:
        # Do not print the exception: it may contain the bot token in the URL.
        print("Warning: Telegram notification failed (network error); continuing.")
        return False


def split_translate_flag(text):
    """Strip a standalone translation flag (ترجم/tr/t) from user input."""
    if translator is not None:
        return translator.parse_translate_flag(text)
    import re
    match = re.search(r"(?<![\w.])(?:ترجم|tr|t)(?![\w.])", str(text or ""), re.IGNORECASE)
    if not match:
        return str(text or "").strip(), False
    cleaned = (str(text)[: match.start()] + " " + str(text)[match.end() :]).strip()
    return " ".join(cleaned.split()), True


def split_input_flags(text):
    """Return (text, wants_translate, wants_direct_mp3) for local inputs."""
    cleaned, wants_translate = split_translate_flag(text)
    tokens = cleaned.split()
    direct_mp3 = any(token.lower() == "mp3" for token in tokens)
    if direct_mp3:
        cleaned = " ".join(token for token in tokens if token.lower() != "mp3")
    return cleaned, wants_translate, direct_mp3


def translated_txt_path(txt_path):
    base, ext = os.path.splitext(txt_path)
    return base + "-ar" + ext


def translate_txt_for_tts(txt_path, cache_dir=None):
    """Create/reuse the Arabic translated txt; return path or None on failure."""
    if translator is None:
        print("Error: translator.py is required for translation.")
        return None
    src = os.path.abspath(txt_path)
    dest = translated_txt_path(src)
    if os.path.isfile(dest):
        try:
            if os.path.getmtime(dest) >= os.path.getmtime(src):
                return dest
        except OSError:
            pass
    cache_dir = cache_dir or os.path.join(os.getcwd(), WORK_ROOT_NAME, "_translate_cache")
    os.makedirs(cache_dir, exist_ok=True)
    cache_path = os.path.join(
        cache_dir, hashlib.sha256(src.encode("utf-8")).hexdigest()[:24] + ".json"
    )
    print(f"Translating {os.path.basename(txt_path)} to Arabic...")
    try:
        translator.translate_file(src, dest, cache_path=cache_path)
    except Exception as e:
        print(f"Error: translation failed for {txt_path}: {e}")
        return None
    print(f"Translation saved: {os.path.basename(dest)}")
    return dest


def process_txt_input(txt_path, index, total_files, translate=False, package_output=True,
                      cache_dir=None, direct_mp3=False):
    """Optionally translate a txt input, then convert it to speech."""
    work_txt = txt_path
    if translate:
        work_txt = translate_txt_for_tts(txt_path, cache_dir=cache_dir)
        if not work_txt:
            return "failed"
    if direct_mp3:
        return process_txt_file(
            work_txt, index, total_files, package_output=False,
            output_dir=os.path.join(os.getcwd(), OUTPUT_ROOT_NAME),
        )
    return process_txt_file(work_txt, index, total_files, package_output=package_output)


def notify_standalone_completed(base_name, output_zip, audio_count, elapsed_seconds):
    text = (
        f"✅ تم الانتهاء من: {base_name}.txt\n"
        f"📦 {display_path(output_zip)} | ⏱️ {format_elapsed_time(elapsed_seconds)}"
    )
    send_telegram_message(text)


def notify_zip_file_completed(
    job_id, zip_name, rel_txt, audio_count, elapsed_seconds, book_zip=None
):
    result = book_zip or f"#{job_id} ({zip_name})"
    text = (
        f"✅ تم: {rel_txt}\n"
        f"📚 {result} | ⏱️ {format_elapsed_time(elapsed_seconds)}"
    )
    send_telegram_message(text)


def notify_zip_job_completed(
    job_id, zip_name, output_zip, packed_mp3s,
    completed_count, skipped_count, failed_count, elapsed_seconds,
    book_count=None
):
    books = f" | 📚 {book_count} كتاب" if book_count is not None else ""
    text = (
        f"🎉 اكتملت المهمة #{job_id}: {zip_name}\n"
        f"📦 {display_path(output_zip)}{books} | ⏱️ {format_elapsed_time(elapsed_seconds)}"
    )
    send_telegram_message(text)


def key_fingerprint(key):
    """Stable short id for a key so the database never stores the raw secret."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Simple JSON database (db.json): settings, state and per-key usage.
# Use get_setting/set_setting for any new setting or variable to persist.
# ---------------------------------------------------------------------------
def default_db():
    return {
        "version": 1,
        "settings": dict(DEFAULT_SETTINGS),
        "state": {
            "last_key_fingerprint": "",
            "wait_started_epoch": 0,
            "next_key_reset_at": 0,
        },
        "keys": {},
    }


def load_db():
    db = default_db()
    if os.path.isfile(DB_FILE):
        try:
            with open(DB_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                for section in ("settings", "state", "keys"):
                    if isinstance(loaded.get(section), dict):
                        db[section].update(loaded[section])
        except (OSError, ValueError, TypeError) as e:
            print(f"Warning: could not read {DB_FILE} ({e}); starting with a fresh database.")
    return db


def save_db(db=None):
    if db is None:
        db = DB
    tmp_path = DB_FILE + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp_path, DB_FILE)


def get_setting(name, default=None):
    return DB.get("settings", {}).get(name, default)


def set_setting(name, value):
    DB.setdefault("settings", {})[name] = value
    save_db()


def get_key_record(db, key):
    """Return the per-key record, resetting daily counters when the date changes."""
    fp = key_fingerprint(key)
    keys = db.setdefault("keys", {})
    today = today_str()
    rec = keys.get(fp)
    if not isinstance(rec, dict):
        rec = {}
        keys[fp] = rec

    if rec.get("date") != today:
        rec["date"] = today
        rec["used_tokens_today"] = 0
        rec["requests_today"] = 0
        rec["exhausted"] = False
        rec["exhausted_date"] = ""
        rec["exhausted_until"] = 0
        rec["cooldown_until"] = 0
        rec["rate_limit_count"] = 0

    rec.setdefault("used_tokens_today", 0)
    rec.setdefault("total_tokens_used", 0)
    rec.setdefault("requests_today", 0)
    rec.setdefault("total_requests", 0)
    rec.setdefault("exhausted", False)
    rec.setdefault("exhausted_date", "")
    rec.setdefault("exhausted_until", 0)
    rec.setdefault("cooldown_until", 0)
    rec.setdefault("rate_limit_count", 0)
    rec.setdefault("invalid", False)
    rec.setdefault("last_used", "")
    rec.setdefault("last_used_epoch", 0)

    now = time.time()
    if rec.get("exhausted"):
        try:
            until = float(rec.get("exhausted_until") or 0)
        except (TypeError, ValueError):
            until = 0.0
        if until <= 0:
            # Legacy record from the old daily-exhaustion scheme.
            until = next_pacific_midnight_epoch(now)
            rec["exhausted_until"] = until
        if now >= until:
            rec["exhausted"] = False
            rec["exhausted_date"] = ""
            rec["exhausted_until"] = 0

    if rec.get("cooldown_until"):
        try:
            cooldown_until = float(rec.get("cooldown_until"))
        except (TypeError, ValueError):
            cooldown_until = 0.0
        if now >= cooldown_until:
            rec["cooldown_until"] = 0
    return rec


def is_key_disabled(key):
    disabled = get_setting("disabled_key_fingerprints", []) or []
    return isinstance(disabled, list) and key_fingerprint(key) in disabled


def is_key_available(key):
    if is_key_disabled(key):
        return False
    rec = get_key_record(DB, key)
    if rec.get("invalid"):
        return False
    if rec.get("exhausted"):
        return False
    try:
        if float(rec.get("cooldown_until") or 0) > time.time():
            return False
    except (TypeError, ValueError):
        pass
    limit = get_setting("token_limit_per_key", 0) or 0
    if limit > 0 and rec.get("used_tokens_today", 0) >= limit:
        return False
    return True


def find_starting_key_index():
    """Start from the last valid key if it is still usable, else move forward."""
    total = len(API_KEYS)
    if total == 0:
        return None

    last_fp = DB.get("state", {}).get("last_key_fingerprint") or ""
    start = 0
    if last_fp:
        for idx, key in enumerate(API_KEYS):
            if key_fingerprint(key) == last_fp:
                start = idx
                break

    for offset in range(total):
        idx = (start + offset) % total
        if is_key_available(API_KEYS[idx]):
            return idx
    return None


def mark_key_exhausted(key):
    """Daily quota is used up; key becomes available again at next Pacific midnight."""
    rec = get_key_record(DB, key)
    rec["exhausted"] = True
    rec["exhausted_date"] = today_str()
    rec["exhausted_until"] = next_pacific_midnight_epoch()
    rec["last_used"] = now_str()
    save_db()


def mark_key_invalid(key):
    """Key is rejected as invalid/unauthorized; never use it again."""
    rec = get_key_record(DB, key)
    rec["invalid"] = True
    rec["last_used"] = now_str()
    save_db()


def mark_key_cooldown(key, retry_after=None):
    """Temporary rate limit; cool down this key without burning the whole day."""
    rec = get_key_record(DB, key)
    strikes = int(rec.get("rate_limit_count", 0) or 0) + 1
    seconds = None
    if retry_after is not None:
        try:
            value = float(retry_after)
            if value > 0:
                seconds = max(1.0, min(value, 3600.0))
        except (TypeError, ValueError):
            seconds = None
    if seconds is None:
        seconds = min(60.0 * (2 ** min(strikes - 1, 5)), 1800.0)
    rec["rate_limit_count"] = strikes
    rec["cooldown_until"] = time.time() + seconds
    rec["last_used"] = now_str()
    save_db()
    return seconds


def record_key_success(key, tokens):
    rec = get_key_record(DB, key)
    rec["used_tokens_today"] = rec.get("used_tokens_today", 0) + tokens
    rec["total_tokens_used"] = rec.get("total_tokens_used", 0) + tokens
    rec["requests_today"] = rec.get("requests_today", 0) + 1
    rec["total_requests"] = rec.get("total_requests", 0) + 1
    rec["cooldown_until"] = 0
    rec["rate_limit_count"] = 0
    rec["invalid"] = False
    rec["last_used"] = now_str()
    state = DB.setdefault("state", {})
    state["last_key_fingerprint"] = key_fingerprint(key)
    state["wait_started_epoch"] = 0
    state["next_key_reset_at"] = 0
    save_db()


def load_api_keys():
    if not os.path.isfile(API_KEYS_FILE):
        raise FileNotFoundError(f"API keys file not found: {API_KEYS_FILE}")

    with open(API_KEYS_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)

    keys = data.get("api_keys", []) if isinstance(data, dict) else data
    if not isinstance(keys, list):
        raise ValueError('api_keys.json must contain a JSON list of keys or {"api_keys": [...]}')

    keys = [k.strip() for k in keys if isinstance(k, str) and k.strip()]
    if not keys:
        raise ValueError("No API keys found in api_keys.json")
    return keys


# ---------------------------------------------------------------------------
# Jobs tracking (jobs.json): one numeric record per zip operation.
# ---------------------------------------------------------------------------
def default_jobs():
    return {
        "version": 1,
        "next_id": 1,
        "jobs": {},
    }


def load_jobs():
    jobs = default_jobs()
    if os.path.isfile(JOBS_FILE):
        try:
            with open(JOBS_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                if isinstance(loaded.get("jobs"), dict):
                    jobs["jobs"] = loaded["jobs"]
                try:
                    jobs["next_id"] = int(loaded.get("next_id", 1))
                except (TypeError, ValueError):
                    pass
        except (OSError, ValueError, TypeError) as e:
            print(f"Warning: could not read {JOBS_FILE} ({e}); starting with a fresh jobs file.")

    highest = 0
    for job_key in jobs["jobs"]:
        try:
            highest = max(highest, int(job_key))
        except (TypeError, ValueError):
            pass
    jobs["next_id"] = max(jobs["next_id"], highest + 1, 1)
    return jobs


def save_jobs(jobs=None):
    if jobs is None:
        jobs = JOBS
    tmp_path = JOBS_FILE + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(jobs, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp_path, JOBS_FILE)


def update_job(job, **fields):
    job.update(fields)
    job["updated_at"] = now_str()
    save_jobs()


def get_model_name():
    value = get_setting("model", DEFAULT_SETTINGS["model"])
    value = str(value).strip() if value is not None else ""
    return value or DEFAULT_SETTINGS["model"]


def get_voice_name():
    value = get_setting("voice_name", DEFAULT_SETTINGS["voice_name"])
    value = str(value).strip() if value is not None else ""
    return value or DEFAULT_SETTINGS["voice_name"]


def normalize_mp3_bitrate(value):
    """Return a valid ffmpeg bitrate label such as '32k' (default 32 kbps)."""
    default = DEFAULT_SETTINGS["mp3_bitrate"]
    if isinstance(value, str):
        text = value.strip().lower()
        if text.endswith("k"):
            text = text[:-1].strip()
    else:
        text = str(value).strip()
    try:
        kbps = int(float(text))
    except (TypeError, ValueError):
        kbps = default
    if kbps <= 0:
        kbps = default
    return f"{kbps}k"


def get_mp3_bitrate():
    """Read settings.mp3_bitrate from db.json; default is 32 kbps."""
    return normalize_mp3_bitrate(
        get_setting("mp3_bitrate", DEFAULT_SETTINGS["mp3_bitrate"])
    )


def get_url():
    key = API_KEYS[current_key_index]
    p1 = "https://"
    p2 = "generativelanguage."
    p3 = "googleapis.com"
    p4 = f"/v1beta/models/{get_model_name()}:generateContent?key={key}"
    return p1 + p2 + p3 + p4


def earliest_key_available_epoch():
    """Earliest timestamp when any valid key may become available; None if all invalid."""
    now = time.time()
    next_reset = next_pacific_midnight_epoch(now)
    earliest = None
    valid_keys = 0
    limit = get_setting("token_limit_per_key", 0) or 0

    for key in API_KEYS:
        if is_key_disabled(key):
            continue
        rec = get_key_record(DB, key)
        if rec.get("invalid"):
            continue
        valid_keys += 1
        blockers = []
        if rec.get("exhausted"):
            try:
                blockers.append(float(rec.get("exhausted_until") or next_reset))
            except (TypeError, ValueError):
                blockers.append(next_reset)
        try:
            cooldown_until = float(rec.get("cooldown_until") or 0)
        except (TypeError, ValueError):
            cooldown_until = 0.0
        if cooldown_until > now:
            blockers.append(cooldown_until)
        if limit > 0 and rec.get("used_tokens_today", 0) >= limit:
            blockers.append(next_reset)
        if not blockers:
            return now
        key_ready = max(blockers)
        if earliest is None or key_ready < earliest:
            earliest = key_ready

    if valid_keys == 0:
        return None
    return earliest if earliest is not None else now


def wait_for_available_key():
    """Sleep until the earliest key reset/cooldown or the max wait deadline."""
    try:
        max_hours = float(get_setting("max_key_wait_hours", 48))
    except (TypeError, ValueError):
        max_hours = 48.0
    max_seconds = max(0.0, max_hours * 3600.0)
    state = DB.setdefault("state", {})
    now = time.time()
    try:
        started = float(state.get("wait_started_epoch") or 0)
    except (TypeError, ValueError):
        started = 0.0
    if started <= 0:
        started = now
        state["wait_started_epoch"] = started
        save_db()
    deadline = started + max_seconds
    announced = False

    while True:
        target = earliest_key_available_epoch()
        if target is None:
            print("\nAll API keys are invalid or disabled. Fix api_keys.json and run again.")
            state["wait_started_epoch"] = 0
            state["next_key_reset_at"] = 0
            save_db()
            return False
        now = time.time()
        if now >= target:
            return True
        if now >= deadline:
            print(
                f"\nAll API keys are unavailable. Reached maximum wait time "
                f"({max_hours:g} hours); saving state and stopping."
            )
            state["wait_started_epoch"] = 0
            state["next_key_reset_at"] = 0
            save_db()
            return False
        state["next_key_reset_at"] = target
        save_db()
        if not announced:
            target_local = pacific_now(target).strftime("%Y-%m-%d %H:%M %Z")
            print(f"\nAll API keys are unavailable. Waiting until {target_local} ...")
            announced = True
        sleep_until = min(target, deadline)
        remaining = max(0.0, sleep_until - now)
        if remaining <= 0:
            continue
        chunk = min(remaining, 3600.0)
        time.sleep(chunk)
        if chunk < remaining:
            left = max(0.0, min(target, deadline) - time.time())
            print(f"Still waiting for API keys ({left / 3600.0:.1f}h left)...")


def switch_api_key():
    global current_key_index
    total = len(API_KEYS)
    if total == 0:
        return False

    while True:
        for offset in range(1, total + 1):
            idx = (current_key_index + offset) % total
            if is_key_available(API_KEYS[idx]):
                current_key_index = idx
                state = DB.setdefault("state", {})
                state["last_key_fingerprint"] = key_fingerprint(API_KEYS[idx])
                if state.get("wait_started_epoch") or state.get("next_key_reset_at"):
                    state["wait_started_epoch"] = 0
                    state["next_key_reset_at"] = 0
                save_db()
                print(f"\nSwitched to API key {idx + 1}/{total}.")
                return True

        if not get_setting("auto_wait_for_keys", True):
            print("\nAll API keys are used up for today! Run again tomorrow to resume from where it stopped.")
            return False
        if not wait_for_available_key():
            return False


def advance_key_if_available():
    """Quietly move to the next available key for round-robin usage; never waits."""
    global current_key_index
    total = len(API_KEYS)
    if total <= 1:
        return
    for offset in range(1, total + 1):
        idx = (current_key_index + offset) % total
        if is_key_available(API_KEYS[idx]):
            if idx != current_key_index:
                current_key_index = idx
                state = DB.setdefault("state", {})
                state["last_key_fingerprint"] = key_fingerprint(API_KEYS[idx])
                save_db()
            return


def enforce_key_request_interval(key, key_index=None):
    """Wait only the remaining per-key interval, then mark the key as just used."""
    try:
        interval = float(get_setting("min_key_interval_seconds", 0) or 0)
    except (TypeError, ValueError):
        interval = 0.0
    rec = get_key_record(DB, key)
    try:
        last_used_epoch = float(rec.get("last_used_epoch", 0) or 0)
    except (TypeError, ValueError):
        last_used_epoch = 0.0

    if interval > 0 and last_used_epoch > 0:
        remaining = interval - (time.time() - last_used_epoch)
        if remaining > 0:
            label = key_index if key_index is not None else current_key_index
            print(
                f"   Waiting {remaining:.1f}s before reusing API key "
                f"#{label + 1} (minimum interval {interval:g}s)..."
            )
            time.sleep(remaining)

    rec["last_used_epoch"] = time.time()
    rec["last_used"] = now_str()
    save_db()


def split_into_sentences(text):
    """Split text into complete sentences while keeping punctuation at the end."""
    sentences = []
    buf = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch == "\n":
            sentence = "".join(buf).strip()
            if sentence:
                sentences.append(sentence)
            buf = []
            i += 1
            continue

        buf.append(ch)
        if ch in SENTENCE_ENDINGS:
            # Include repeated punctuation/quotes/brackets right after the ending mark
            j = i + 1
            while j < n and text[j] in SENTENCE_ENDINGS + "\"'»”’)]}":
                buf.append(text[j])
                j += 1
            if j >= n or text[j].isspace():
                sentence = "".join(buf).strip()
                if sentence:
                    sentences.append(sentence)
                buf = []
                i = j
                continue
        i += 1

    sentence = "".join(buf).strip()
    if sentence:
        sentences.append(sentence)
    return sentences


def hard_split_text(text, max_chars):
    """Force-split an overlong sentence at word boundaries."""
    pieces = []
    while len(text) > max_chars:
        cut = text.rfind(" ", 0, max_chars)
        if cut <= 0:
            cut = max_chars
        piece = text[:cut].strip()
        if piece:
            pieces.append(piece)
        text = text[cut:].strip()
    if text:
        pieces.append(text)
    return pieces


def split_text_smartly(text, max_chars=MAX_CHARS_PER_CHUNK):
    """Split text into chunks <= max_chars, ending each chunk at a sentence end."""
    chunks = []
    current = ""

    for sentence in split_into_sentences(text):
        if len(sentence) > max_chars:
            pieces = hard_split_text(sentence, max_chars)
        else:
            pieces = [sentence]

        for piece in pieces:
            if not current:
                current = piece
            elif len(current) + 1 + len(piece) <= max_chars:
                current += " " + piece
            else:
                chunks.append(current)
                current = piece

    if current:
        chunks.append(current)
    return chunks


def merge_wav_files(part_files, output_file):
    """Stream-merge wav parts and verify matching audio properties."""
    params = None
    with wave.open(output_file, "wb") as out_wf:
        for file_path in part_files:
            with wave.open(file_path, "rb") as wf:
                current = (wf.getnchannels(), wf.getsampwidth(), wf.getframerate())
                if params is None:
                    params = current
                    out_wf.setnchannels(current[0])
                    out_wf.setsampwidth(current[1])
                    out_wf.setframerate(current[2])
                elif current != params:
                    raise ValueError(
                        f"Audio properties mismatch in {file_path}: {current} != {params}"
                    )

                while True:
                    frames = wf.readframes(24000 * 10)
                    if not frames:
                        break
                    out_wf.writeframes(frames)


def get_wav_duration(file_path):
    with wave.open(file_path, "rb") as wf:
        rate = wf.getframerate()
        return wf.getnframes() / float(rate) if rate else 0.0


def is_valid_wav_file(file_path):
    """True when an existing part is a readable WAV with actual audio frames."""
    try:
        if os.path.getsize(file_path) <= 100:
            return False
        with wave.open(file_path, "rb") as wf:
            return (
                wf.getnchannels() > 0
                and wf.getframerate() > 0
                and wf.getnframes() > 0
            )
    except Exception:
        return False


def group_parts_by_duration(part_files, max_seconds=None, min_tail_seconds=None):
    """Group parts into audio files; each group ends at a part/sentence boundary
    and reaches at least the max duration (may go slightly over 2 hours rather
    than cutting speech in the middle of a sentence).
    """
    if max_seconds is None:
        max_seconds = MAX_AUDIO_SECONDS
    if min_tail_seconds is None:
        min_tail_seconds = MIN_TAIL_SECONDS

    groups = []
    current = []
    current_duration = 0.0

    for part_file in part_files:
        current.append(part_file)
        current_duration += get_wav_duration(part_file)
        if current_duration >= max_seconds:
            groups.append(current)
            current = []
            current_duration = 0.0

    if current:
        groups.append(current)

    # Merge a very short last group with the previous one for a better split
    if len(groups) >= 2:
        last_duration = sum(get_wav_duration(p) for p in groups[-1])
        if last_duration < min_tail_seconds:
            groups[-2].extend(groups[-1])
            groups.pop()

    return groups


def output_paths_for_base(base_path, group_count):
    """Final mp3 names: one file -> base.mp3, several -> base_part01.mp3 ..."""
    if group_count == 1:
        return [base_path + ".mp3"]
    return [f"{base_path}_part{i:02d}.mp3" for i in range(1, group_count + 1)]


def standalone_output_zip_path(base_path):
    """Zip name for a standalone txt output: voxy_output/<base_name>.zip."""
    return os.path.join(os.getcwd(), OUTPUT_ROOT_NAME, os.path.basename(base_path) + ".zip")


def is_mp3_zip_for_base(zip_path, base_name):
    """Return True if zip_path exists and contains only mp3s for this book base."""
    if not os.path.isfile(zip_path) or os.path.getsize(zip_path) <= 0:
        return False
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = [name for name in zf.namelist() if not name.endswith("/")]
    except (OSError, zipfile.BadZipFile):
        return False
    if not names:
        return False
    for name in names:
        if not name.lower().endswith(".mp3"):
            return False
        stem = name[:-4]
        if stem == base_name:
            continue
        if stem.startswith(base_name + "_part"):
            suffix = stem[len(base_name) + 5:]
            if suffix.isdigit():
                continue
        return False
    return True


def is_standalone_output_zip(zip_path, base_path):
    """Return True if zip_path exists and contains only this base's mp3 files."""
    return is_mp3_zip_for_base(zip_path, os.path.basename(base_path))


def book_zip_name_for_txt(rel_txt):
    """Name of one book's zip inside the master archive (same folders as the txt)."""
    rel = rel_txt.replace("\\", "/").lstrip("/")
    root, _ = os.path.splitext(rel)
    return root + ".zip"


def book_zip_staging_path(work_dir, rel_txt):
    """Absolute path of a per-book zip staged inside a zip job's work folder."""
    rel_zip = book_zip_name_for_txt(rel_txt)
    return os.path.join(work_dir, BOOK_ZIPS_DIR_NAME, *rel_zip.split("/"))


def count_mp3s_in_zip(zip_path):
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            return sum(
                1 for name in zf.namelist()
                if not name.endswith("/") and name.lower().endswith(".mp3")
            )
    except (OSError, zipfile.BadZipFile):
        return 0


def package_mp3s_to_zip(zip_path, mp3_paths, delete_mp3s=True):
    """Write flat mp3s into zip_path, verify it, then delete the source mp3s."""
    if not mp3_paths:
        raise RuntimeError("No audio outputs to package")
    os.makedirs(os.path.dirname(zip_path), exist_ok=True)
    tmp_zip = zip_path + ".tmp"
    if os.path.exists(tmp_zip):
        os.remove(tmp_zip)
    members = []
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_STORED) as zf:
            for mp3_path in mp3_paths:
                if not os.path.isfile(mp3_path):
                    raise RuntimeError(f"Missing output file: {mp3_path}")
                name = os.path.basename(mp3_path)
                if name in members:
                    raise RuntimeError(f"Duplicate output name: {name}")
                members.append(name)
                zf.write(mp3_path, arcname=name)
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
    if delete_mp3s:
        for mp3_path in mp3_paths:
            try:
                os.remove(mp3_path)
            except OSError as e:
                print(f"Warning: could not remove {mp3_path}: {e}")
    return zip_path


def package_output_mp3s(base_path, mp3_paths):
    """Write mp3s into the standalone output zip, verify it, then delete the mp3s."""
    return package_mp3s_to_zip(standalone_output_zip_path(base_path), mp3_paths)


def get_ffmpeg_binary():
    """Return the ffmpeg executable from FFMPEG_BIN or PATH."""
    configured = os.environ.get("FFMPEG_BIN", "").strip()
    if configured:
        return configured
    return shutil.which("ffmpeg") or "ffmpeg"


def ffmpeg_available():
    """Check whether the configured ffmpeg executable can be launched."""
    configured = os.environ.get("FFMPEG_BIN", "").strip()
    if configured:
        if os.path.sep in configured or (os.path.altsep and os.path.altsep in configured):
            return os.path.isfile(configured) and os.access(configured, os.X_OK)
        return shutil.which(configured) is not None
    return shutil.which("ffmpeg") is not None


def convert_wav_to_mp3(wav_path, mp3_path, bitrate=None):
    bitrate_arg = get_mp3_bitrate() if bitrate is None else normalize_mp3_bitrate(bitrate)
    cmd = [
        get_ffmpeg_binary(), "-y", "-hide_banner", "-loglevel", "error",
        "-i", wav_path,
        "-codec:a", "libmp3lame", "-b:a", bitrate_arg,
        mp3_path,
    ]
    result = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True
    )
    if result.returncode != 0:
        raise RuntimeError(
            result.stderr.strip() or f"ffmpeg exited with code {result.returncode}"
        )


def stream_merge_wavs_to_mp3(part_files, mp3_path, bitrate=None):
    """Stream-merge validated wav parts directly into ffmpeg, avoiding a huge temp wav."""
    if not part_files:
        raise ValueError("No wav parts to merge")
    params = None
    for file_path in part_files:
        with wave.open(file_path, "rb") as wf:
            current = (wf.getnchannels(), wf.getsampwidth(), wf.getframerate())
            if wf.getnframes() <= 0:
                raise ValueError(f"Empty audio part: {file_path}")
            if params is None:
                params = current
            elif current != params:
                raise ValueError(
                    f"Audio properties mismatch in {file_path}: {current} != {params}"
                )
    channels, sampwidth, rate = params
    pcm_codecs = {1: "u8", 2: "s16le", 3: "s24le", 4: "s32le"}
    if sampwidth not in pcm_codecs:
        raise ValueError(f"Unsupported wav sample width: {sampwidth}")
    bitrate_arg = get_mp3_bitrate() if bitrate is None else normalize_mp3_bitrate(bitrate)
    cmd = [
        get_ffmpeg_binary(), "-y", "-hide_banner", "-loglevel", "error",
        "-f", pcm_codecs[sampwidth], "-ar", str(rate), "-ac", str(channels),
        "-i", "pipe:0",
        "-codec:a", "libmp3lame", "-b:a", bitrate_arg,
        mp3_path,
    ]
    proc = subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )
    try:
        for file_path in part_files:
            with wave.open(file_path, "rb") as wf:
                while True:
                    frames = wf.readframes(rate * 10)
                    if not frames:
                        break
                    try:
                        proc.stdin.write(frames)
                    except BrokenPipeError:
                        break
    except Exception:
        proc.kill()
        proc.wait()
        raise
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
    stderr_bytes = proc.stderr.read() if proc.stderr is not None else b""
    returncode = proc.wait()
    if returncode != 0:
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            stderr_text or f"ffmpeg exited with code {returncode}"
        )


def is_file_completed(base_path, temp_dir, package_output=False):
    """Completed means no temp dir is left and final output(s) exist."""
    if os.path.isdir(temp_dir):
        return False
    if package_output:
        return is_standalone_output_zip(standalone_output_zip_path(base_path), base_path)
    if os.path.exists(base_path + ".mp3"):
        return True
    return bool(glob.glob(base_path + "_part*.mp3"))


def convert_existing_wav(base_path, temp_dir):
    """Convert a completed legacy wav (from an older version) to mp3 and delete it."""
    legacy_wav = base_path + ".wav"
    if os.path.isdir(temp_dir) or not os.path.exists(legacy_wav):
        return False

    try:
        duration = get_wav_duration(legacy_wav)
    except Exception:
        return False

    if duration > MAX_AUDIO_SECONDS + 1:
        # Longer than 2 hours as a single file: skip it and regenerate split from text
        return False

    mp3_path = base_path + ".mp3"
    print(f"Converting existing wav {legacy_wav} to {mp3_path} (bitrate {get_mp3_bitrate()})...")
    convert_wav_to_mp3(legacy_wav, mp3_path)
    os.remove(legacy_wav)
    print(f"Created {mp3_path} and deleted {legacy_wav}.")
    return True


def extract_token_usage(data):
    usage = data.get("usageMetadata") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return 0
    total = usage.get("totalTokenCount")
    if isinstance(total, (int, float)):
        return int(total)
    prompt = usage.get("promptTokenCount") or 0
    candidates = usage.get("candidatesTokenCount") or 0
    if isinstance(prompt, (int, float)) and isinstance(candidates, (int, float)):
        return int(prompt + candidates)
    return 0


def parse_duration_seconds(value):
    """Parse values like 22, 22.5, or '22s' into seconds."""
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if text.endswith(("s", "S")):
            text = text[:-1].strip()
        try:
            return float(text)
        except ValueError:
            return None
    return None


def analyze_429_response(response):
    """Return (is_daily_quota, retry_after_seconds) for an HTTP 429 response."""
    retry_after = None
    text = getattr(response, "text", "") or ""
    data = None
    try:
        data = response.json()
    except Exception:
        data = None
    blob = text
    if isinstance(data, (dict, list)):
        try:
            blob += " " + json.dumps(data, ensure_ascii=False)
        except (TypeError, ValueError):
            pass

    headers = getattr(response, "headers", None)
    if headers:
        value = headers.get("Retry-After") or headers.get("retry-after")
        if value is not None:
            parsed = parse_duration_seconds(value)
            if parsed is None:
                try:
                    dt = parsedate_to_datetime(str(value))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    parsed = max(0.0, dt.timestamp() - time.time())
                except Exception:
                    parsed = None
            if parsed is not None:
                retry_after = parsed

    if isinstance(data, dict) and retry_after is None:
        error = data.get("error")
        if isinstance(error, dict):
            for detail in error.get("details", []) or []:
                if not isinstance(detail, dict):
                    continue
                rd = detail.get("retryDelay")
                if rd is not None:
                    parsed = parse_duration_seconds(rd)
                    if parsed is not None:
                        retry_after = parsed
                        break

    lower = blob.lower()
    daily_markers = (
        "perday", "per day", "per_day", "requestsperday",
        "tokensperday", "daily",
    )
    if any(marker in lower for marker in daily_markers):
        return True, retry_after
    return False, retry_after


def save_wav_part_atomic(part_filename, raw_audio):
    """Write an audio part via a temp file so interruption cannot corrupt it."""
    tmp_path = part_filename + ".tmp"
    try:
        if raw_audio.startswith(b"RIFF"):
            with open(tmp_path, "wb") as out:
                out.write(raw_audio)
        else:
            with wave.open(tmp_path, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(24000)
                wf.writeframes(raw_audio)
        os.replace(tmp_path, part_filename)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


def generate_part(part_filename, chunk_text, c_idx, total_chunks):
    """Generate one audio part via Gemini TTS. Returns True on success."""
    global stop_everything, current_key_index

    payload = {
        "contents": [{"parts": [{"text": chunk_text}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {
                    "prebuiltVoiceConfig": {
                        "voiceName": get_voice_name()
                    }
                }
            }
        }
    }

    empty_audio_failures = 0
    request_failures = 0
    unexpected_failures = 0
    transient_failures = 0
    transient_started = None
    transient_backoff = TRANSIENT_BACKOFF_START_SECONDS
    max_retries = 5

    def reset_transient_budget():
        nonlocal transient_failures, transient_started, transient_backoff
        transient_failures = 0
        transient_started = None
        transient_backoff = TRANSIENT_BACKOFF_START_SECONDS

    def handle_transient_failure(label):
        """Sleep with exponential backoff; return False once budget is spent."""
        nonlocal transient_failures, transient_started, transient_backoff
        transient_failures += 1
        now = time.time()
        if transient_started is None:
            transient_started = now
        elapsed = max(0.0, now - transient_started)
        if (
            transient_failures >= TRANSIENT_MAX_FAILURES
            or elapsed >= TRANSIENT_RETRY_MAX_SECONDS
        ):
            print(
                f"   Giving up on chunk {c_idx}/{total_chunks} after "
                f"{transient_failures} transient failure(s) over {elapsed:.0f}s "
                f"(last error: {label})."
            )
            return False
        remaining = max(0.0, TRANSIENT_RETRY_MAX_SECONDS - elapsed)
        wait_seconds = min(
            transient_backoff, TRANSIENT_BACKOFF_MAX_SECONDS, remaining
        )
        print(
            f"   {label}. Retrying in {wait_seconds:.0f}s "
            f"(transient attempt {transient_failures}/{TRANSIENT_MAX_FAILURES}, "
            f"elapsed {elapsed:.0f}s)..."
        )
        if wait_seconds > 0:
            time.sleep(wait_seconds)
            transient_backoff = min(
                transient_backoff * 2, TRANSIENT_BACKOFF_MAX_SECONDS
            )
        return True

    while True:
        key = API_KEYS[current_key_index]
        if not is_key_available(key):
            if not switch_api_key():
                stop_everything = True
                return False
            reset_transient_budget()
            continue

        print(f"   Converting chunk {c_idx}/{total_chunks} (key #{current_key_index + 1})...")
        enforce_key_request_interval(key, current_key_index)
        try:
            response = requests.post(get_url(), json=payload, timeout=300)
        except requests.exceptions.RequestException as e:
            if not handle_transient_failure(f"Connection error: {str(e)[:60]}"):
                return False
            continue

        if response.status_code == 429:
            is_daily, retry_after = analyze_429_response(response)
            if is_daily:
                print(f"   Key #{current_key_index + 1} daily quota exhausted (status 429).")
                mark_key_exhausted(key)
            else:
                seconds = mark_key_cooldown(key, retry_after)
                print(
                    f"   Key #{current_key_index + 1} rate-limited (status 429); "
                    f"cooling down for {seconds:.0f}s."
                )
            reset_transient_budget()
            if switch_api_key():
                continue
            stop_everything = True
            return False

        if response.status_code in (401, 403) or (
            response.status_code == 400 and "API_KEY" in response.text
        ):
            print(
                f"   Key #{current_key_index + 1} is invalid or unauthorized "
                f"(status {response.status_code}); disabling it."
            )
            mark_key_invalid(key)
            reset_transient_budget()
            if switch_api_key():
                continue
            stop_everything = True
            return False

        if response.status_code == 402:
            print(
                f"   Key #{current_key_index + 1} prepayment credits depleted "
                f"(status 402); marking it exhausted and switching key."
            )
            mark_key_exhausted(key)
            reset_transient_budget()
            if switch_api_key():
                continue
            stop_everything = True
            return False

        if response.status_code in (500, 502, 503, 504, 408, 409, 425):
            label = (
                f"Server overloaded ({response.status_code})"
                if response.status_code in (500, 502, 503, 504)
                else f"Temporary server error ({response.status_code})"
            )
            if not handle_transient_failure(label):
                return False
            continue

        if response.status_code != 200:
            request_failures += 1
            print(f"   Error ({response.status_code}): {response.text[:150]}")
            if request_failures >= max_retries:
                print(
                    f"   Giving up on chunk {c_idx}/{total_chunks} after "
                    f"{request_failures} HTTP error response(s)."
                )
                return False
            time.sleep(5)
            continue

        reset_transient_budget()
        try:
            data = response.json()
        except (ValueError, TypeError):
            unexpected_failures += 1
            print("   Unexpected response from service, retrying...")
            if unexpected_failures >= max_retries:
                print(
                    f"   Giving up on chunk {c_idx}/{total_chunks} after "
                    f"{unexpected_failures} unexpected responses."
                )
                return False
            continue

        tokens = extract_token_usage(data)
        try:
            parts = data["candidates"][0]["content"]["parts"]
        except (KeyError, IndexError, TypeError):
            record_key_success(key, tokens)
            unexpected_failures += 1
            print("   Unexpected response from service, retrying...")
            if unexpected_failures >= max_retries:
                print(
                    f"   Giving up on chunk {c_idx}/{total_chunks} after "
                    f"{unexpected_failures} unexpected responses."
                )
                return False
            continue

        saved = False
        try:
            for part in parts:
                inline = part.get("inlineData") if isinstance(part, dict) else None
                if not inline or not inline.get("data"):
                    continue
                raw_audio = base64.b64decode(inline["data"])
                save_wav_part_atomic(part_filename, raw_audio)
                saved = True
                break
        except Exception as e:
            print(f"   Failed to save audio: {str(e)[:120]}")
            saved = False

        # Any valid 200 JSON response consumed tokens, even if it had no audio.
        record_key_success(key, tokens)
        if saved:
            advance_key_if_available()
            print(f"   Saved chunk {c_idx}/{total_chunks}")
            return True

        empty_audio_failures += 1
        if empty_audio_failures >= 2:
            print(
                "   API returned no usable audio twice; giving up on this chunk "
                "to avoid wasting tokens."
            )
            return False
        print("   Response contained no audio, retrying...")


def process_txt_file(txt_file, index, total_files, package_output=True, output_dir=None):
    file_start = time.time()
    base_path = os.path.splitext(txt_file)[0]
    base_name = os.path.basename(base_path)
    temp_dir = os.path.join(os.path.dirname(txt_file), f"temp_{base_name}")
    output_base_path = (
        os.path.join(output_dir, base_name) if output_dir else base_path
    )
    progress_tag = f"[{index}/{total_files}]"

    # 1) Already completed?
    if is_file_completed(
        output_base_path, temp_dir, package_output=package_output
    ):
        if package_output:
            for mp3_path in discover_output_mp3s(base_path):
                try:
                    os.remove(mp3_path)
                except OSError:
                    pass
        print(f"Skipped {txt_file} (already completed)")
        return "completed"

    # 2) Completed legacy wav or mp3 files from an older version?
    if output_dir is None and not os.path.isdir(temp_dir):
        try:
            converted = convert_existing_wav(base_path, temp_dir)
        except Exception as e:
            print(f"   Failed to convert existing {base_path}.wav to mp3: {e}")
            return "failed"
        if converted:
            if not package_output:
                return "completed"
            mp3_files = discover_output_mp3s(base_path)
            try:
                output_zip = package_output_mp3s(base_path, mp3_files)
            except Exception as e:
                print(f"   Failed to package existing mp3 files for {txt_file}: {e}")
                return "failed"
            print(f"Completed {base_name}: {output_zip}")
            notify_standalone_completed(
                base_name, output_zip, len(mp3_files), time.time() - file_start
            )
            return "completed"
        if package_output:
            existing_mp3s = discover_output_mp3s(base_path)
            if existing_mp3s:
                try:
                    output_zip = package_output_mp3s(base_path, existing_mp3s)
                except Exception as e:
                    print(f"   Failed to package existing mp3 files for {txt_file}: {e}")
                    return "failed"
                legacy_wav = base_path + ".wav"
                if os.path.exists(legacy_wav):
                    try:
                        os.remove(legacy_wav)
                    except OSError:
                        pass
                print(f"Completed {base_name}: {output_zip}")
                notify_standalone_completed(
                    base_name, output_zip, len(existing_mp3s), time.time() - file_start
                )
                return "completed"

    # 3) Read text and split at sentence boundaries
    try:
        with open(txt_file, "r", encoding="utf-8") as f:
            full_text = f.read()
    except OSError as e:
        print(f"Error {progress_tag}: could not read {txt_file}: {e}")
        return "failed"

    if not full_text.strip():
        print(f"Warning {progress_tag}: {txt_file} is empty, skipped.")
        return "empty"

    os.makedirs(temp_dir, exist_ok=True)
    chunks = split_text_smartly(full_text, MAX_CHARS_PER_CHUNK)

    total_chunks = len(chunks)
    print(
        f"{progress_tag} Processing {txt_file} "
        f"({total_chunks} chunk(s) of up to {MAX_CHARS_PER_CHUNK} chars)..."
    )

    part_files = []
    file_completed = True
    try:
        chunk_delay = float(get_setting("delay_between_chunks_seconds", 0) or 0)
    except (TypeError, ValueError):
        chunk_delay = 0.0

    for c_idx, chunk_text in enumerate(chunks, start=1):
        part_filename = os.path.join(temp_dir, f"new_part_{c_idx:03d}.wav")
        part_files.append(part_filename)
        try:
            if os.path.exists(part_filename + ".tmp"):
                os.remove(part_filename + ".tmp")
        except OSError:
            pass

        if os.path.exists(part_filename):
            if is_valid_wav_file(part_filename):
                print(f"   Chunk {c_idx}/{total_chunks} already exists.")
                continue
            print(f"   Chunk {c_idx}/{total_chunks} has an invalid audio file; regenerating...")
            try:
                os.remove(part_filename)
            except OSError:
                pass

        part_ok = generate_part(part_filename, chunk_text, c_idx, total_chunks)
        if stop_everything:
            file_completed = False
            break
        if not part_ok:
            print(f"Failed to process chunk {c_idx} of {txt_file}.")
            file_completed = False
            break

        if c_idx < total_chunks and chunk_delay > 0:
            time.sleep(chunk_delay)

    if stop_everything:
        return "stopped"
    if not file_completed:
        return "failed"

    # 4) Group parts into audio files (max 2 hours each), convert to mp3, delete wav
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)
    groups = group_parts_by_duration(part_files)
    total_outputs = len(groups)
    output_mp3s = output_paths_for_base(output_base_path, total_outputs)
    print(
        f"Merging {len(part_files)} part(s) into {total_outputs} audio file(s) "
        f"(max 2 hours each, split at sentence boundaries)..."
    )

    mp3_bitrate = get_mp3_bitrate()
    for out_idx, (group_files, mp3_path) in enumerate(zip(groups, output_mp3s), start=1):
        group_seconds = sum(get_wav_duration(p) for p in group_files)
        print(
            f"   Output {out_idx}/{total_outputs}: merging {len(group_files)} part(s) "
            f"(~{group_seconds / 60:.1f} min) -> {mp3_path}"
        )
        try:
            stream_merge_wavs_to_mp3(group_files, mp3_path, mp3_bitrate)
        except Exception as e:
            print(f"   Failed to merge/convert output {out_idx}: {e}")
            # Keep parts; file stays incomplete so it can resume later
            return "failed"
        print(f"   Created {mp3_path} (bitrate {mp3_bitrate}) directly from parts.")

    # Remove any legacy wav left from an older version after success
    if output_dir is None:
        legacy_wav = base_path + ".wav"
        if os.path.exists(legacy_wav):
            os.remove(legacy_wav)

    if package_output:
        try:
            output_zip = package_output_mp3s(output_base_path, output_mp3s)
        except Exception as e:
            print(f"   Failed to package output zip for {txt_file}: {e}")
            return "failed"
        shutil.rmtree(temp_dir)
        print(f"Completed {base_name}: {output_zip}")
        notify_standalone_completed(
            base_name, output_zip, len(output_mp3s), time.time() - file_start
        )
        return "completed"

    shutil.rmtree(temp_dir)
    print(f"Completed {base_name}: {', '.join(output_mp3s)}")
    return "completed"


# ---------------------------------------------------------------------------
# ZIP input support: extract txt files, process recursively, package outputs.
# ---------------------------------------------------------------------------
def decode_zip_member_name(info):
    """Recover UTF-8 / Arabic (cp1256) names from zips that lack the UTF-8 flag."""
    name = info.filename
    if info.flag_bits & 0x800:
        return name
    try:
        raw = name.encode("cp437")
    except UnicodeEncodeError:
        return name
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        decoded = raw.decode("cp1256")
        if any("\u0600" <= ch <= "\u06ff" for ch in decoded):
            return decoded
    except UnicodeDecodeError:
        pass
    return name


def normalize_zip_member_path(name):
    """Return a safe relative path (POSIX separators), or None if unsafe."""
    name = name.replace("\\", "/")
    if name.startswith("/"):
        return None
    if len(name) >= 2 and name[1] == ":" and name[0].isalpha():
        return None
    parts = []
    for part in name.split("/"):
        if part in ("", "."):
            continue
        if part == ".." or "\x00" in part:
            return None
        parts.append(part)
    if not parts:
        return None
    return "/".join(parts)


def is_ignored_zip_member(rel_path):
    parts = rel_path.split("/")
    if parts[0] == "__MACOSX":
        return True
    return any(part.startswith("._") for part in parts)


def extract_txts_from_zip(zip_path, work_dir):
    """Extract only .txt files from a zip into work_dir, safely preserving folders."""
    extracted = []
    seen = set()
    root = os.path.abspath(work_dir)
    os.makedirs(root, exist_ok=True)

    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            decoded = decode_zip_member_name(info)
            if decoded.endswith("/"):
                continue
            rel_path = normalize_zip_member_path(decoded)
            if rel_path is None:
                print(f"Skipping unsafe zip path: {decoded!r}")
                continue
            if is_ignored_zip_member(rel_path):
                continue
            if not rel_path.lower().endswith(".txt"):
                continue
            if rel_path in seen:
                print(f"Skipping duplicate zip path: {rel_path}")
                continue

            target = os.path.abspath(os.path.join(root, *rel_path.split("/")))
            try:
                if os.path.commonpath([root, target]) != root:
                    print(f"Skipping unsafe zip path: {rel_path}")
                    continue
            except ValueError:
                print(f"Skipping unsafe zip path: {rel_path}")
                continue

            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
            seen.add(rel_path)
            extracted.append(rel_path)

    return sorted(extracted)


def discover_output_mp3s(base_path):
    single = base_path + ".mp3"
    if os.path.isfile(single):
        return [single]
    return sorted(p for p in glob.glob(base_path + "_part*.mp3") if os.path.isfile(p))


def summarize_job_files(files):
    completed = 0
    skipped = 0
    failed = 0
    for entry in files.values():
        status = entry.get("status")
        if status == "completed":
            completed += 1
        elif status == "empty":
            skipped += 1
        elif status == "failed":
            failed += 1
    return completed, skipped, failed


def cleanup_work_dir(work_dir):
    if os.path.isdir(work_dir):
        shutil.rmtree(work_dir)
    parent = os.path.dirname(work_dir)
    try:
        if parent and os.path.isdir(parent) and not os.listdir(parent):
            os.rmdir(parent)
    except OSError:
        pass


def _book_folder_for_txt(rel_txt):
    rel = rel_txt.replace("\\", "/").lstrip("/")
    return os.path.splitext(rel)[0].rstrip("/")


def ensure_book_outputs(work_dir, rel_txt, entry, base_path):
    """Validate completed book mp3 outputs; migrate legacy zip/plain outputs."""
    folder = _book_folder_for_txt(rel_txt)
    base_dir = os.path.dirname(base_path)
    outputs = [str(o).replace("\\", "/") for o in (entry.get("outputs") or [])]
    legacy_zip = book_zip_name_for_txt(rel_txt)

    # Old in-progress jobs staged a per-book zip; extract its mp3s in place.
    if outputs == [legacy_zip] or (
        len(outputs) == 1 and outputs[0].lower().endswith(".zip")
        and os.path.isfile(book_zip_staging_path(work_dir, rel_txt))
    ):
        stage_path = book_zip_staging_path(work_dir, rel_txt)
        if os.path.isfile(stage_path):
            try:
                with zipfile.ZipFile(stage_path, "r") as zf:
                    members = [
                        n for n in zf.namelist()
                        if not n.endswith("/") and n.lower().endswith(".mp3")
                    ]
                    if not members:
                        return False
                    new_outputs = []
                    for member in members:
                        clean = os.path.basename(member.replace("\\", "/"))
                        if not clean:
                            continue
                        dest = os.path.join(base_dir, clean)
                        with open(dest, "wb") as out:
                            out.write(zf.read(member))
                        new_outputs.append(folder + "/" + clean)
                    if new_outputs:
                        entry["outputs"] = new_outputs
                        entry["audio_count"] = len(new_outputs)
                        return True
            except (OSError, zipfile.BadZipFile):
                pass
            return False

    checked = []
    for rel_out in outputs:
        if not rel_out.lower().endswith(".mp3"):
            continue
        clean_rel = rel_out.lstrip("/")
        parts = clean_rel.split("/")
        if any(part in ("", ".", "..") for part in parts):
            continue
        # New scheme outputs live under the book folder and the source mp3 is
        # next to the txt file. Legacy outputs are relative to work_dir.
        source_name = os.path.basename(clean_rel)
        source_path = os.path.join(base_dir, source_name)
        if not os.path.isfile(source_path):
            legacy_source = os.path.join(work_dir, *parts)
            if os.path.isfile(legacy_source):
                source_path = legacy_source
            else:
                continue
        arc = clean_rel if clean_rel.startswith(folder + "/") else folder + "/" + source_name
        checked.append(arc)
    if checked:
        entry["outputs"] = checked
        entry["audio_count"] = len(checked)
        return True

    # Last resort: discover existing mp3s next to the txt (normal or translated).
    candidates = []
    for candidate_base in (base_path, translated_txt_path(base_path)):
        candidates.extend(discover_output_mp3s(candidate_base))
    if not candidates:
        return False
    entry["outputs"] = [folder + "/" + os.path.basename(p) for p in candidates]
    entry["audio_count"] = len(candidates)
    return True


def write_output_zip(work_dir, output_zip, files):
    """Package book mp3s directly into per-book folders inside the master zip."""
    output_items = []
    used_names = set()
    book_folders = set()
    for rel_txt in sorted(files):
        entry = files[rel_txt]
        if entry.get("status") != "completed":
            continue
        clean_rel_txt = rel_txt.replace("\\", "/").lstrip("/")
        txt_parts = clean_rel_txt.split("/")
        if any(part in ("", ".", "..") for part in txt_parts):
            raise RuntimeError(f"Unsafe txt path: {rel_txt}")
        folder = _book_folder_for_txt(rel_txt)
        txt_dir = os.path.dirname(os.path.join(work_dir, *txt_parts))
        outputs = entry.get("outputs", []) or []
        if not outputs:
            raise RuntimeError(f"Missing outputs for {rel_txt}")
        for rel_out in outputs:
            rel_out = str(rel_out).replace("\\", "/").lstrip("/")
            parts = rel_out.split("/")
            if any(part in ("", ".", "..") for part in parts):
                raise RuntimeError(f"Unsafe output path: {rel_out}")
            if not rel_out.lower().endswith(".mp3"):
                raise RuntimeError(f"Unexpected output for {rel_txt}: {rel_out}")
            source_path = os.path.join(txt_dir, os.path.basename(rel_out))
            if not os.path.isfile(source_path):
                raise RuntimeError(f"Missing output file: {rel_out}")
            if rel_out in used_names:
                raise RuntimeError(f"Duplicate output path: {rel_out}")
            used_names.add(rel_out)
            output_items.append((source_path, rel_out))
            book_folders.add(folder)

    if not output_items:
        raise RuntimeError("No book audio to package")

    os.makedirs(os.path.dirname(output_zip), exist_ok=True)
    tmp_zip = output_zip + ".tmp"
    if os.path.exists(tmp_zip):
        os.remove(tmp_zip)
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_STORED) as zf:
            for abs_out, rel_out in output_items:
                zf.write(abs_out, arcname=rel_out)
        with zipfile.ZipFile(tmp_zip, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                raise RuntimeError(f"Corrupted zip entry: {bad}")
            if len(zf.namelist()) != len(output_items):
                raise RuntimeError("Zip entry count mismatch")
        os.replace(tmp_zip, output_zip)
    except Exception:
        if os.path.exists(tmp_zip):
            try:
                os.remove(tmp_zip)
            except OSError:
                pass
        raise
    return len(book_folders)


def process_zip_file(zip_path, index, total_inputs, translate=False):
    """Run one zip job: extract txts, convert all, zip mp3s, delete working files."""
    global JOBS
    job_start = time.time()
    progress_tag = f"[{index}/{total_inputs}]"
    translate = bool(translate)
    if not JOBS or "jobs" not in JOBS:
        JOBS = load_jobs()

    abs_zip = os.path.abspath(zip_path)
    try:
        stat = os.stat(abs_zip)
    except OSError as e:
        print(f"Error {progress_tag}: could not read {zip_path}: {e}")
        return "failed"
    size = stat.st_size
    mtime = int(stat.st_mtime)
    stem = os.path.splitext(os.path.basename(abs_zip))[0]

    completed_job = None
    resume_job = None
    for key in sorted(
        JOBS["jobs"],
        key=lambda k: int(k) if str(k).isdigit() else 0,
        reverse=True,
    ):
        job = JOBS["jobs"][key]
        if not isinstance(job, dict) or job.get("type") != "zip":
            continue
        if os.path.abspath(job.get("input_zip", "")) != abs_zip:
            continue
        if job.get("input_size") != size or job.get("input_mtime") != mtime:
            continue
        if bool(job.get("translate")) != translate:
            continue
        if job.get("status") == "completed":
            out_zip = job.get("output_zip") or ""
            if completed_job is None and out_zip and os.path.isfile(out_zip):
                completed_job = job
        elif resume_job is None:
            work_dir = job.get("work_dir") or ""
            if work_dir and os.path.isdir(work_dir):
                resume_job = job

    if completed_job is not None:
        print(
            f"{progress_tag} Skipped {zip_path} (already completed in job "
            f"#{completed_job.get('id')}: {completed_job.get('output_zip')})"
        )
        return "completed"

    jobs_data = JOBS
    if resume_job is not None:
        job = resume_job
        job_id = int(job.get("id"))
        work_dir = job["work_dir"]
        job["translate"] = translate
        print(f"{progress_tag} Resuming job #{job_id} for {zip_path}")
    else:
        job_id = int(jobs_data.get("next_id", 1))
        jobs_data["next_id"] = job_id + 1
        work_dir = os.path.join(os.getcwd(), WORK_ROOT_NAME, f"job_{job_id}")
        output_zip = os.path.join(
            os.getcwd(), OUTPUT_ROOT_NAME,
            f"{stem}-ar.zip" if translate else f"{stem}.zip",
        )
        job = {
            "id": job_id,
            "type": "zip",
            "translate": translate,
            "status": "created",
            "input_zip": abs_zip,
            "input_size": size,
            "input_mtime": mtime,
            "work_dir": work_dir,
            "output_zip": output_zip,
            "extracted": False,
            "txt_files": [],
            "txt_total": 0,
            "txt_completed": 0,
            "txt_skipped": 0,
            "txt_failed": 0,
            "files": {},
            "error": "",
            "created_at": now_str(),
            "updated_at": now_str(),
            "finished_at": "",
        }
        jobs_data["jobs"][str(job_id)] = job
        save_jobs()
        print(f"{progress_tag} Created job #{job_id} for {zip_path}")

    files = job.get("files") if isinstance(job.get("files"), dict) else {}
    txt_files = job.get("txt_files") if isinstance(job.get("txt_files"), list) else []
    need_extract = (
        not job.get("extracted")
        or not os.path.isdir(work_dir)
        or not txt_files
    )

    if need_extract:
        try:
            if os.path.isdir(work_dir):
                shutil.rmtree(work_dir)
            os.makedirs(os.path.dirname(work_dir), exist_ok=True)
            update_job(job, status="extracting", error="")
            txt_files = extract_txts_from_zip(abs_zip, work_dir)
            files = {rel: {"status": "pending", "outputs": []} for rel in txt_files}
            output_zip = job.get("output_zip") or os.path.join(
                os.getcwd(), OUTPUT_ROOT_NAME,
                f"{stem}-ar.zip" if translate else f"{stem}.zip",
            )
            job["files"] = files
            job["txt_files"] = txt_files
            job["output_zip"] = output_zip
            update_job(
                job,
                status="extracting",
                extracted=True,
                error="",
                txt_total=len(txt_files),
                txt_completed=0,
                txt_skipped=0,
                txt_failed=0,
            )
            print(f"Job #{job_id}: extracted {len(txt_files)} txt file(s) from zip.")
        except (zipfile.BadZipFile, OSError, RuntimeError, ValueError) as e:
            if os.path.isdir(work_dir):
                shutil.rmtree(work_dir, ignore_errors=True)
            update_job(
                job,
                status="failed",
                error=f"Extraction failed: {e}",
                finished_at=now_str(),
            )
            print(f"Error job #{job_id}: could not extract {zip_path}: {e}")
            return "failed"

        if not txt_files:
            if os.path.isdir(work_dir):
                shutil.rmtree(work_dir, ignore_errors=True)
            msg = "No .txt files found in archive."
            update_job(
                job,
                status="failed",
                error=msg,
                finished_at=now_str(),
            )
            print(f"Warning job #{job_id}: {msg}")
            return "failed"
    else:
        print(f"Job #{job_id}: resuming with {len(txt_files)} txt file(s).")

    for rel in txt_files:
        if rel not in files:
            files[rel] = {"status": "pending", "outputs": [], "audio_count": 0}

    update_job(
        job,
        status="processing",
        files=files,
        error="",
        extracted=True,
        txt_files=txt_files,
        txt_total=len(txt_files),
    )

    for f_idx, rel in enumerate(txt_files, start=1):
        entry = files[rel]
        abs_txt = os.path.join(work_dir, *rel.split("/"))
        base_path = os.path.splitext(abs_txt)[0]
        if entry.get("status") == "completed":
            try:
                ready = ensure_book_outputs(work_dir, rel, entry, base_path)
            except Exception as e:
                print(f"Warning job #{job_id}: could not prepare book outputs for {rel}: {e}")
                ready = False
            if ready:
                print(f"Job #{job_id}: already completed {rel}")
                update_job(job, files=files)
                continue
            entry["status"] = "pending"
            entry["outputs"] = []
            entry["audio_count"] = 0
        elif entry.get("status") == "empty":
            print(f"Job #{job_id}: already skipped empty {rel}")
            continue

        print(f"Job #{job_id}: file {f_idx}/{len(txt_files)} -> {rel}")
        file_start = time.time()
        work_txt = abs_txt
        if translate:
            work_txt = translate_txt_for_tts(
                abs_txt, cache_dir=os.path.join(work_dir, "_translate_cache")
            )
        if not work_txt:
            result = "failed"
        else:
            result = process_txt_file(work_txt, f_idx, len(txt_files), package_output=False)
        file_elapsed = time.time() - file_start

        if result == "completed":
            work_base = os.path.splitext(work_txt)[0]
            mp3_paths = discover_output_mp3s(work_base)
            folder = _book_folder_for_txt(rel)
            outputs = [folder + "/" + os.path.basename(p) for p in mp3_paths]
            if not outputs:
                print(f"Error job #{job_id}: no audio outputs for {rel}")
                entry["status"] = "failed"
                entry["outputs"] = []
                entry["audio_count"] = 0
            else:
                entry["status"] = "completed"
                entry["outputs"] = outputs
                entry["audio_count"] = len(mp3_paths)
                notify_zip_file_completed(
                    job_id, os.path.basename(abs_zip), rel, len(mp3_paths),
                    file_elapsed, book_zip=folder + "/"
                )
        elif result == "empty":
            entry["status"] = "empty"
            entry["outputs"] = []
            entry["audio_count"] = 0
        elif result == "stopped" or stop_everything:
            update_job(
                job,
                status="incomplete",
                files=files,
                error="Stopped while processing.",
                finished_at="",
            )
            print(f"Job #{job_id} paused; working files kept for resume.")
            return "stopped"
        else:
            entry["status"] = "failed"
            entry["outputs"] = []
            entry["audio_count"] = 0

        completed_count, skipped_count, failed_count = summarize_job_files(files)
        update_job(
            job,
            status="processing",
            files=files,
            txt_total=len(txt_files),
            txt_completed=completed_count,
            txt_skipped=skipped_count,
            txt_failed=failed_count,
        )

    completed_count, skipped_count, failed_count = summarize_job_files(files)
    if failed_count:
        msg = f"{failed_count} txt file(s) failed. Working files kept for resume."
        update_job(
            job,
            status="incomplete",
            files=files,
            txt_total=len(txt_files),
            txt_completed=completed_count,
            txt_skipped=skipped_count,
            txt_failed=failed_count,
            error=msg,
            finished_at="",
        )
        print(f"Job #{job_id}: {msg}")
        return "incomplete"

    if completed_count == 0:
        cleanup_work_dir(work_dir)
        msg = "No audio outputs were created (all txt files are empty)."
        update_job(
            job,
            status="failed",
            files=files,
            txt_total=len(txt_files),
            txt_completed=0,
            txt_skipped=skipped_count,
            txt_failed=0,
            error=msg,
            finished_at=now_str(),
        )
        print(f"Job #{job_id}: {msg}")
        return "failed"

    output_zip = job.get("output_zip") or os.path.join(
        os.getcwd(), OUTPUT_ROOT_NAME,
        f"{stem}-ar.zip" if translate else f"{stem}.zip",
    )
    total_audio = sum(
        int(entry.get("audio_count", 0) or 0)
        for entry in files.values()
        if isinstance(entry, dict) and entry.get("status") == "completed"
    )
    update_job(job, status="packaging", files=files, error="")
    print(f"Job #{job_id}: creating master zip {output_zip} ...")
    try:
        packed = write_output_zip(work_dir, output_zip, files)
    except Exception as e:
        update_job(
            job,
            status="incomplete",
            files=files,
            error=f"Packaging failed: {e}",
            finished_at="",
        )
        print(f"Error job #{job_id}: packaging failed: {e}")
        return "failed"

    try:
        cleanup_work_dir(work_dir)
    except OSError as e:
        print(f"Warning job #{job_id}: could not remove working files: {e}")

    update_job(
        job,
        status="completed",
        files=files,
        output_zip=output_zip,
        txt_total=len(txt_files),
        txt_completed=completed_count,
        txt_skipped=skipped_count,
        txt_failed=failed_count,
        error="",
        finished_at=now_str(),
    )
    print(
        f"Completed job #{job_id}: {output_zip} "
        f"({packed} book folder(s), {total_audio} mp3 file(s)); removed working files."
    )
    notify_zip_job_completed(
        job_id, os.path.basename(abs_zip), output_zip, total_audio,
        completed_count, skipped_count, failed_count, time.time() - job_start,
        book_count=packed
    )
    return "completed"


def prepare_url_inputs(request_text, base_dir=None):
    """Extract article URLs into txt files and return the prepared job info."""
    if article_extractor is None:
        print("Error: article_extractor.py is required for URL inputs.")
        return None
    base = base_dir or os.getcwd()
    try:
        result = article_extractor.prepare_articles(request_text, base)
    except Exception as e:
        print(f"Error: could not parse URL input: {e}")
        return None
    for error in result.get("errors") or []:
        print(f"Warning: could not extract article {error.get('url')}: {error.get('error')}")
    if not result.get("files"):
        print("Error: no article content could be extracted from the URL(s).")
        return None
    print(
        f"Extracted {len(result['files'])} article(s) from URL(s)"
        + (" (priority requested)." if result.get("priority") else ".")
    )
    return result


def _read_batch_manifest(manifest_path):
    base_dir = os.path.dirname(os.path.abspath(manifest_path))
    with open(manifest_path, "r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be a JSON object")
    raw_files = manifest.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        raise ValueError("manifest has no files")
    files = []
    for raw_name in raw_files:
        name = os.path.basename(str(raw_name or ""))
        if not name or not name.lower().endswith(".txt") or name != str(raw_name):
            raise ValueError(f"unsafe manifest file name: {raw_name!r}")
        files.append(name)
    output_name = os.path.basename(str(manifest.get("output_name") or "").strip())
    if not output_name:
        output_name = os.path.splitext(os.path.basename(manifest_path))[0]
    translate = bool(manifest.get("translate"))
    return base_dir, files, output_name, translate


def process_batch_manifest(manifest_path, index, total_files):
    """Convert extracted article txts and package all mp3s flat in one zip."""
    progress_tag = f"[{index}/{total_files}]"
    try:
        base_dir, files, output_name, translate = _read_batch_manifest(manifest_path)
    except Exception as e:
        print(f"Error {progress_tag}: could not read batch manifest: {e}")
        return "failed"
    print(
        f"{progress_tag} Processing article batch {output_name} "
        f"({len(files)} article(s))..."
    )
    all_mp3s = []
    failed = 0
    completed = 0
    for pos, name in enumerate(files, start=1):
        txt_path = os.path.join(base_dir, name)
        if not os.path.isfile(txt_path):
            print(f"Error {progress_tag}: article txt not found: {name}")
            failed += 1
            continue
        work_txt = txt_path
        if translate:
            work_txt = translate_txt_for_tts(
                txt_path,
                cache_dir=os.path.join(base_dir, WORK_ROOT_NAME, "_translate_cache"),
            )
            if not work_txt:
                failed += 1
                continue
        result = process_txt_file(work_txt, index, total_files, package_output=False)
        if result == "stopped":
            return "stopped"
        if result not in ("completed", "empty"):
            failed += 1
            continue
        if result == "empty":
            continue
        base_path = os.path.splitext(work_txt)[0]
        mp3s = discover_output_mp3s(base_path)
        if not mp3s:
            print(f"Error {progress_tag}: no audio outputs for {name}")
            failed += 1
            continue
        completed += 1
        all_mp3s.extend(mp3s)
    if failed:
        print(
            f"Batch {output_name}: {failed} article(s) failed; "
            "keeping extracted txts and audio parts for resume."
        )
        return "failed"
    if not all_mp3s:
        print(f"Batch {output_name}: no audio outputs were created.")
        return "failed"
    zip_stem = output_name + ("-ar" if translate else "")
    output_zip = os.path.join(base_dir, OUTPUT_ROOT_NAME, zip_stem + ".zip")
    try:
        package_mp3s_to_zip(output_zip, all_mp3s)
    except Exception as e:
        print(f"Error {progress_tag}: failed to package article batch: {e}")
        return "failed"
    try:
        os.remove(manifest_path)
    except OSError:
        pass
    print(
        f"Completed {zip_stem}: {output_zip} "
        f"({completed} article(s), {len(all_mp3s)} mp3 file(s) in one flat zip)."
    )
    return "completed"


def find_default_input_files():
    return sorted(
        f
        for f in os.listdir(".")
        if os.path.isfile(f) and f.lower().endswith((".txt", ".zip"))
    )


def select_input_files():
    """Ask for a txt/zip file or article URL(s), or return all local inputs."""
    prompt = (
        "Enter a txt or zip file name, article URL(s) separated by commas "
        "(optionally add now or 1), or press Enter for default: "
        "all txt and zip files in this folder, sorted:\n> "
    )
    try:
        user_input = input(prompt).strip().strip('"\'')
    except (EOFError, OSError, RuntimeError):
        user_input = ""
        print("\nNo input - using default: all txt and zip files in this folder, sorted.")

    if not user_input:
        return find_default_input_files()

    if article_extractor is not None and article_extractor.parse_article_request(user_input) is not None:
        result = prepare_url_inputs(user_input, os.getcwd())
        if not result or not result.get("job_file"):
            return None
        INPUT_OPTIONS[result["job_file"]] = {
            "translate": bool(result.get("translate")),
            "direct_mp3": bool(result.get("direct_mp3")),
        }
        return [result["job_file"]]

    local_input, wants_translate, wants_direct_mp3 = split_input_flags(user_input)
    if not local_input:
        return None
    found = _resolve_local_input(local_input)
    if found is None:
        return None
    INPUT_OPTIONS[found] = {
        "translate": bool(wants_translate),
        "direct_mp3": bool(wants_direct_mp3),
    }
    return [found]


def _resolve_local_input(user_input):
    """Resolve a local txt/zip/voxybatch file path or name."""
    accepted_exts = (".txt", ".zip", ".voxybatch")
    if os.path.isfile(user_input):
        return user_input if user_input.lower().endswith(accepted_exts) else None

    # Accept name without extension (.txt/.zip/.voxybatch), or a path.
    if not user_input.lower().endswith(accepted_exts):
        for ext in accepted_exts:
            candidate = user_input + ext
            if os.path.isfile(candidate):
                return candidate

    # Try matching a file name in the current folder (with or without extension).
    base = os.path.basename(user_input)
    for filename in find_default_input_files():
        if filename == base or os.path.splitext(filename)[0] == base:
            return filename
    return None


def find_resumable_jobs():
    """Incomplete zip jobs whose input archive and working directory still exist."""
    resumable = []
    if not isinstance(JOBS, dict):
        return resumable
    for job_key, job in (JOBS.get("jobs") or {}).items():
        if not isinstance(job, dict) or job.get("type") != "zip":
            continue
        if job.get("status") == "completed":
            continue
        work_dir = job.get("work_dir") or ""
        input_zip = job.get("input_zip") or ""
        if not work_dir or not os.path.isdir(work_dir):
            continue
        if not input_zip or not os.path.isfile(input_zip):
            continue
        try:
            job_id = int(job.get("id", job_key))
        except (TypeError, ValueError):
            job_id = 0
        resumable.append((job_id, job))
    resumable.sort(key=lambda item: item[0])
    return [job for _, job in resumable]


def summarize_jobs_status():
    completed = 0
    total = 0
    for job in (JOBS.get("jobs") or {}).values():
        if not isinstance(job, dict):
            continue
        total += 1
        if job.get("status") == "completed":
            completed += 1
    return completed, total - completed, total


def summarize_key_status():
    available = 0
    exhausted = 0
    invalid = 0
    other = 0
    for key in API_KEYS:
        rec = get_key_record(DB, key)
        if rec.get("invalid"):
            invalid += 1
        elif is_key_available(key):
            available += 1
        elif rec.get("exhausted"):
            exhausted += 1
        else:
            # Cooling down, token-limit reached, or otherwise temporarily unavailable.
            other += 1
    return {
        "available": available,
        "exhausted": exhausted,
        "invalid": invalid,
        "other": other,
    }


def print_final_summary(txt_completed=0, txt_skipped=0, txt_incomplete=0, elapsed_seconds=0.0):
    jobs_completed, jobs_incomplete, jobs_total = summarize_jobs_status()
    keys = summarize_key_status()
    print("\nSummary:")
    print(f"  Elapsed time: {format_elapsed_time(elapsed_seconds)}")
    print(
        f"  Zip jobs: {jobs_completed} completed, {jobs_incomplete} remaining/incomplete "
        f"(total {jobs_total})"
    )
    print(
        f"  Txt files: {txt_completed} completed, {txt_incomplete} remaining/incomplete, "
        f"{txt_skipped} skipped/empty"
    )
    print(
        f"  API keys: {keys['available']} active/available, {keys['exhausted']} exhausted today, "
        f"{keys['invalid']} invalid/disabled, {keys['other']} cooling down/other "
        f"(total {len(API_KEYS)})"
    )


def main():
    global current_key_index, stop_everything, API_KEYS, DB, JOBS
    run_start = time.time()
    current_key_index = 0
    stop_everything = False

    if not ffmpeg_available():
        print("Error: ffmpeg is not installed. It is required to convert wav to mp3.")
        return

    try:
        API_KEYS = load_api_keys()
    except Exception as e:
        print(f"Error: could not load API keys: {e}")
        return

    DB = load_db()
    for key in API_KEYS:
        get_key_record(DB, key)
    save_db()
    JOBS = load_jobs()
    prepare_telegram_config()

    # Do not wait at startup: there may be no pending work, and completed tasks
    # must let the script exit immediately. Waiting happens only if a chunk needs a key.
    start_index = find_starting_key_index()
    if start_index is not None:
        current_key_index = start_index
        state = DB.setdefault("state", {})
        state["last_key_fingerprint"] = key_fingerprint(API_KEYS[current_key_index])
        state["wait_started_epoch"] = 0
        state["next_key_reset_at"] = 0
        save_db()
    else:
        current_key_index = len(API_KEYS) - 1
        print("All API keys are currently unavailable; will wait only if there is work to do.")

    INPUT_OPTIONS.clear()
    cli_input = " ".join(sys.argv[1:]).strip() if len(sys.argv) > 1 else ""
    if (
        cli_input
        and article_extractor is not None
        and article_extractor.parse_article_request(cli_input) is not None
    ):
        url_result = prepare_url_inputs(cli_input, os.getcwd())
        input_files = [url_result["job_file"]] if url_result and url_result.get("job_file") else None
        if url_result and url_result.get("job_file"):
            INPUT_OPTIONS[url_result["job_file"]] = {
                "translate": bool(url_result.get("translate")),
                "direct_mp3": bool(url_result.get("direct_mp3")),
            }
    elif cli_input:
        local_input, wants_translate, wants_direct_mp3 = split_input_flags(cli_input)
        resolved = _resolve_local_input(local_input) if local_input else None
        if resolved is None:
            print("Error: file not found or unsupported type (use .txt, .zip, or an http(s) URL).")
            print_final_summary(elapsed_seconds=time.time() - run_start)
            return
        INPUT_OPTIONS[resolved] = {
            "translate": bool(wants_translate),
            "direct_mp3": bool(wants_direct_mp3),
        }
        input_files = [resolved]
    else:
        input_files = select_input_files()
    if input_files is None:
        print("Error: file not found or unsupported type (use .txt, .zip, or an http(s) URL).")
        print_final_summary(elapsed_seconds=time.time() - run_start)
        return

    pending_jobs = find_resumable_jobs()
    if not input_files and not pending_jobs:
        print("Error: no txt or zip files found in this folder and no pending jobs to resume.")
        print_final_summary(elapsed_seconds=time.time() - run_start)
        return

    total_files = len(pending_jobs) + len(input_files)
    print(
        f"Total inputs: {len(input_files)} | Pending jobs to resume: {len(pending_jobs)} | "
        f"API keys: {len(API_KEYS)} | Starting key: #{current_key_index + 1}"
    )
    print("=" * 50)

    selected_txt_total = sum(
        1 for f in input_files if not f.lower().endswith((".zip", ".voxybatch"))
    )
    txt_completed = 0
    txt_skipped = 0
    txt_incomplete = 0
    txt_processed = 0

    progress_index = 0
    for job in pending_jobs:
        if stop_everything:
            break
        progress_index += 1
        process_zip_file(
            job.get("input_zip"), progress_index, total_files,
            translate=bool(job.get("translate")),
        )

    for input_file in input_files:
        if stop_everything:
            break
        progress_index += 1
        options = INPUT_OPTIONS.get(input_file)
        if not isinstance(options, dict):
            options = {"translate": bool(options), "direct_mp3": False}
        translate = bool(options.get("translate"))
        direct_mp3 = bool(options.get("direct_mp3"))
        if input_file.lower().endswith(".zip"):
            process_zip_file(input_file, progress_index, total_files, translate=translate)
        elif input_file.lower().endswith(".voxybatch"):
            process_batch_manifest(input_file, progress_index, total_files)
        else:
            result = process_txt_input(
                input_file, progress_index, total_files, translate=translate,
                direct_mp3=direct_mp3,
            )
            txt_processed += 1
            if result == "completed":
                txt_completed += 1
            elif result == "empty":
                txt_skipped += 1
            else:
                txt_incomplete += 1

    txt_incomplete += max(0, selected_txt_total - txt_processed)
    print_final_summary(
        txt_completed, txt_skipped, txt_incomplete, elapsed_seconds=time.time() - run_start
    )
    print("\nDone.")


if __name__ == "__main__":
    main()
