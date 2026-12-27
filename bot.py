#!/usr/bin/env python3
"""Telegram bot front-end for script.py (only the configured chat is accepted)."""

import asyncio
import json
import os
import sys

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

BOT_TOKEN = ""
ALLOWED_CHAT_ID = ""

WELCOME_TEXT = "👋 أرسل ملف .txt أو .zip وسأحوّله إلى صوت وأرجعه لك."
UNSUPPORTED_TEXT = "⚠️ أرسل ملف .txt أو .zip فقط."

_processing_lock = None
_running_tasks = set()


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


def get_processing_lock():
    global _processing_lock
    if _processing_lock is None:
        _processing_lock = asyncio.Lock()
    return _processing_lock


async def run_script_for_file(file_name):
    """Run script.py asynchronously, passing the filename to its input() prompt."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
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


def format_error_message(file_name, returncode, log):
    tail = (log or "").strip() or "(no output)"
    max_log = 3300
    if len(tail) > max_log:
        tail = "...\n" + tail[-max_log:]
    code = "unknown" if returncode is None else str(returncode)
    return f"❌ فشل معالجة {file_name} (exit code {code}):\n{tail}"


async def send_error(bot, chat_id, file_name, returncode, log):
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=format_error_message(file_name, returncode, log),
        )
    except Exception as e:
        print(f"Failed to send Telegram error message: {type(e).__name__}")


async def send_result(bot, chat_id, file_name, output_zip):
    try:
        with open(output_zip, "rb") as f:
            await bot.send_document(
                chat_id=chat_id,
                document=f,
                filename=os.path.basename(output_zip),
                caption=f"✅ تم التحويل: {file_name}",
            )
    except Exception as e:
        print(f"Failed to send result document: {type(e).__name__}")
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=f"❌ تم إنشاء الناتج لكن فشل إرساله: {os.path.basename(output_zip)}",
            )
        except Exception:
            pass


async def process_upload(bot, chat_id, file_name):
    """Wait for the current job, run script.py, then send the zip or the error log."""
    async with get_processing_lock():
        output_zip = output_zip_path(file_name)
        try:
            returncode, log = await run_script_for_file(file_name)
        except Exception as e:
            returncode = None
            log = f"Could not start script.py: {type(e).__name__}: {e}"

        print(f"--- script.py finished for {file_name} (exit {returncode}) ---")
        if log.strip():
            print(log.rstrip())

        if was_successful(returncode, log, output_zip):
            await send_result(bot, chat_id, file_name, output_zip)
        else:
            await send_error(bot, chat_id, file_name, returncode, log)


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

    chat = getattr(message, "chat", None)
    chat_id = getattr(chat, "id", None)
    if chat_id is None:
        chat_id = str(ALLOWED_CHAT_ID)

    await message.reply_text(f"⏳ جاري معالجة {file_name}...")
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
    global BOT_TOKEN, ALLOWED_CHAT_ID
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

    application = Application.builder().token(BOT_TOKEN).build()
    application.add_handler(MessageHandler(filters.ALL, handle_message))
    print("voxy Telegram bot started. Waiting for .txt or .zip files...")
    application.run_polling()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
