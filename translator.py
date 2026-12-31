#!/usr/bin/env python3
"""Translate text to Arabic using Google's free web translation endpoint.

No API key is required. Segments are cached atomically so a large text or a
preempted process can resume without retranslating completed parts.
"""

import hashlib
import json
import os
import re
import time

import requests

ENDPOINT = "https://translate.googleapis.com/translate_a/single"
TRANSLATE_FLAG_RE = re.compile(r"(?<![\w.])(?:ترجم|tr|t)(?![\w.])", re.IGNORECASE)
ARABIC_LETTER_RE = re.compile(r"[\u0621-\u064A\u0660-\u0669\u0750-\u077F\u08A0-\u08FF]")
LETTER_RE = re.compile(r"[A-Za-z\u0621-\u064A\u0660-\u0669\u0750-\u077F\u08A0-\u08FF]")
MAX_SEGMENT_CHARS = 4000
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
}


class TranslatorError(Exception):
    """Raised when translation fails after retries."""


def is_translate_flag(token):
    return bool(TRANSLATE_FLAG_RE.fullmatch(str(token or "").strip()))


def parse_translate_flag(text):
    """Return (text_without_flag, flag_found) for a local file input/caption."""
    if not isinstance(text, str):
        return "", False
    match = TRANSLATE_FLAG_RE.search(text)
    if not match:
        return text.strip(), False
    cleaned = (text[: match.start()] + " " + text[match.end() :]).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned, True


def is_mostly_arabic(text):
    letters = len(LETTER_RE.findall(text or ""))
    if letters == 0:
        return False
    arabic = len(ARABIC_LETTER_RE.findall(text or ""))
    return (arabic / letters) >= 0.5


def _segment_key(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def _load_cache(cache_path):
    if not cache_path or not os.path.isfile(cache_path):
        return {}
    try:
        with open(cache_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _save_cache(cache_path, cache):
    if not cache_path:
        return
    try:
        directory = os.path.dirname(os.path.abspath(cache_path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        tmp_path = cache_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(cache, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp_path, cache_path)
    except OSError:
        pass


def _parse_translation_response(data):
    if not isinstance(data, list) or not data:
        raise TranslatorError("unexpected translation response")
    chunks = data[0]
    if not isinstance(chunks, list):
        raise TranslatorError("unexpected translation segments")
    parts = []
    for item in chunks:
        if isinstance(item, list) and item and isinstance(item[0], str):
            parts.append(item[0])
    result = "".join(parts)
    if not result.strip():
        raise TranslatorError("empty translation response")
    return result


def translate_segment(text, timeout=20, retries=3):
    """Translate one segment to Arabic, skipping text that is already Arabic."""
    if not text or not text.strip() or is_mostly_arabic(text):
        return text
    last_error = None
    attempts = max(1, int(retries))
    for attempt in range(attempts):
        try:
            response = requests.post(
                ENDPOINT,
                params={"client": "gtx", "sl": "auto", "tl": "ar", "dt": "t"},
                data={"q": text},
                timeout=timeout,
                headers=DEFAULT_HEADERS,
            )
            status = int(getattr(response, "status_code", 0) or 0)
            if status != 200:
                raise TranslatorError(f"translation service returned HTTP {status}")
            return _parse_translation_response(response.json())
        except Exception as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(min(2 ** (attempt + 1), 10))
    if isinstance(last_error, TranslatorError):
        raise last_error
    raise TranslatorError(
        f"translation request failed: {type(last_error).__name__ if last_error else 'unknown'}"
    )


def _split_long_line(line, max_chars=MAX_SEGMENT_CHARS):
    if len(line) <= max_chars:
        return [line]
    sentences = re.split(r"(?<=[.!?؟…])\s+", line)
    chunks = []
    current = ""
    for sentence in sentences:
        if not sentence:
            continue
        if len(sentence) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            for start in range(0, len(sentence), max_chars):
                chunks.append(sentence[start : start + max_chars])
            continue
        candidate = (current + " " + sentence).strip() if current else sentence
        if len(candidate) <= max_chars:
            current = candidate
        else:
            chunks.append(current)
            current = sentence
    if current:
        chunks.append(current)
    return chunks or [line]


def translate_text(text, cache_path=None, translate_fn=None):
    """Translate text line by line, preserving paragraph/line breaks."""
    if not isinstance(text, str) or not text.strip():
        return text or ""
    translate_fn = translate_fn or translate_segment
    cache = _load_cache(cache_path)
    cache_dirty = False
    output_lines = []
    for raw_line in text.splitlines(keepends=True):
        if raw_line.endswith("\r\n"):
            content, ending = raw_line[:-2], "\r\n"
        elif raw_line.endswith("\n"):
            content, ending = raw_line[:-1], "\n"
        elif raw_line.endswith("\r"):
            content, ending = raw_line[:-1], "\r"
        else:
            content, ending = raw_line, ""
        if not content.strip() or is_mostly_arabic(content):
            output_lines.append(raw_line)
            continue
        translated_parts = []
        for segment in _split_long_line(content):
            key = _segment_key(segment)
            if key in cache:
                translated = cache[key]
            else:
                translated = translate_fn(segment)
                cache[key] = translated
                cache_dirty = True
                _save_cache(cache_path, cache)
            translated_parts.append(translated)
        output_lines.append(" ".join(part.strip() for part in translated_parts if part) + ending)
    if cache_dirty:
        _save_cache(cache_path, cache)
    return "".join(output_lines)


def translate_file(src_path, dest_path, cache_path=None):
    """Translate src_path into dest_path atomically; remove cache on success."""
    with open(src_path, "r", encoding="utf-8") as handle:
        source = handle.read()
    translated = translate_text(source, cache_path=cache_path)
    directory = os.path.dirname(os.path.abspath(dest_path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp_path = dest_path + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            handle.write(translated)
        os.replace(tmp_path, dest_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise
    if cache_path:
        try:
            if os.path.exists(cache_path):
                os.remove(cache_path)
        except OSError:
            pass
    return dest_path
