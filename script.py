import os
import glob
import time
import wave
import json
import shutil
import base64
import hashlib
import subprocess
import zipfile
import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
API_KEYS_FILE = os.path.join(BASE_DIR, "api_keys.json")
DB_FILE = os.path.join(BASE_DIR, "db.json")
JOBS_FILE = os.path.join(BASE_DIR, "jobs.json")

WORK_ROOT_NAME = "voxy_work"
OUTPUT_ROOT_NAME = "voxy_output"

MODEL = "gemini-3.8-flash-tts"
MAX_CHARS_PER_CHUNK = 10000          # max characters per API request
MAX_AUDIO_SECONDS = 2 * 60 * 60     # max duration per output audio file (2 hours)
MP3_BITRATE = "32k"                 # MP3 quality
MIN_TAIL_SECONDS = 5 * 60           # merge last group with previous if shorter than this
SENTENCE_ENDINGS = ".!?؟…"

DEFAULT_SETTINGS = {
    # 0 = no token-based limit; keys are only skipped when the API rejects them
    # (e.g. 429) until the daily reset. Set a number to skip keys after that many
    # tokens have been used today.
    "token_limit_per_key": 0,
    # When every key is used up, wait and retry automatically so long server
    # runs can finish without manual intervention.
    "auto_wait_for_keys": True,
    # Minutes to sleep before retrying all keys after they are all exhausted.
    "key_reset_poll_minutes": 30,
}

current_key_index = 0
stop_everything = False
API_KEYS = []
DB = {}
JOBS = {}


def today_str():
    return time.strftime("%Y-%m-%d")


def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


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

    rec.setdefault("used_tokens_today", 0)
    rec.setdefault("total_tokens_used", 0)
    rec.setdefault("requests_today", 0)
    rec.setdefault("total_requests", 0)
    rec.setdefault("exhausted", False)
    rec.setdefault("exhausted_date", "")
    rec.setdefault("last_used", "")
    return rec


def is_key_available(key):
    rec = get_key_record(DB, key)
    if rec.get("exhausted"):
        return False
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
    rec = get_key_record(DB, key)
    rec["exhausted"] = True
    rec["exhausted_date"] = today_str()
    rec["last_used"] = now_str()
    save_db()


def record_key_success(key, tokens):
    rec = get_key_record(DB, key)
    rec["used_tokens_today"] = rec.get("used_tokens_today", 0) + tokens
    rec["total_tokens_used"] = rec.get("total_tokens_used", 0) + tokens
    rec["requests_today"] = rec.get("requests_today", 0) + 1
    rec["total_requests"] = rec.get("total_requests", 0) + 1
    rec["last_used"] = now_str()
    DB.setdefault("state", {})["last_key_fingerprint"] = key_fingerprint(key)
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


def get_url():
    key = API_KEYS[current_key_index]
    p1 = "https://"
    p2 = "generativelanguage."
    p3 = "googleapis.com"
    p4 = f"/v1beta/models/{MODEL}:generateContent?key={key}"
    return p1 + p2 + p3 + p4


def clear_exhausted_keys():
    """Allow all keys to be retried after a waiting period (daily counters stay)."""
    changed = False
    for key in API_KEYS:
        rec = get_key_record(DB, key)
        if rec.get("exhausted"):
            rec["exhausted"] = False
            rec["exhausted_date"] = ""
            changed = True
    if changed:
        save_db()


def wait_for_key_reset():
    minutes = get_setting("key_reset_poll_minutes", 30)
    try:
        minutes = max(0.1, float(minutes))
    except (TypeError, ValueError):
        minutes = 30.0
    seconds = int(minutes * 60)
    print(
        f"\nAll API keys are used up for today! Waiting {minutes:g} minute(s) "
        "before retrying..."
    )
    time.sleep(seconds)
    clear_exhausted_keys()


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
                DB.setdefault("state", {})["last_key_fingerprint"] = key_fingerprint(API_KEYS[idx])
                save_db()
                print(f"\nSwitched to API key {idx + 1}/{total}.")
                return True

        if not get_setting("auto_wait_for_keys", True):
            print("\nAll API keys are used up for today! Run again tomorrow to resume from where it stopped.")
            return False
        wait_for_key_reset()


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


