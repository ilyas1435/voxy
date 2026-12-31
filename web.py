#!/usr/bin/env python3
"""Always-on web UI and JSON/status API for voxy.

The web layer shares the same in-process queue, state file, script runner,
output directory, and Archive.org manager as the Telegram bot.  Future core
changes therefore reach both interfaces without duplicating feature code.
"""

import argparse
import hashlib
import html
import importlib.util
import json
import os
import re
import secrets
import sys
import time
from datetime import datetime
from urllib.parse import quote, unquote

from aiohttp import web


DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8090
AUTH_FILE_NAME = "web_auth.json"
SESSION_COOKIE = "voxy_session"
SESSION_MAX_AGE = 7 * 24 * 3600
PBKDF2_ITERATIONS = 240_000
MIN_PASSWORD_LENGTH = 8
LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SECONDS = 300
MAX_UPLOAD_BYTES = 4 * 1024 * 1024 * 1024
PREFIX_RE = re.compile(r"^/(?:[A-Za-z0-9._~-]+)(?:/[A-Za-z0-9._~-]+)*$")


def request_prefix(request):
    """Return a safe reverse-proxy path prefix such as /voxy, or empty."""
    value = str(request.headers.get("X-Forwarded-Prefix") or "").strip()
    if not value or value == "/":
        return ""
    value = value.rstrip("/")
    if not value or not PREFIX_RE.fullmatch(value):
        return ""
    return value


def public_url(request, path="/"):
    """Build an app URL that also works behind a subpath proxy prefix."""
    target = str(path or "/")
    if not target.startswith("/"):
        target = "/" + target
    return request_prefix(request) + target


class WebNotifier:
    """No-op Telegram-compatible notifier used for jobs created by the web UI."""

    async def send_message(self, *args, **kwargs):
        return None

    async def edit_message_text(self, *args, **kwargs):
        return None


# ---------------------------------------------------------------------------
# Authentication (owned by the web app, stored in mode-600 web_auth.json)
# ---------------------------------------------------------------------------


def auth_path(base_dir=None):
    return os.path.join(base_dir or os.getcwd(), AUTH_FILE_NAME)


def _hash_password(password, salt, iterations=PBKDF2_ITERATIONS):
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, int(iterations)
    ).hex()


def load_auth_config(base_dir=None):
    path = auth_path(base_dir)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    if not data.get("password_hash") or not data.get("salt"):
        return None
    return data


