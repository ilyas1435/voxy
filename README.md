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

Model, voice, and key settings can be changed in `db.json`.

Optional Telegram notifications: copy `telegram.example.json` to `telegram.json` and add your `bot_token` and `chat_id`. If missing, notifications are skipped silently.

## Telegram bot

1. Copy `telegram.example.json` to `telegram.json` and set `bot_token` and `chat_id`. Only that chat is accepted. Optionally set `download_base_url` (e.g. `https://example.com/downloads`) to add a download link to the final summary.
2. Install the Telegram library: `pip install python-telegram-bot`
3. Start the bot from the project folder:

```bash
python3 bot.py
```

Send the bot a `.txt` or `.zip` file. Files are downloaded immediately and processed one-by-one in FIFO order. If idle, the bot replies that processing started; if busy, it confirms the file and its queue position, then announces when that file's turn begins. When each job finishes it sends one final Arabic summary with the status, output path and size in `voxy_output/`, time taken, and active vs. exhausted API key counts. The generated zip stays on the server in `voxy_output/` and is not uploaded back to Telegram. While the bot runs `script.py`, the script's own duplicate Telegram notifications are suppressed so the bot summary is the only report. Use `/queue` (or `/status`) to see the running and waiting files, and `/clear` to remove waiting files without stopping the current job.