def convert_wav_to_mp3(wav_path, mp3_path, bitrate=MP3_BITRATE):
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", wav_path,
        "-codec:a", "libmp3lame", "-b:a", bitrate,
        mp3_path,
    ]
    result = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True
    )
    if result.returncode != 0:
        raise RuntimeError(
            result.stderr.strip() or f"ffmpeg exited with code {result.returncode}"
        )


def is_file_completed(base_path, temp_dir):
    """Completed means no temp dir is left and final mp3 file(s) exist."""
    if os.path.isdir(temp_dir):
        return False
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
    print(f"Converting existing wav {legacy_wav} to {mp3_path} (bitrate {MP3_BITRATE})...")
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
                        "voiceName": "Charon"
                    }
                }
            }
        }
    }

    max_retries = 5
    attempt = 1

    while attempt <= max_retries:
        key = API_KEYS[current_key_index]
        if not is_key_available(key):
            if not switch_api_key():
                stop_everything = True
                return False
            continue

        print(f"   Converting chunk {c_idx}/{total_chunks} (key #{current_key_index + 1})...")
        try:
            response = requests.post(get_url(), json=payload, timeout=300)
        except requests.exceptions.RequestException as e:
            print(f"   Connection error: {str(e)[:60]}. Waiting 10 seconds...")
            time.sleep(10)
            attempt += 1
            continue

        if response.status_code in (401, 429, 403) or (response.status_code == 400 and "API_KEY" in response.text):
            print(f"   Key #{current_key_index + 1} quota exhausted or invalid (status {response.status_code}).")
            mark_key_exhausted(API_KEYS[current_key_index])
            if switch_api_key():
                continue
            stop_everything = True
            return False

        if response.status_code in (500, 502, 503, 504):
            print(f"   Server overloaded ({response.status_code}). Waiting 15 seconds...")
            time.sleep(15)
            attempt += 1
            continue

        if response.status_code != 200:
            print(f"   Error ({response.status_code}): {response.text[:150]}")
            attempt += 1
            time.sleep(5)
            continue

        try:
            data = response.json()
            parts = data["candidates"][0]["content"]["parts"]
        except (ValueError, KeyError, IndexError, TypeError):
            print("   Unexpected response from service, retrying...")
            attempt += 1
            continue

        saved = False
        for part in parts:
            inline = part.get("inlineData") if isinstance(part, dict) else None
            if not inline or not inline.get("data"):
                continue
            raw_audio = base64.b64decode(inline["data"])
            if raw_audio.startswith(b"RIFF"):
                with open(part_filename, "wb") as out:
                    out.write(raw_audio)
            else:
                with wave.open(part_filename, "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(24000)
                    wf.writeframes(raw_audio)
            saved = True
            break

        if saved:
            record_key_success(API_KEYS[current_key_index], extract_token_usage(data))
            print(f"   Saved chunk {c_idx}/{total_chunks}")
            return True

        print("   Response contained no audio, retrying...")
        attempt += 1

    return False


def process_txt_file(txt_file, index, total_files):
    base_path = os.path.splitext(txt_file)[0]
    base_name = os.path.basename(base_path)
    temp_dir = os.path.join(os.path.dirname(txt_file), f"temp_{base_name}")
    progress_tag = f"[{index}/{total_files}]"

    # 1) Already completed?
    if is_file_completed(base_path, temp_dir):
        print(f"Skipped {txt_file} (already completed)")
        return "completed"

    # 2) Completed legacy wav from an older version?
    try:
        if convert_existing_wav(base_path, temp_dir):
            return "completed"
    except Exception as e:
        print(f"   Failed to convert existing {base_path}.wav to mp3: {e}")
        return "failed"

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

    for c_idx, chunk_text in enumerate(chunks, start=1):
        part_filename = os.path.join(temp_dir, f"new_part_{c_idx:03d}.wav")
        part_files.append(part_filename)

        if os.path.exists(part_filename) and os.path.getsize(part_filename) > 100:
            print(f"   Chunk {c_idx}/{total_chunks} already exists.")
            continue

        part_ok = generate_part(part_filename, chunk_text, c_idx, total_chunks)
        if stop_everything:
            file_completed = False
            break
        if not part_ok:
            print(f"Failed to process chunk {c_idx} of {txt_file}.")
            file_completed = False
            break

        if c_idx < total_chunks:
            time.sleep(5)

    if stop_everything:
        return "stopped"
    if not file_completed:
        return "failed"

    # 4) Group parts into audio files (max 2 hours each), convert to mp3, delete wav
    groups = group_parts_by_duration(part_files)
    total_outputs = len(groups)
    output_mp3s = output_paths_for_base(base_path, total_outputs)
    print(
        f"Merging {len(part_files)} part(s) into {total_outputs} audio file(s) "
        f"(max 2 hours each, split at sentence boundaries)..."
    )

    for out_idx, (group_files, mp3_path) in enumerate(zip(groups, output_mp3s), start=1):
        wav_path = os.path.splitext(mp3_path)[0] + ".wav"
        group_seconds = sum(get_wav_duration(p) for p in group_files)
        print(
            f"   Output {out_idx}/{total_outputs}: merging {len(group_files)} part(s) "
            f"(~{group_seconds / 60:.1f} min) -> {mp3_path}"
        )
        try:
            merge_wav_files(group_files, wav_path)
            convert_wav_to_mp3(wav_path, mp3_path)
        except Exception as e:
            print(f"   Failed to merge/convert output {out_idx}: {e}")
            # Keep parts and wav; file stays incomplete so it can resume later
            return "failed"
        os.remove(wav_path)
        print(f"   Created {mp3_path} (bitrate {MP3_BITRATE}) and deleted wav.")

    # Remove any legacy wav left from an older version after success
    legacy_wav = base_path + ".wav"
    if os.path.exists(legacy_wav):
        os.remove(legacy_wav)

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


def write_output_zip(work_dir, output_zip, files):
    """Package generated mp3s preserving their relative folder structure."""
    output_items = []
    used_names = set()
    for rel_txt in sorted(files):
        entry = files[rel_txt]
        if entry.get("status") != "completed":
            continue
        for rel_out in entry.get("outputs", []):
            rel_out = rel_out.replace("\\", "/")
            abs_out = os.path.join(work_dir, *rel_out.split("/"))
            if not os.path.isfile(abs_out):
                raise RuntimeError(f"Missing output file: {rel_out}")
            if rel_out in used_names:
                raise RuntimeError(f"Duplicate output path: {rel_out}")
            used_names.add(rel_out)
            output_items.append((abs_out, rel_out))

    if not output_items:
        raise RuntimeError("No audio outputs to package")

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
    return len(output_items)


def process_zip_file(zip_path, index, total_inputs):
    """Run one zip job: extract txts, convert all, zip mp3s, delete working files."""
    global JOBS
    progress_tag = f"[{index}/{total_inputs}]"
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
        print(f"{progress_tag} Resuming job #{job_id} for {zip_path}")
    else:
        job_id = int(jobs_data.get("next_id", 1))
        jobs_data["next_id"] = job_id + 1
        work_dir = os.path.join(os.getcwd(), WORK_ROOT_NAME, f"job_{job_id}")
        output_zip = os.path.join(
            os.getcwd(), OUTPUT_ROOT_NAME, f"{stem}_mp3_{job_id}.zip"
        )
        job = {
            "id": job_id,
            "type": "zip",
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
                os.getcwd(), OUTPUT_ROOT_NAME, f"{stem}_mp3_{job_id}.zip"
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
            files[rel] = {"status": "pending", "outputs": []}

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
        if entry.get("status") == "completed":
            outs = entry.get("outputs", [])
            if outs and all(
                os.path.isfile(os.path.join(work_dir, *o.split("/"))) for o in outs
            ):
                print(f"Job #{job_id}: already completed {rel}")
                continue
            entry["status"] = "pending"
            entry["outputs"] = []
        elif entry.get("status") == "empty":
            print(f"Job #{job_id}: already skipped empty {rel}")
            continue

        abs_txt = os.path.join(work_dir, *rel.split("/"))
        print(f"Job #{job_id}: file {f_idx}/{len(txt_files)} -> {rel}")
        result = process_txt_file(abs_txt, f_idx, len(txt_files))
        base_path = os.path.splitext(abs_txt)[0]

        if result == "completed":
            outs = [
                os.path.relpath(p, work_dir).replace(os.sep, "/")
                for p in discover_output_mp3s(base_path)
            ]
            entry["status"] = "completed"
            entry["outputs"] = sorted(outs)
        elif result == "empty":
            entry["status"] = "empty"
            entry["outputs"] = []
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
        os.getcwd(), OUTPUT_ROOT_NAME, f"{stem}_mp3_{job_id}.zip"
    )
    update_job(job, status="packaging", files=files, error="")
    print(f"Job #{job_id}: creating output zip {output_zip} ...")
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
        f"({packed} mp3 file(s)); removed working files."
    )
    return "completed"


