# voxy

Convert `.txt` books to `.mp3` audio using Gemini TTS.

## Setup

1. Install Python 3.10+, `requests`, `aiohttp` (for Archive.org uploads), and `ffmpeg`.
2. Copy `api_keys.example.json` to `api_keys.json` and add your API keys.
3. Run:

```bash
python3 script.py
```

Enter a `.txt` or `.zip` file name, or press Enter to process all files in the folder.

Results are saved as zip archives in `voxy_output/` and temporary mp3 files are removed. For a `.zip` input, each book gets its own `.zip` inside the final master archive, which has the same name as the input zip.

Model, voice, output MP3 bitrate (`settings.mp3_bitrate`, kbps, default `32`), and key settings can be changed in `db.json`. Merging generated WAV parts into the final MP3 streams directly into ffmpeg, so no large merged WAV is written to disk. Keys whose prepayment credits are depleted (HTTP 402) are marked temporarily exhausted and automatically rotated out until the next daily reset. Transient server/network errors (5xx/connection) are retried with exponential backoff for up to 30 minutes per chunk and do not consume key-rotation attempts; successful requests and key rotations reset that retry window.

Optional Telegram notifications: copy `telegram.example.json` to `telegram.json` and add your `bot_token` and `chat_id`. If missing, notifications are skipped silently.

## Telegram bot

1. Copy `telegram.example.json` to `telegram.json` and set `bot_token` and `chat_id`. Only that chat is accepted. Optionally set `download_base_url` (e.g. `https://example.com/downloads`) to add a download link to the final summary.
2. Install the Telegram libraries: `pip install python-telegram-bot aiohttp`
3. Start the bot from the project folder:

```bash
python3 bot.py
```

Send the bot a `.txt` or `.zip` file. Files are downloaded immediately and processed one-by-one in FIFO order. Each file gets a status message that starts as `⏳ جاري معالجة: <file> (<size>)` (or `🕒 في الطابور (رقم <n>): ...` when busy) and changes to processing when its turn starts. When processing finishes, success or failure is always sent as a fresh message with output size, optional download link, elapsed time, and key counts split into active, temporarily exhausted/cooldown, and invalid/dead; it never edits the old status message, so deleting that message cannot hide the result. The generated zip stays on the server in `voxy_output/` and is not uploaded back to Telegram. While the bot runs `script.py`, the script's own Telegram integration is disabled. Use `/queue` (or `/status`) to see the running and waiting files plus live chunk progress (e.g. `📊 التقدم: 13/100 جزء (13%)`); when every key is temporarily unavailable, `/status` also shows that the job is paused, the keys' automatic renewal time (UTC), the remaining time, and that it will resume automatically. `/key` to show a concise summary of key counts and the next temporary renewal after a number of hours without revealing keys, `/files` to list completed outputs with download links, `/clear` to remove waiting files without stopping the current job, and `/clean` to delete finished input `.txt`/`.zip` files and generated zips in `voxy_output/` even while jobs are running or queued; it always keeps the current/queued inputs and their output zips and clears all other tracking. Current/queued/completed jobs, chunk progress, and download links are tracked in `bot_state.json` (written atomically next to the bot); pending jobs are restored and resumed on bot restart, and `/clean` clears finished state records (and the state file when nothing remains).

### Archive.org uploads

The bot includes a separate `archive_uploader.py` module for uploading finished files from `voxy_output/` to Archive.org using its S3-style API. It streams files in chunks via `aiohttp` without loading them into RAM, runs up to 3 uploads concurrently per batch, and never prints or logs credentials.

1. Set your Archive.org S3 keys with `/archive_api` (the bot asks for `access_key` then `secret_key`, or use `/archive_api ACCESS_KEY SECRET_KEY`). Keys are saved in `archive_config.json` (owner-only permissions, gitignored) with these configurable defaults:

```json
{
  "access_key": "...",
  "secret_key": "...",
  "default_collection": "opensource",
  "default_creator": "",
  "default_language": "ara",
  "default_subject": "",
  "description_template": "Uploaded via Telegram Bot"
}
```

2. Use `/archive` to list the available files with sizes (same list as `/files`). Send one number or comma-separated numbers such as `1, 3` to upload them together as one Archive.org item. If keys are missing, `/archive` redirects to the key setup prompt.
3. The uploader generates a unique lower-case alphanumeric/hyphen identifier with a timestamp suffix, detects `mediatype` from the extension, uses the filename as the title, and URI-encodes non-ASCII metadata values. It sends the item URL `https://archive.org/details/<identifier>` when the batch finishes.
4. While uploads are active, `/status` keeps the audio conversion status unchanged and appends `☁️ Archive.org Uploads` with each filename, percent complete, uploaded/total size, speed, ETA, and an inline `Cancel` button that aborts active uploads cleanly.
