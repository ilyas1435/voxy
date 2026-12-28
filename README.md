# voxy

Convert `.txt` books to `.mp3` audio using Gemini TTS.

## Setup

1. Install Python 3.10+, `requests`, and `ffmpeg`.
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
2. Install the Telegram library: `pip install python-telegram-bot`
3. Start the bot from the project folder:

```bash
python3 bot.py
```

Send the bot a `.txt` or `.zip` file. Files are downloaded immediately and processed one-by-one in FIFO order. Each file gets a status message that starts as `⏳ جاري معالجة: <file> (<size>)` (or `🕒 في الطابور (رقم <n>): ...` when busy) and changes to processing when its turn starts. When processing finishes, success or failure is always sent as a fresh message with output size, optional download link, elapsed time, and key counts split into active, temporarily exhausted/cooldown, and invalid/dead; it never edits the old status message, so deleting that message cannot hide the result. The generated zip stays on the server in `voxy_output/` and is not uploaded back to Telegram. While the bot runs `script.py`, the script's own Telegram integration is disabled. Use `/queue` (or `/status`) to see the running and waiting files plus live chunk progress (e.g. `📊 التقدم: 13/100 جزء (13%)`); when every key is temporarily unavailable, `/status` also shows that the job is paused, the keys' automatic renewal time (UTC), the remaining time, and that it will resume automatically. `/key` to list detailed key status (active/exhausted/cooldown/token-limit/invalid, reset countdown, usage) without revealing keys, `/files` to list completed outputs with download links, `/clear` to remove waiting files without stopping the current job, and `/clean` to delete finished input `.txt`/`.zip` files and generated zips in `voxy_output/` even while jobs are running or queued; it always keeps the current/queued inputs and their output zips and clears all other tracking. Current/queued/completed jobs, chunk progress, and download links are tracked in `bot_state.json` (written atomically next to the bot); pending jobs are restored and resumed on bot restart, and `/clean` clears finished state records (and the state file when nothing remains).