def save_auth_config(password, base_dir=None):
    salt = secrets.token_bytes(16)
    iterations = PBKDF2_ITERATIONS
    config = {
        "version": 1,
        "algorithm": "pbkdf2_sha256",
        "iterations": iterations,
        "salt": salt.hex(),
        "password_hash": _hash_password(password, salt, iterations),
        "created_at": int(time.time()),
    }
    path = auth_path(base_dir)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(config, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return config


def verify_password(password, config):
    if not isinstance(config, dict) or not password:
        return False
    try:
        salt = bytes.fromhex(str(config.get("salt") or ""))
        iterations = int(config.get("iterations", PBKDF2_ITERATIONS))
        expected = str(config.get("password_hash") or "")
    except (ValueError, TypeError):
        return False
    candidate = _hash_password(str(password), salt, iterations)
    return bool(expected) and secrets.compare_digest(candidate, expected)


def _new_session():
    return {
        "token": secrets.token_urlsafe(32),
        "csrf": secrets.token_urlsafe(24),
        "created_at": time.time(),
        "flash": [],
    }


def _get_sessions(app):
    return app.setdefault("voxy_sessions", {})


def _prune_sessions(app):
    now = time.time()
    sessions = _get_sessions(app)
    for token, session in list(sessions.items()):
        if now - float(session.get("created_at", 0)) > SESSION_MAX_AGE:
            sessions.pop(token, None)
    failures = app.setdefault("voxy_login_failures", {})
    for key, info in list(failures.items()):
        if now - float(info.get("started", 0)) > LOGIN_WINDOW_SECONDS:
            failures.pop(key, None)


def current_session(request):
    app = request.app
    _prune_sessions(app)
    token = request.cookies.get(SESSION_COOKIE, "")
    if not token:
        return None
    session = _get_sessions(app).get(token)
    if session is None:
        return None
    if time.time() - float(session.get("created_at", 0)) > SESSION_MAX_AGE:
        _get_sessions(app).pop(token, None)
        return None
    return session


def _cookie_path(request):
    return request_prefix(request) or "/"


def _create_session_cookie(request, response):
    session = _new_session()
    _get_sessions(request.app)[session["token"]] = session
    response.set_cookie(
        SESSION_COOKIE,
        session["token"],
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="Lax",
        path=_cookie_path(request),
    )
    return session, response


def _clear_session_cookie(request, response):
    token = request.cookies.get(SESSION_COOKIE, "")
    if token:
        _get_sessions(request.app).pop(token, None)
    response.del_cookie(SESSION_COOKIE, path=_cookie_path(request))
    return response


def _add_flash(session, message, kind="info"):
    if isinstance(session, dict):
        session.setdefault("flash", []).append({"text": str(message), "kind": kind})


def _pop_flash(session):
    if not isinstance(session, dict):
        return []
    items = session.get("flash") or []
    session["flash"] = []
    return items


def _login_limited(app, remote):
    info = app.setdefault("voxy_login_failures", {}).get(remote)
    if not isinstance(info, dict):
        return False
    if time.time() - float(info.get("started", 0)) > LOGIN_WINDOW_SECONDS:
        app["voxy_login_failures"].pop(remote, None)
        return False
    return int(info.get("count", 0)) >= LOGIN_MAX_FAILURES


def _record_login_failure(app, remote):
    failures = app.setdefault("voxy_login_failures", {})
    now = time.time()
    info = failures.get(remote)
    if not isinstance(info, dict) or now - float(info.get("started", 0)) > LOGIN_WINDOW_SECONDS:
        info = {"count": 0, "started": now}
    info["count"] = int(info.get("count", 0)) + 1
    failures[remote] = info


def _clear_login_failures(app, remote):
    app.setdefault("voxy_login_failures", {}).pop(remote, None)


@web.middleware
async def security_middleware(request, handler):
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        response = exc
    if isinstance(response, web.Response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
    return response


def require_auth(request):
    if load_auth_config(request.app["voxy_base_dir"]) is None:
        raise web.HTTPFound(public_url(request, "/setup"))
    session = current_session(request)
    if session is None:
        raise web.HTTPFound(public_url(request, "/login"))
    return session


async def require_csrf(request, session):
    data = await request.post()
    token = str(data.get("csrf") or "")
    expected = str(session.get("csrf") or "")
    if not token or not expected or not secrets.compare_digest(token, expected):
        raise web.HTTPForbidden(text="Invalid CSRF token")
    return data


# ---------------------------------------------------------------------------
# Styling and page rendering
# ---------------------------------------------------------------------------

STYLE = r"""
:root {
  color-scheme: dark;
  --bg: #0b1020;
  --bg2: #11172b;
  --card: #151c33;
  --card2: #1a2340;
  --line: #29345a;
  --text: #edf2ff;
  --muted: #99a6c7;
  --accent: #5eead4;
  --accent2: #818cf8;
  --danger: #fb7185;
  --warn: #fbbf24;
  --radius: 16px;
}
* { box-sizing: border-box; }
html, body { margin: 0; padding: 0; background: radial-gradient(circle at top left, #172554 0, var(--bg) 46%); color: var(--text); font-family: system-ui, -apple-system, "Segoe UI", Tahoma, sans-serif; }
body { min-height: 100vh; line-height: 1.6; }
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
.wrap { width: min(1120px, 100%); margin: 0 auto; padding: 18px 14px 48px; }
.topbar { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 18px; flex-wrap: wrap; }
.brand { display: flex; align-items: center; gap: 10px; font-weight: 800; letter-spacing: .3px; font-size: 1.25rem; }
.logo { width: 34px; height: 34px; border-radius: 11px; display: grid; place-items: center; background: linear-gradient(135deg, var(--accent), var(--accent2)); color: #08101f; font-weight: 900; }
.sub { color: var(--muted); font-size: .9rem; }
.grid { display: grid; grid-template-columns: repeat(12, minmax(0, 1fr)); gap: 14px; }
.card { grid-column: span 12; background: linear-gradient(180deg, rgba(26,35,64,.96), rgba(21,28,51,.96)); border: 1px solid var(--line); border-radius: var(--radius); padding: 16px; box-shadow: 0 10px 30px rgba(0,0,0,.22); }
.card h2 { margin: 0 0 12px; font-size: 1.05rem; display: flex; align-items: center; gap: 8px; }
.half { grid-column: span 6; }
.third { grid-column: span 4; }
label.field, .check { display: block; margin: 9px 0; color: var(--muted); font-size: .92rem; }
input[type=text], input[type=password], input[type=file], textarea { width: 100%; margin-top: 6px; background: #0d1428; color: var(--text); border: 1px solid var(--line); border-radius: 11px; padding: 10px 12px; font: inherit; outline: none; }
input:focus, textarea:focus { border-color: var(--accent); box-shadow: 0 0 0 3px rgba(94,234,212,.12); }
textarea { min-height: 86px; resize: vertical; direction: ltr; }
.check { display: flex; align-items: center; gap: 8px; color: var(--text); }
.check input { accent-color: var(--accent); width: 17px; height: 17px; }
.btn { display: inline-flex; align-items: center; justify-content: center; gap: 7px; border: 1px solid var(--line); background: #111a36; color: var(--text); padding: 9px 14px; border-radius: 11px; cursor: pointer; font: inherit; font-weight: 650; }
.btn:hover { border-color: var(--accent); text-decoration: none; }
.btn.primary { background: linear-gradient(135deg, #2dd4bf, #818cf8); color: #07101f; border: 0; }
.btn.danger { color: #ffdbe2; border-color: #713046; }
.btn.small { padding: 6px 10px; font-size: .84rem; }
.row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.actions { margin-top: 12px; }
pre.status { margin: 0; white-space: pre-wrap; word-break: break-word; background: #0c1326; border: 1px solid var(--line); border-radius: 12px; padding: 12px; font: .91rem/1.65 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; color: #dbe7ff; min-height: 52px; }
.notice { border-radius: 12px; padding: 10px 12px; margin-bottom: 10px; border: 1px solid var(--line); background: #111a36; }
.notice.ok { border-color: #1b6b5e; background: #0d2c2b; color: #b7fff2; }
.notice.err { border-color: #7a3348; background: #321522; color: #ffd5df; }
.file { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 10px 0; border-bottom: 1px solid rgba(41,52,90,.7); }
.file:last-child { border-bottom: 0; }
.file-name { font-weight: 650; word-break: break-word; }
.meta { color: var(--muted); font-size: .86rem; }
.badge { display: inline-block; padding: 2px 8px; border-radius: 999px; border: 1px solid var(--line); color: var(--muted); font-size: .78rem; }
.auth { width: min(430px, 100%); margin: 8vh auto 0; }
.auth .card { padding: 22px; }
.auth h1 { margin: 0 0 4px; font-size: 1.5rem; }
.footer { margin-top: 18px; text-align: center; color: var(--muted); font-size: .82rem; }
@media (max-width: 820px) {
  .half, .third { grid-column: span 12; }
  .wrap { padding: 12px 10px 36px; }
  .card { padding: 13px; border-radius: 14px; }
  .topbar { align-items: flex-start; }
  .btn { flex: 1 1 auto; }
}
@media (max-width: 480px) {
  body { font-size: 15px; }
  .brand { font-size: 1.1rem; }
  .actions .btn { width: 100%; }
  .file { align-items: flex-start; }
}
"""

AUTH_HTML = """<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{title} · voxy</title>
<style>{style}</style>
</head>
<body>
<div class="wrap">
  <div class="auth">
    <div class="card">
      <div class="brand" style="margin-bottom:14px"><span class="logo">v</span><span>voxy</span></div>
      <h1>{title}</h1>
      <p class="sub">{subtitle}</p>
      {notices}
      <form method="post" action="{action}">
        <label class="field">كلمة المرور
          <input type="password" name="password" autocomplete="{autocomplete}" minlength="8" required autofocus>
        </label>
        {confirm_field}
        <button class="btn primary" type="submit" style="width:100%;margin-top:10px">{button}</button>
      </form>
      {footer}
    </div>
  </div>
</div>
</body>
</html>
"""


def _notices_html(items):
    parts = []
    for item in items or []:
        kind = html.escape(str(item.get("kind", "info")))
        text = html.escape(str(item.get("text", ""))).replace("\n", "<br>")
        parts.append(f'<div class="notice {kind}">{text}</div>')
    return "\n".join(parts)


def render_auth_page(title, subtitle, action, button, error="", confirm=False, footer=""):
    notices = ""
    if error:
        notices = _notices_html([{"kind": "err", "text": error}])
    confirm_field = ""
    if confirm:
        confirm_field = (
            '<label class="field">تأكيد كلمة المرور'
            '<input type="password" name="confirm" autocomplete="new-password" '
            'minlength="8" required></label>'
        )
    return AUTH_HTML.format(
        title=html.escape(title),
        subtitle=html.escape(subtitle),
        style=STYLE,
        notices=notices,
        action=html.escape(action),
        autocomplete="new-password" if confirm else "current-password",
        confirm_field=confirm_field,
        button=html.escape(button),
        footer=footer,
    )


def _format_size(size):
    try:
        value = float(size or 0)
    except (TypeError, ValueError):
        value = 0.0
    if value < 1024:
        return f"{int(value)} B"
    if value < 1024 * 1024:
        return f"{value / 1024:.1f} KB"
    if value < 1024 * 1024 * 1024:
        return f"{value / (1024 * 1024):.1f} MB"
    return f"{value / (1024 * 1024 * 1024):.2f} GB"


def _base_dir(request):
    return request.app["voxy_base_dir"]


def _bot(request):
    return request.app["voxy_bot"]


def collect_status_data(request):
    bot_module = _bot(request)
    base = _base_dir(request)
    current_file, pending_files = bot_module.get_queue_snapshot()
    current_progress = None
    current = getattr(bot_module, "_current_job", None)
    if isinstance(current, dict):
        current_progress = current.get("progress")
    if not current_file and not pending_files:
        state = bot_module.load_state(base)
        current_rec = state.get("current")
        if isinstance(current_rec, dict):
            current_file = current_rec.get("file_name")
            current_progress = current_rec.get("progress")
        pending_files = [
            item.get("file_name", "")
            for item in state.get("queue", [])
            if isinstance(item, dict) and item.get("file_name")
        ]
    wait_info = bot_module.load_key_wait_info(base) if current_file else None
    completed = len(bot_module.list_available_files(base, download_base_url=""))
    queue_text = bot_module.build_queue_status_message(
        current_file, pending_files, completed, current_progress, wait_info
    )
    keys_text = bot_module.build_keys_message(base)
    manager = bot_module.get_archive_manager()
    archive_text = manager.build_status_section()
    archive_active = bool(manager.has_active())
    entries = bot_module.list_available_files(base)
    files = []
    output_dir = os.path.join(base, bot_module.OUTPUT_ROOT_NAME)
    for entry in entries:
        output = str(entry.get("output") or "").replace("\\", "/").lstrip("/")
        abs_path = os.path.join(base, *[p for p in output.split("/") if p])
        in_output = False
        try:
            in_output = os.path.commonpath(
                [os.path.realpath(abs_path), os.path.realpath(output_dir)]
            ) == os.path.realpath(output_dir)
        except (ValueError, OSError):
            in_output = False
        download_url = ""
        if in_output and os.path.isfile(abs_path):
            download_url = public_url(request, "/download/" + quote(output, safe="/"))
        files.append({
            "name": os.path.basename(output),
            "output": output,
            "size": int(entry.get("size") or 0),
            "size_text": _format_size(entry.get("size")),
            "view_url": download_url,
            "external_url": str(entry.get("download_url") or ""),
            "can_archive": in_output and os.path.isfile(abs_path),
        })
    return {
        "queue": {
            "current": current_file,
            "pending": pending_files,
            "progress": current_progress,
            "busy": bool(bot_module.is_bot_busy()),
            "text": queue_text,
        },
        "keys": {"text": keys_text},
        "archive": {
            "text": archive_text,
            "active": archive_active,
            "configured": bot_module.archive_uploader.config_has_credentials(
                bot_module.archive_uploader.load_config(base)
            ),
        },
        "files": files,
    }


def render_dashboard(request, session):
    bot_module = _bot(request)
    base = _base_dir(request)
    data = collect_status_data(request)
    archive_uploader = bot_module.archive_uploader
    archive_configured = data["archive"]["configured"]
    csrf = html.escape(str(session.get("csrf") or ""))
    prefix = html.escape(request_prefix(request))
    notices = _notices_html(_pop_flash(session))

    file_rows = []
    for idx, item in enumerate(data["files"], start=1):
        name = html.escape(item["name"])
        output = html.escape(item["output"])
        size = html.escape(item["size_text"])
        links = []
        if item["view_url"]:
            links.append(
                f'<a class="btn small" href="{html.escape(item["view_url"])}">تحميل</a>'
            )
        if item["external_url"]:
            links.append(
                f'<a class="btn small" href="{html.escape(item["external_url"])}" '
                'target="_blank" rel="noopener">رابط خارجي</a>'
            )
        check = ""
        if item["can_archive"]:
            check = (
                '<label class="check" style="margin:0">'
                f'<input type="checkbox" name="files" value="{output}"> اختيار</label>'
            )
        file_rows.append(
            '<div class="file">'
            f'<div><div class="file-name">{idx}. {name}</div>'
            f'<div class="meta">{size} · {output}</div></div>'
            f'<div class="row">{check}{"".join(links)}</div>'
            '</div>'
        )
    files_html = "".join(file_rows) or '<p class="sub">لا توجد ملفات جاهزة حالياً.</p>'

    archive_state = (
        '<span class="badge">مفعّل</span>' if archive_configured
        else '<span class="badge">غير مضبوط</span>'
    )
    archive_status_block = ""
    if data["archive"]["active"] or data["archive"]["text"]:
        archive_status_block = (
            '<pre class="status" id="archive-status">'
            f'{html.escape(data["archive"]["text"] or "")}</pre>'
            f'<form method="post" action="{prefix}/archive/cancel" class="actions">'
            f'<input type="hidden" name="csrf" value="{csrf}">'
            '<button class="btn danger small" type="submit">إلغاء الرفع النشط</button>'
            '</form>'
        )
    else:
        archive_status_block = (
            '<pre class="status" id="archive-status">لا يوجد رفع نشط حالياً.</pre>'
        )

    page = f"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>voxy · لوحة التحكم</title>
<style>{STYLE}</style>
</head>
<body>
<div class="wrap">
  <header class="topbar">
    <div>
      <div class="brand"><span class="logo">v</span><span>voxy</span></div>
      <div class="sub">تحويل النصوص والمقالات إلى صوت · لوحة تحكم الويب</div>
    </div>
    <form method="post" action="{prefix}/logout" class="row">
      <input type="hidden" name="csrf" value="{csrf}">
      <button class="btn small" type="submit">تسجيل الخروج</button>
    </form>
  </header>

  {notices}

  <div class="grid">
    <section class="card half">
      <h2>📤 رفع ملف صوتي</h2>
      <form method="post" action="{prefix}/upload" enctype="multipart/form-data">
        <input type="hidden" name="csrf" value="{csrf}">
        <label class="field">ملف .txt أو .zip
          <input type="file" name="file" accept=".txt,.zip" required>
        </label>
        <label class="check"><input type="checkbox" name="translate" value="1"> ترجمة المحتوى إلى العربية</label>
        <div class="actions"><button class="btn primary" type="submit">رفع وبدء المعالجة</button></div>
      </form>
    </section>

    <section class="card half">
      <h2>🔗 إضافة روابط مقالات</h2>
      <form method="post" action="{prefix}/urls">
        <input type="hidden" name="csrf" value="{csrf}">
        <label class="field">روابط http(s) مفصولة بفاصلة
          <textarea name="urls" placeholder="https://example.com/article" required></textarea>
        </label>
        <div class="row">
          <label class="check"><input type="checkbox" name="translate" value="1"> ترجمة</label>
          <label class="check"><input type="checkbox" name="priority" value="1"> أولوية عاجلة (now)</label>
        </div>
        <div class="actions"><button class="btn primary" type="submit">استخراج وإضافة</button></div>
      </form>
    </section>

    <section class="card">
      <h2>📋 حالة قائمة الانتظار</h2>
      <pre class="status" id="queue-status">{html.escape(data["queue"]["text"])}</pre>
      <div class="row actions">
        <form method="post" action="{prefix}/clear">
          <input type="hidden" name="csrf" value="{csrf}">
          <button class="btn small" type="submit">مسح المنتظرين</button>
        </form>
        <form method="post" action="{prefix}/zip">
          <input type="hidden" name="csrf" value="{csrf}">
          <button class="btn small" type="submit">🗜️ تجميع MP3 في ZIP</button>
        </form>
        <form method="post" action="{prefix}/clean">
          <input type="hidden" name="csrf" value="{csrf}">
          <button class="btn danger small" type="submit">🧹 تنظيف الملفات المنتهية</button>
        </form>
      </div>
    </section>

    <section class="card third">
      <h2>🔑 المفاتيح</h2>
      <pre class="status" id="keys-status">{html.escape(data["keys"]["text"])}</pre>
    </section>

    <section class="card" style="grid-column: span 12">
      <h2>📁 الملفات الجاهزة</h2>
      {files_html}
    </section>

    <section class="card">
      <h2>☁️ Archive.org {archive_state}</h2>
      {archive_status_block}
      <form method="post" action="{prefix}/archive/save">
        <input type="hidden" name="csrf" value="{csrf}">
        <div class="grid" style="gap:10px">
          <div class="half">
            <label class="field">Access Key
              <input type="password" name="access_key" autocomplete="off" placeholder="access_key">
            </label>
          </div>
          <div class="half">
            <label class="field">Secret Key
              <input type="password" name="secret_key" autocomplete="off" placeholder="secret_key">
            </label>
          </div>
        </div>
        <div class="row actions">
          <button class="btn small" type="submit">حفظ المفاتيح</button>
        </div>
      </form>
      <form method="post" action="{prefix}/archive/upload">
        <input type="hidden" name="csrf" value="{csrf}">
        <p class="sub">اختر ملفات من قائمة الملفات بالأعلى ثم ابدأ الرفع.</p>
        <button class="btn primary small" type="submit">رفع الملفات المختارة</button>
      </form>
    </section>
  </div>

  <div class="footer">voxy · واجهة ويب مستمرة ومتصلة بنفس قائمة المعالجة</div>
</div>
<script>
(function () {{
  const queueEl = document.getElementById("queue-status");
  const keysEl = document.getElementById("keys-status");
  const archiveEl = document.getElementById("archive-status");
  let wasBusy = {str(bool(data["queue"]["busy"])).lower()};
  let lastFiles = {len(data["files"])};
  async function refresh() {{
    try {{
      const res = await fetch("{prefix}/api/status", {{cache: "no-store"}});
      if (!res.ok) return;
      const data = await res.json();
      if (queueEl) queueEl.textContent = data.queue.text || "";
      if (keysEl) keysEl.textContent = data.keys.text || "";
      if (archiveEl) archiveEl.textContent = data.archive.text || "لا يوجد رفع نشط حالياً.";
      const busy = !!data.queue.busy;
      if (wasBusy && !busy && (data.files || []).length !== lastFiles) {{
        window.location.reload();
        return;
      }}
      wasBusy = busy;
      lastFiles = (data.files || []).length;
    }} catch (e) {{}}
  }}
  setInterval(refresh, 2500);
}})();
</script>
</body>
</html>"""
    return page


# ---------------------------------------------------------------------------
# Route handlers
# ---------------------------------------------------------------------------


async def handle_index(request):
    session = require_auth(request)
    return web.Response(
        text=render_dashboard(request, session),
        content_type="text/html",
    )


async def handle_setup_get(request):
    base = _base_dir(request)
    if load_auth_config(base) is not None:
        raise web.HTTPFound(public_url(request, "/login"))
    return web.Response(
        text=render_auth_page(
            "إنشاء كلمة المرور",
            "أنشئ كلمة مرور خاصة بك للدخول إلى واجهة voxy من أي جهاز.",
            public_url(request, "/setup"),
            "حفظ كلمة المرور والدخول",
            confirm=True,
            footer='<p class="sub">تُحفظ كلمة المرور مشفرة داخل الخادم فقط.</p>',
        ),
        content_type="text/html",
    )


async def handle_setup_post(request):
    base = _base_dir(request)
    if load_auth_config(base) is not None:
        raise web.HTTPFound(public_url(request, "/login"))
    data = await request.post()
    password = str(data.get("password") or "")
    confirm = str(data.get("confirm") or "")
    error = ""
    if len(password) < MIN_PASSWORD_LENGTH:
        error = f"كلمة المرور يجب أن تكون {MIN_PASSWORD_LENGTH} أحرف على الأقل."
    elif len(password) > 256:
        error = "كلمة المرور طويلة جداً."
    elif password != confirm:
        error = "كلمتا المرور غير متطابقتين."
    if error:
        return web.Response(
            text=render_auth_page(
                "إنشاء كلمة المرور",
                "أنشئ كلمة مرور خاصة بك للدخول إلى واجهة voxy من أي جهاز.",
                public_url(request, "/setup"),
                "حفظ كلمة المرور والدخول",
                error=error,
                confirm=True,
            ),
            content_type="text/html",
            status=200,
        )
    save_auth_config(password, base)
    response = web.Response(
        status=303, headers={"Location": public_url(request, "/")}
    )
    session, response = _create_session_cookie(request, response)
    _add_flash(session, "✅ تم إنشاء كلمة المرور وتسجيل الدخول.", "ok")
    return response


async def handle_login_get(request):
    base = _base_dir(request)
    if load_auth_config(base) is None:
        raise web.HTTPFound(public_url(request, "/setup"))
    return web.Response(
        text=render_auth_page(
            "تسجيل الدخول",
            "أدخل كلمة المرور للوصول إلى لوحة تحكم voxy.",
            public_url(request, "/login"),
            "دخول",
        ),
        content_type="text/html",
    )


async def handle_login_post(request):
    base = _base_dir(request)
    if load_auth_config(base) is None:
        raise web.HTTPFound(public_url(request, "/setup"))
    remote = request.remote or "unknown"
    if _login_limited(request.app, remote):
        return web.Response(
            text=render_auth_page(
                "تسجيل الدخول",
                "أدخل كلمة المرور للوصول إلى لوحة تحكم voxy.",
                public_url(request, "/login"),
                "دخول",
                error="محاولات كثيرة. حاول مرة أخرى بعد بضع دقائق.",
            ),
            content_type="text/html",
            status=429,
        )
    data = await request.post()
    password = str(data.get("password") or "")
    if not verify_password(password, load_auth_config(base)):
        _record_login_failure(request.app, remote)
        return web.Response(
            text=render_auth_page(
                "تسجيل الدخول",
                "أدخل كلمة المرور للوصول إلى لوحة تحكم voxy.",
                public_url(request, "/login"),
                "دخول",
                error="كلمة المرور غير صحيحة.",
            ),
            content_type="text/html",
            status=200,
        )
    _clear_login_failures(request.app, remote)
    response = web.Response(
        status=303, headers={"Location": public_url(request, "/")}
    )
    _create_session_cookie(request, response)
    return response


async def handle_logout(request):
    session = require_auth(request)
    await require_csrf(request, session)
    response = web.Response(
        status=303, headers={"Location": public_url(request, "/login")}
    )
    return _clear_session_cookie(request, response)


async def handle_upload(request):
    session = require_auth(request)
    bot_module = _bot(request)
    base = _base_dir(request)
    csrf = str(request.headers.get("X-CSRF-Token") or "")
    if csrf and not secrets.compare_digest(csrf, str(session.get("csrf") or "")):
        raise web.HTTPForbidden(text="Invalid CSRF token")
    translate = False
    file_name = ""
    dest_path = ""
    tmp_path = ""
    total = 0
    try:
        reader = await request.multipart()
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "csrf":
                token = await part.text()
                if not secrets.compare_digest(token, str(session.get("csrf") or "")):
                    raise web.HTTPForbidden(text="Invalid CSRF token")
                continue
            if part.name == "translate":
                value = await part.text()
                translate = value.strip().lower() in ("1", "true", "on", "yes")
                continue
            if part.name != "file":
                await part.release()
                continue
            raw_filename = unquote(part.filename or "")
            file_name = bot_module.sanitize_upload_name(raw_filename)
            if not file_name:
                await part.release()
                _add_flash(session, "⚠️ الملف غير مدعوم. أرسل .txt أو .zip فقط.", "err")
                raise web.HTTPSeeOther(public_url(request, "/"))
            dest_path = os.path.join(base, file_name)
            tmp_path = dest_path + ".web-download.tmp"
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            with open(tmp_path, "wb") as handle:
                while True:
                    chunk = await part.read_chunk(1024 * 256)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_UPLOAD_BYTES:
                        raise ValueError("upload too large")
                    handle.write(chunk)
        if not file_name or not tmp_path or not os.path.isfile(tmp_path):
            _add_flash(session, "⚠️ لم يتم اختيار ملف.", "err")
            raise web.HTTPSeeOther(public_url(request, "/"))
        os.replace(tmp_path, dest_path)
        worker_active, position, item = bot_module.enqueue_job(
            WebNotifier(), "web", file_name, total, translate=translate,
            direct_mp3=False,
        )
        try:
            bot_module.persist_runtime_state()
        finally:
            item["ready"].set()
        if worker_active:
            _add_flash(session, f"🕒 تم إضافة {file_name} إلى الطابور (رقم {position}).", "ok")
        else:
            _add_flash(session, f"⏳ بدأ تجهيز {file_name}.", "ok")
        raise web.HTTPSeeOther(public_url(request, "/"))
    except web.HTTPSeeOther:
        raise
    except web.HTTPForbidden:
        raise
    except Exception as exc:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        print(f"Web upload failed: {type(exc).__name__}")
        _add_flash(session, "❌ تعذر حفظ الملف المرفوع.", "err")
        raise web.HTTPSeeOther(public_url(request, "/"))


async def handle_urls(request):
    session = require_auth(request)
    data = await require_csrf(request, session)
    bot_module = _bot(request)
    base = _base_dir(request)
    text = str(data.get("urls") or "").strip()
    translate = str(data.get("translate") or "").lower() in ("1", "true", "on")
    priority = str(data.get("priority") or "").lower() in ("1", "true", "on")
    if not text:
        _add_flash(session, "⚠️ أدخل رابط مقال واحداً على الأقل.", "err")
        raise web.HTTPSeeOther(public_url(request, "/"))
    request_text = text
    if translate and "ترجم" not in request_text and " tr " not in f" {request_text} ":
        request_text += " ترجم"
    if priority and " now " not in f" {request_text} " and " 1 " not in f" {request_text} ":
        request_text += " now"
    parsed = bot_module.article_extractor.parse_article_request(request_text)
    if parsed is None:
        _add_flash(session, "⚠️ الرابط غير صالح أو غير مدعوم.", "err")
        raise web.HTTPSeeOther(public_url(request, "/"))
    async with bot_module.get_url_ingest_lock():
        try:
            result = await __import__("asyncio").to_thread(
                bot_module.article_extractor.prepare_articles, request_text, base
            )
        except Exception as exc:
            print(f"Web article preparation failed: {type(exc).__name__}")
            _add_flash(session, "❌ تعذر تجهيز الروابط.", "err")
            raise web.HTTPSeeOther(public_url(request, "/"))
    if not result.get("files") or not result.get("job_file"):
        lines = ["❌ تعذر استخراج محتوى المقال:"]
        for error in result.get("errors") or []:
            lines.append(f"• {error.get('url', '')}: {error.get('error', '')}")
        if len(lines) == 1:
            lines.append("• لم يتم العثور على مقال واضح.")
        _add_flash(session, "\n".join(lines), "err")
        raise web.HTTPSeeOther(public_url(request, "/"))
    report = bot_module.format_article_extraction_report(result)
    _add_flash(session, report, "ok")
    job_file = result["job_file"]
    path = os.path.join(base, job_file)
    try:
        upload_size = os.path.getsize(path) if os.path.isfile(path) else 0
    except OSError:
        upload_size = 0
    priority_flag = bool(result.get("priority"))
    translate_flag = bool(result.get("translate", parsed.get("translate")))
    direct_mp3 = bool(
        result.get("direct_mp3")
        if "direct_mp3" in result
        else ((len(result.get("files") or []) == 1) and job_file.lower().endswith(".txt"))
    )
    worker_active, position, item = bot_module.enqueue_job(
        WebNotifier(), "web", job_file, upload_size,
        priority=priority_flag, translate=translate_flag, direct_mp3=direct_mp3,
    )
    try:
        bot_module.persist_runtime_state()
    finally:
        item["ready"].set()
    if worker_active:
        _add_flash(session, f"🕒 تمت إضافة {job_file} إلى الطابور (رقم {position}).", "ok")
    raise web.HTTPSeeOther(public_url(request, "/"))


async def handle_zip(request):
    session = require_auth(request)
    await require_csrf(request, session)
    bot_module = _bot(request)
    try:
        info = await __import__("asyncio").to_thread(bot_module.create_articles_zip)
    except Exception as exc:
        print(f"Web zip creation failed: {type(exc).__name__}")
        _add_flash(session, "❌ تعذر إنشاء ملف ZIP.", "err")
        raise web.HTTPSeeOther(public_url(request, "/"))
    if not info.get("created"):
        _add_flash(session, "📂 لا توجد ملفات MP3 منفردة لتجميعها حالياً.")
    else:
        text = (
            f"🗜️ تم تجميع {info.get('count', 0)} ملف MP3 في {info.get('name', '')} "
            f"({_format_size(info.get('size', 0))})."
        )
        if info.get("download_url"):
            text += f"\n🔗 {info['download_url']}"
        removed = int(info.get("removed", info.get("count", 0)))
        if removed == info.get("count"):
            text += "\n🗑️ تم حذف ملفات MP3 المنفردة."
        _add_flash(session, text, "ok")
    raise web.HTTPSeeOther(public_url(request, "/"))


async def handle_clean(request):
    session = require_auth(request)
    await require_csrf(request, session)
    bot_module = _bot(request)
    protected = bot_module.protected_file_names(_base_dir(request))
    deleted, freed, failed = bot_module.clean_inputs_and_outputs(
        _base_dir(request), protected_names=protected
    )
    lines = []
    if deleted:
        lines.append(f"🧹 تم حذف {deleted} ملف وتحرير {_format_size(freed)} من المساحة.")
    else:
        lines.append("🧹 لا توجد ملفات منتهية للحذف حالياً.")
    if protected:
        lines.append(f"⏭️ تم استثناء {len(protected)} ملف قيد المعالجة أو الانتظار.")
    if failed:
        lines.append(f"⚠️ فشل حذف {failed} ملف.")
    _add_flash(session, "\n".join(lines), "ok")
    raise web.HTTPSeeOther(public_url(request, "/"))


async def handle_clear(request):
    session = require_auth(request)
    await require_csrf(request, session)
    bot_module = _bot(request)
    current_file, _ = bot_module.get_queue_snapshot()
    cleared_items = bot_module.drain_pending_jobs()
    bot_module.persist_runtime_state()
    cleared = len(cleared_items)
    if cleared:
        text = f"🧹 تم مسح {cleared} ملف من قائمة الانتظار."
    else:
        text = "📭 قائمة الانتظار فاضية."
    if current_file:
        text += f"\n⏳ العملية الحالية مستمرة: {current_file}"
    _add_flash(session, text, "ok")
    raise web.HTTPSeeOther(public_url(request, "/"))


async def handle_archive_save(request):
    session = require_auth(request)
    data = await require_csrf(request, session)
    bot_module = _bot(request)
    access = str(data.get("access_key") or "").strip()
    secret = str(data.get("secret_key") or "").strip()
    if not access and not secret:
        _add_flash(session, "⚠️ أدخل access_key وsecret_key.", "err")
        raise web.HTTPSeeOther(public_url(request, "/"))
    if not access or not secret:
        _add_flash(session, "⚠️ أدخل access_key وsecret_key معاً.", "err")
        raise web.HTTPSeeOther(public_url(request, "/"))
    try:
        bot_module.archive_uploader.save_credentials(
            access, secret, base_dir=_base_dir(request)
        )
    except ValueError:
        _add_flash(session, "⚠️ المفاتيح غير صالحة.", "err")
        raise web.HTTPSeeOther(public_url(request, "/"))
    _add_flash(session, "✅ تم حفظ مفاتيح Archive.org.", "ok")
    raise web.HTTPSeeOther(public_url(request, "/"))


def _resolve_output_path(base, rel):
    rel = str(rel or "").replace("\\", "/").lstrip("/")
    if not rel or ".." in rel.split("/"):
        return None
    output_dir = os.path.realpath(os.path.join(base, "voxy_output"))
    parts = [part for part in rel.split("/") if part]
    candidates = [os.path.realpath(os.path.join(base, *parts))]
    if parts and parts[0] != "voxy_output":
        candidates.append(os.path.realpath(os.path.join(output_dir, *parts)))
    for path in candidates:
        try:
            if os.path.commonpath([path, output_dir]) != output_dir:
                continue
        except ValueError:
            continue
        if os.path.isfile(path):
            return path
    return None


async def handle_archive_upload(request):
    session = require_auth(request)
    data = await require_csrf(request, session)
    bot_module = _bot(request)
    base = _base_dir(request)
    rels = data.getall("files", [])
    paths = []
    for rel in rels:
        path = _resolve_output_path(base, rel)
        if path is None:
            _add_flash(session, f"❌ الملف لم يعد موجوداً: {os.path.basename(str(rel))}", "err")
            raise web.HTTPSeeOther(public_url(request, "/"))
        paths.append(path)
    if not paths:
        _add_flash(session, "⚠️ اختر ملفاً واحداً على الأقل للرفع.", "err")
        raise web.HTTPSeeOther(public_url(request, "/"))
    manager = bot_module.get_archive_manager()
    try:
        batch_id = manager.start_batch(paths, base_dir=base)
    except Exception as exc:
        _add_flash(session, f"❌ تعذر بدء الرفع: {type(exc).__name__}", "err")
        raise web.HTTPSeeOther(public_url(request, "/"))
    _add_flash(session, f"☁️ بدأ رفع {len(paths)} ملف إلى Archive.org · {batch_id}", "ok")
    raise web.HTTPSeeOther(public_url(request, "/"))


async def handle_archive_cancel(request):
    session = require_auth(request)
    data = await require_csrf(request, session)
    bot_module = _bot(request)
    batch_id = str(data.get("batch_id") or "").strip() or None
    cancelled = bot_module.get_archive_manager().cancel(batch_id)
    if cancelled:
        _add_flash(session, "🛑 تم إلغاء الرفع.", "ok")
    else:
        _add_flash(session, "لا يوجد رفع نشط لإلغائه.")
    raise web.HTTPSeeOther(public_url(request, "/"))


async def handle_status_api(request):
    require_auth(request)
    return web.json_response(collect_status_data(request))


async def handle_download(request):
    require_auth(request)
    tail = request.match_info.get("tail", "")
    path = _resolve_output_path(_base_dir(request), tail)
    if path is None:
        raise web.HTTPNotFound()
    filename = os.path.basename(path)
    headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
    }
    return web.FileResponse(path, headers=headers)


def create_app(bot_module, base_dir=None):
    """Create the aiohttp application bound to the shared bot core module."""
    base = os.path.abspath(base_dir or bot_module.BASE_DIR)
    bot_module.BASE_DIR = base
    app = web.Application(
        client_max_size=MAX_UPLOAD_BYTES + 1024 * 1024,
        middlewares=[security_middleware],
    )
    app["voxy_bot"] = bot_module
    app["voxy_base_dir"] = base
    app["voxy_sessions"] = {}
    app["voxy_login_failures"] = {}
    app.router.add_get("/", handle_index)
    app.router.add_get("/setup", handle_setup_get)
    app.router.add_post("/setup", handle_setup_post)
    app.router.add_get("/login", handle_login_get)
    app.router.add_post("/login", handle_login_post)
    app.router.add_post("/logout", handle_logout)
    app.router.add_post("/upload", handle_upload)
    app.router.add_post("/urls", handle_urls)
    app.router.add_post("/zip", handle_zip)
    app.router.add_post("/clean", handle_clean)
    app.router.add_post("/clear", handle_clear)
    app.router.add_post("/archive/save", handle_archive_save)
    app.router.add_post("/archive/upload", handle_archive_upload)
    app.router.add_post("/archive/cancel", handle_archive_cancel)
    app.router.add_get("/api/status", handle_status_api)
    app.router.add_get("/download/{tail:.*}", handle_download)
    return app


async def start_web_server(bot_module, host=DEFAULT_HOST, port=DEFAULT_PORT, base_dir=None):
    """Start the web UI inside the caller's running asyncio loop."""
    app = create_app(bot_module, base_dir=base_dir)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    print(f"voxy web UI listening on http://{host}:{port}")
    return runner


def _load_bot_module(base_dir):
    path = os.path.join(base_dir, "bot.py")
    spec = importlib.util.spec_from_file_location("voxy_bot_standalone", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["voxy_bot_standalone"] = module
    spec.loader.exec_module(module)
    return module


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run the voxy web interface")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--base-dir", default=os.path.dirname(os.path.abspath(__file__)))
    args = parser.parse_args(argv)
    bot_module = _load_bot_module(args.base_dir)
    app = create_app(bot_module, base_dir=args.base_dir)
    web.run_app(app, host=args.host, port=args.port, access_log=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