def find_default_input_files():
    return sorted(
        f
        for f in os.listdir(".")
        if os.path.isfile(f) and f.lower().endswith((".txt", ".zip"))
    )


def select_input_files():
    """Ask for a txt/zip file name, or return all txt/zip files in the folder."""
    prompt = (
        "Enter a txt or zip file name (or press Enter for default: "
        "all txt and zip files in this folder, sorted):\n> "
    )
    try:
        user_input = input(prompt).strip().strip('"\'')
    except (EOFError, OSError, RuntimeError):
        user_input = ""
        print("\nNo input - using default: all txt and zip files in this folder, sorted.")

    if not user_input:
        return find_default_input_files()

    if os.path.isfile(user_input):
        return [user_input] if user_input.lower().endswith((".txt", ".zip")) else None

    # Accept name without extension (.txt or .zip), or a path.
    if not user_input.lower().endswith((".txt", ".zip")):
        for ext in (".txt", ".zip"):
            candidate = user_input + ext
            if os.path.isfile(candidate):
                return [candidate]

    # Try matching a file name in the current folder (with or without extension).
    base = os.path.basename(user_input)
    for filename in find_default_input_files():
        if filename == base or os.path.splitext(filename)[0] == base:
            return [filename]
    return None


def main():
    global current_key_index, stop_everything, API_KEYS, DB, JOBS
    current_key_index = 0
    stop_everything = False

    if shutil.which("ffmpeg") is None:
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

    start_index = find_starting_key_index()
    if start_index is None:
        if not get_setting("auto_wait_for_keys", True):
            print("All API keys are used up for today! Run again tomorrow to resume from where it stopped.")
            return
        current_key_index = len(API_KEYS) - 1
        if not switch_api_key():
            print("All API keys are used up for today! Run again tomorrow to resume from where it stopped.")
            return
        start_index = current_key_index

    current_key_index = start_index
    DB.setdefault("state", {})["last_key_fingerprint"] = key_fingerprint(API_KEYS[current_key_index])
    save_db()

    input_files = select_input_files()
    if input_files is None:
        print("Error: file not found or unsupported type (use .txt or .zip).")
        return
    if not input_files:
        print("Error: no txt or zip files found in this folder.")
        return

    total_files = len(input_files)
    print(
        f"Total inputs: {total_files} | API keys: {len(API_KEYS)} | "
        f"Starting with key #{current_key_index + 1}"
    )
    print("=" * 50)

    for index, input_file in enumerate(input_files, start=1):
        if stop_everything:
            break
        if input_file.lower().endswith(".zip"):
            process_zip_file(input_file, index, total_files)
        else:
            process_txt_file(input_file, index, total_files)

    print("\nDone.")


if __name__ == "__main__":
    main()
