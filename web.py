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
    if data.get("disabled") is True:
        return data
    if not data.get("password_hash") or not data.get("salt"):
        return None
    return data


def auth_is_disabled(config):
    return isinstance(config, dict) and config.get("disabled") is True


def save_auth_disabled(base_dir=None):
    """Disable the web password without exposing or discarding any secret."""
    config = {"version": 1, "disabled": True, "updated_at": int(time.time())}
    path = auth_path(base_dir)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(config, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return config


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
        pending = request.get("voxy_set_session")
        if pending:
            token, session = pending
            if response.cookies.get(SESSION_COOKIE) is None:
                response.set_cookie(
                    SESSION_COOKIE,
                    token,
                    max_age=SESSION_MAX_AGE,
                    httponly=True,
                    samesite="Lax",
                    path=_cookie_path(request),
                )
    return response


def _public_session(request):
    """Return a CSRF-capable session when the password is intentionally off."""
    session = current_session(request)
    if session is not None:
        return session
    session = _new_session()
    _get_sessions(request.app)[session["token"]] = session
    request["voxy_set_session"] = (session["token"], session)
    return session


def require_auth(request):
    config = load_auth_config(request.app["voxy_base_dir"])
    if config is None:
        raise web.HTTPFound(public_url(request, "/setup"))
    if auth_is_disabled(config):
        return _public_session(request)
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
{font_link}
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


FONT_LINK = (
    '<link rel="preconnect" href="https://fonts.googleapis.com">'
    '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
    '<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans+Arabic:'
    'wght@300;400;500;600;700&display=swap" rel="stylesheet">'
)

STYLE = r"""
:root {
  color-scheme: dark;
  --bg: #070b13;
  --surface: #0f1524;
  --surface2: #141d31;
  --surface3: #19243c;
  --line: #22304a;
  --line2: #2e3f60;
  --text: #edf4ff;
  --muted: #91a0bc;
  --faint: #6f7e9b;
  --accent: #5eead4;
  --accent2: #8b9dff;
  --danger: #fb7185;
  --warn: #fbbf24;
  --ok: #34d399;
  --radius: 18px;
}
* { box-sizing: border-box; }
html { background: var(--bg); }
body {
  margin: 0;
  min-height: 100vh;
  color: var(--text);
  line-height: 1.65;
  font-family: "IBM Plex Sans Arabic", "Segoe UI", Tahoma, sans-serif;
  background:
    radial-gradient(900px 420px at 85% -10%, rgba(94,234,212,.10), transparent 60%),
    radial-gradient(760px 420px at 5% 0%, rgba(139,157,255,.12), transparent 62%),
    var(--bg);
  -webkit-font-smoothing: antialiased;
}
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
button, input, textarea, select { font-family: inherit; }
.wrap { width: min(1180px, 100%); margin: 0 auto; padding: 20px 16px 56px; }
.sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0,0,0,0); white-space: nowrap; border: 0; }
.topbar { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 10px; }
.brand-wrap { min-width: 0; }
.brand { display: flex; align-items: center; gap: 11px; font-weight: 700; font-size: 1.3rem; letter-spacing: -.2px; }
.logo { width: 40px; height: 40px; border-radius: 13px; display: grid; place-items: center; background: linear-gradient(135deg, var(--accent), var(--accent2)); color: #06111d; font-weight: 700; font-size: 1.15rem; box-shadow: 0 6px 18px rgba(94,234,212,.18); }
.sub { color: var(--muted); font-size: .9rem; }
.logout-form { margin: 0; }
.logout-btn { color: #ffd8e2; border-color: rgba(251,113,133,.28); background: rgba(251,113,133,.07); }
.logout-btn:hover { border-color: var(--danger); background: rgba(251,113,133,.14); }
.tabs { display: flex; gap: 6px; overflow-x: auto; padding: 6px; margin: 0 0 18px; background: rgba(15,21,36,.82); border: 1px solid var(--line); border-radius: 16px; scrollbar-width: none; }
.tabs::-webkit-scrollbar { display: none; }
.tab { flex: 0 0 auto; display: inline-flex; align-items: center; gap: 7px; padding: 9px 14px; border-radius: 11px; color: var(--muted); font-weight: 500; font-size: .92rem; white-space: nowrap; }
.tab:hover { color: var(--text); background: rgba(255,255,255,.04); text-decoration: none; }
.tab.active { color: #06111d; background: linear-gradient(135deg, var(--accent), var(--accent2)); font-weight: 600; }
.grid { display: grid; grid-template-columns: repeat(12, minmax(0, 1fr)); gap: 16px; }
.card { grid-column: span 12; min-width: 0; background: linear-gradient(180deg, rgba(20,29,49,.94), rgba(15,21,36,.96)); border: 1px solid var(--line); border-radius: var(--radius); padding: 18px; box-shadow: 0 12px 34px rgba(0,0,0,.22); }
.card h2 { margin: 0 0 14px; font-size: 1.05rem; font-weight: 600; display: flex; align-items: center; gap: 8px; }
.card h3 { margin: 0 0 8px; font-size: .98rem; font-weight: 600; }
.half { grid-column: span 6; }
.third { grid-column: span 4; }
.fourth { grid-column: span 3; }
.span-8 { grid-column: span 8; }
.span-4 { grid-column: span 4; }
.section-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-bottom: 14px; }
.section-head h2 { margin: 0; }
label.field { display: block; margin: 10px 0; color: var(--muted); font-size: .88rem; font-weight: 500; }
input[type=text], input[type=password], input[type=file], textarea, select { width: 100%; margin-top: 6px; background: #0a1120; color: var(--text); border: 1px solid var(--line); border-radius: 12px; padding: 11px 12px; font: inherit; outline: none; transition: border-color .15s ease, box-shadow .15s ease; }
input::placeholder, textarea::placeholder { color: var(--faint); }
input:focus, textarea:focus, select:focus { border-color: var(--accent); box-shadow: 0 0 0 3px rgba(94,234,212,.10); }
input[type=file] { padding: 8px; }
input[type=file]::file-selector-button { background: var(--surface3); color: var(--text); border: 1px solid var(--line); border-radius: 9px; padding: 7px 10px; margin-inline-end: 10px; cursor: pointer; font-family: inherit; }
textarea { min-height: 92px; resize: vertical; direction: ltr; }
.check { display: inline-flex; align-items: center; gap: 8px; color: var(--text); font-size: .9rem; cursor: pointer; }
.check input { accent-color: var(--accent); width: 17px; height: 17px; }
.btn { display: inline-flex; align-items: center; justify-content: center; gap: 7px; border: 1px solid var(--line2); background: var(--surface3); color: var(--text); padding: 9px 14px; border-radius: 11px; cursor: pointer; font: inherit; font-weight: 500; font-size: .9rem; line-height: 1.4; transition: border-color .15s ease, background .15s ease, transform .15s ease; }
.btn:hover { border-color: var(--accent); text-decoration: none; background: #1d2b48; }
.btn:active { transform: translateY(1px); }
.btn.primary { background: linear-gradient(135deg, #3dd9c0, #7f99ff); color: #06111d; border: 0; font-weight: 600; }
.btn.primary:hover { filter: brightness(1.07); background: linear-gradient(135deg, #3dd9c0, #7f99ff); }
.btn.danger { color: #ffd8e2; border-color: #74344a; background: rgba(251,113,133,.08); }
.btn.danger:hover { border-color: var(--danger); background: rgba(251,113,133,.14); }
.btn.small { padding: 6px 10px; font-size: .83rem; border-radius: 9px; }
.btn.block { width: 100%; }
.row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.between { justify-content: space-between; }
.actions { margin-top: 12px; }
.badge { display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px; border-radius: 999px; border: 1px solid var(--line2); color: var(--muted); font-size: .75rem; font-weight: 500; background: rgba(255,255,255,.02); }
.badge.ok { color: #a7f3d0; border-color: #1e6658; background: rgba(52,211,153,.10); }
.badge.warn { color: #fde68a; border-color: #70551c; background: rgba(251,191,36,.10); }
.badge.danger { color: #ffd0db; border-color: #7b344a; background: rgba(251,113,133,.10); }
.badge.info { color: #ced8ff; border-color: #3e4a86; background: rgba(139,157,255,.10); }
.meta { color: var(--muted); font-size: .82rem; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; direction: ltr; unicode-bidi: plaintext; }
.notice { border-radius: 13px; padding: 11px 13px; margin-bottom: 12px; border: 1px solid var(--line); background: var(--surface2); white-space: normal; }
.notice.ok { border-color: #1b6b5e; background: rgba(13,44,43,.78); color: #c4fff5; }
.notice.err { border-color: #7a3348; background: rgba(50,21,34,.85); color: #ffd5df; }
.stats { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin-bottom: 16px; }
.stat { background: rgba(15,21,36,.82); border: 1px solid var(--line); border-radius: 15px; padding: 13px 14px; }
.stat .num { font-size: 1.35rem; font-weight: 700; line-height: 1.2; }
.stat .lbl { color: var(--muted); font-size: .8rem; margin-top: 2px; }
.stats.mini-stats { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; margin-bottom: 14px; }
.mini-stats .stat { display: flex; align-items: center; gap: 9px; padding: 8px 11px; border-radius: 12px; min-width: 0; }
.mini-stats .stat-ico { width: 28px; height: 28px; flex: 0 0 28px; border-radius: 9px; display: grid; place-items: center; font-size: .9rem; background: rgba(255,255,255,.04); }
.mini-stats .stat .num { font-size: 1.08rem; font-weight: 700; }
.mini-stats .stat .lbl { font-size: .73rem; margin-top: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.mini-stats .stat-files { border-color: rgba(96,165,250,.30); background: linear-gradient(135deg, rgba(59,130,246,.14), rgba(15,21,36,.78)); }
.mini-stats .stat-files .num, .mini-stats .stat-files .stat-ico { color: #93c5fd; }
.mini-stats .stat-queue { border-color: rgba(251,191,36,.28); background: linear-gradient(135deg, rgba(245,158,11,.12), rgba(15,21,36,.78)); }
.mini-stats .stat-queue .num, .mini-stats .stat-queue .stat-ico { color: #fcd34d; }
.mini-stats .stat-keys { border-color: rgba(52,211,153,.32); background: linear-gradient(135deg, rgba(16,185,129,.13), rgba(15,21,36,.78)); }
.mini-stats .stat-keys .num-active { color: #34d399; }
.mini-stats .stat-keys .num-total { color: #8fa2c0; font-size: .82em; font-weight: 500; }
.mini-stats .stat-keys .stat-ico { color: #6ee7b7; }
.queue-panel { display: grid; gap: 12px; }
.queue-current { background: #0b1222; border: 1px solid var(--line); border-radius: 15px; padding: 14px; }
.queue-title { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; margin-bottom: 8px; }
.queue-file { font-weight: 600; word-break: break-word; }
.progress-track { height: 9px; border-radius: 999px; overflow: hidden; background: #18233b; margin-top: 10px; }
.progress-bar { height: 100%; width: 0%; border-radius: inherit; background: linear-gradient(90deg, var(--accent), var(--accent2)); transition: width .35s ease; }
.progress-label { margin-top: 6px; color: var(--muted); font-size: .82rem; }
.wait-banner { margin-top: 10px; padding: 10px 12px; border-radius: 12px; border: 1px solid #70551c; background: rgba(251,191,36,.08); color: #fde68a; font-size: .86rem; }
.pending-list { display: grid; gap: 7px; margin: 0; padding: 0; list-style: none; }
.pending-item { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; background: rgba(10,17,32,.62); border: 1px solid var(--line); border-radius: 12px; padding: 9px 11px; }
.pending-name { font-size: .9rem; word-break: break-word; }
.empty { color: var(--muted); background: rgba(10,17,32,.45); border: 1px dashed var(--line2); border-radius: 13px; padding: 16px; text-align: center; font-size: .9rem; }
.file-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 11px; }
.file-card { display: flex; flex-direction: column; gap: 7px; padding: 11px 12px; background: rgba(10,17,32,.62); border: 1px solid var(--line); border-radius: 14px; min-width: 0; transition: border-color .15s ease, background .15s ease; }
.file-card:hover { border-color: var(--line2); background: rgba(13,22,41,.78); }
.file-top { display: flex; align-items: flex-start; gap: 10px; min-width: 0; }
.file-icon { width: 36px; height: 36px; flex: 0 0 36px; border-radius: 11px; display: grid; place-items: center; background: var(--surface3); border: 1px solid var(--line); font-size: .95rem; }
.file-info { min-width: 0; flex: 1; }
.file-name { font-weight: 600; font-size: .91rem; word-break: break-word; }
.file-meta-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; margin-top: 4px; }
.file-meta { display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.file-links { display: inline-flex; align-items: center; gap: 5px; }
.file-links .btn.small { padding: 4px 9px; font-size: .77rem; border-radius: 8px; }
.icon-btn { width: 29px; height: 29px; padding: 0; flex: 0 0 29px; }
.icon-btn svg { width: 15px; height: 15px; display: block; }
.file-select { padding-top: 1px; }
.search-box { max-width: 320px; min-width: 200px; flex: 1; }
.key-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 11px; }
.key-card { background: rgba(10,17,32,.62); border: 1px solid var(--line); border-radius: 14px; padding: 13px; display: grid; gap: 9px; }
.key-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.key-stats { display: flex; gap: 14px; flex-wrap: wrap; color: var(--muted); font-size: .8rem; }
.key-actions { display: flex; gap: 7px; flex-wrap: wrap; }
.subnav { display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 16px; padding: 5px; border: 1px solid var(--line); border-radius: 14px; background: rgba(10,17,32,.45); }
.subtab { border: 0; background: transparent; color: var(--muted); padding: 8px 12px; border-radius: 10px; cursor: pointer; font: inherit; font-size: .89rem; }
.subtab:hover { color: var(--text); background: rgba(255,255,255,.04); }
.subtab.active { color: #06111d; background: linear-gradient(135deg, var(--accent), var(--accent2)); font-weight: 600; }
.settings-panel[hidden] { display: none; }
.form-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0 14px; }
.divider { height: 1px; background: var(--line); margin: 16px 0; }
.note { color: var(--muted); font-size: .83rem; margin: 8px 0; }
.auth { width: min(440px, 100%); margin: 8vh auto 0; }
.auth .card { padding: 24px; }
.auth h1 { margin: 0 0 4px; font-size: 1.55rem; font-weight: 600; }
.footer { margin-top: 22px; text-align: center; color: var(--faint); font-size: .78rem; }
.searchable[hidden] { display: none !important; }
@media (max-width: 900px) {
  .half, .third, .fourth, .span-8, .span-4 { grid-column: span 12; }
  .stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .file-grid, .key-grid { grid-template-columns: 1fr; }
}
@media (max-width: 600px) {
  .wrap { padding: 12px 10px 38px; }
  .card { padding: 14px; border-radius: 16px; }
  .topbar { align-items: center; }
  .tabs { border-radius: 13px; }
  .tab { padding: 8px 11px; font-size: .86rem; }
  .form-grid { grid-template-columns: 1fr; }
  .stats { gap: 8px; }
  .stat { padding: 10px 11px; border-radius: 12px; }
  .stat .num { font-size: 1.15rem; }
  .mini-stats .stat { padding: 7px 8px; gap: 6px; }
  .mini-stats .stat-ico { display: none; }
  .mini-stats .stat .num { font-size: 1rem; }
  .mini-stats .stat .lbl { font-size: .67rem; }
  .actions .btn, .file-links .btn, .key-actions .btn { flex: 1 1 auto; }
  .file-links .icon-btn { flex: 0 0 29px; }
  body { font-size: 15px; }
}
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
        font_link=FONT_LINK,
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
    config = load_auth_config(base)
    if config is not None:
        raise web.HTTPFound(
            public_url(request, "/" if auth_is_disabled(config) else "/login")
        )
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
    config = load_auth_config(base)
    if config is not None:
        raise web.HTTPFound(
            public_url(request, "/" if auth_is_disabled(config) else "/login")
        )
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
    config = load_auth_config(base)
    if config is None:
        raise web.HTTPFound(public_url(request, "/setup"))
    if auth_is_disabled(config):
        raise web.HTTPFound(public_url(request, "/"))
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
    config = load_auth_config(base)
    if config is None:
        raise web.HTTPFound(public_url(request, "/setup"))
    if auth_is_disabled(config):
        raise web.HTTPFound(public_url(request, "/"))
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


STATUS_BADGES = {
    "active": ("ok", "نشط"),
    "exhausted": ("warn", "مستنفد"),
    "cooldown": ("warn", "تبريد مؤقت"),
    "token_limit": ("warn", "حد التوكنز"),
    "invalid": ("danger", "تالف"),
    "disabled": ("danger", "معطّل"),
}


def _progress_info(progress):
    if not isinstance(progress, dict):
        return {"percent": 0, "done": 0, "total": 0, "label": "", "book": ""}
    try:
        done = int(progress.get("done", 0))
        total = int(progress.get("total", 0))
    except (TypeError, ValueError):
        done, total = 0, 0
    if total <= 0:
        return {"percent": 0, "done": 0, "total": 0, "label": "", "book": ""}
    done = max(0, min(done, total))
    percent = int(done * 100 / total)
    book = ""
    try:
        if int(progress.get("book_total", 1)) > 1:
            book = f"الكتاب {int(progress.get('book_index', 1))}/{int(progress.get('book_total', 1))}"
            if progress.get("book_name"):
                book += f" · {progress.get('book_name')}"
    except (TypeError, ValueError):
        book = ""
    return {
        "percent": percent,
        "done": done,
        "total": total,
        "label": f"{done}/{total} جزء · {percent}%",
        "book": book,
    }


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, (dict, list)) else default
    except (OSError, ValueError, TypeError):
        return default


def _atomic_json(path, data, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


def collect_status_data(request):
    """Rich status payload shared by pages and /api/status."""
    bot_module = _bot(request)
    base = _base_dir(request)
    current_file, pending_files = bot_module.get_queue_snapshot()
    current_item = getattr(bot_module, "_current_job", None)
    current_progress = current_item.get("progress") if isinstance(current_item, dict) else None
    wait_info = None
    if not current_file and not pending_files:
        state = bot_module.load_state(base)
        current_rec = state.get("current")
        if isinstance(current_rec, dict) and current_rec.get("file_name"):
            current_file = current_rec.get("file_name")
            current_item = current_rec
            current_progress = current_rec.get("progress")
        pending_state = [
            item for item in state.get("queue", [])
            if isinstance(item, dict) and item.get("file_name")
        ]
        pending_files = [item.get("file_name", "") for item in pending_state]
    else:
        state = bot_module.load_state(base)
        pending_state = list(state.get("queue", []))
        current_rec = state.get("current")
        if isinstance(current_rec, dict) and not current_progress:
            current_progress = current_rec.get("progress")
    if current_file:
        try:
            wait_info = bot_module.load_key_wait_info(base)
        except Exception:
            wait_info = None
    completed = len(bot_module.list_available_files(base, download_base_url=""))
    queue_text = bot_module.build_queue_status_message(
        current_file, pending_files, completed, current_progress, wait_info
    )
    keys_text = bot_module.build_keys_message(base)
    try:
        keys_info = bot_module.collect_keys_status(base)
    except Exception:
        keys_info = None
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
        ext = os.path.splitext(output)[1].lower().lstrip(".") or "file"
        files.append({
            "name": os.path.basename(output),
            "output": output,
            "size": int(entry.get("size") or 0),
            "size_text": _format_size(entry.get("size")),
            "view_url": download_url,
            "external_url": str(entry.get("download_url") or ""),
            "can_archive": in_output and os.path.isfile(abs_path),
            "ext": ext.upper(),
        })

    # Pending metadata (priority / paused flags where available).
    metadata = {}
    try:
        for item in list(bot_module.queue_runtime_items()) + list(bot_module.paused_runtime_items()):
            if isinstance(item, dict) and item.get("file_name"):
                metadata[item["file_name"]] = item
    except Exception:
        pass
    for item in pending_state:
        if isinstance(item, dict) and item.get("file_name"):
            metadata.setdefault(item["file_name"], item)
    pending_items = []
    for name in pending_files:
        info = metadata.get(name) or {}
        pending_items.append({
            "name": name,
            "priority": bool(info.get("priority")),
            "translate": bool(info.get("translate")),
            "direct_mp3": bool(info.get("direct_mp3")),
            "size_text": _format_size(info.get("size") or info.get("upload_size") or 0),
        })
    progress = _progress_info(current_progress)
    current_meta = current_item if isinstance(current_item, dict) else {}
    current_job = None
    if current_file:
        current_job = {
            "name": current_file,
            "size_text": _format_size(current_meta.get("size") or current_meta.get("upload_size") or 0),
            "priority": bool(current_meta.get("priority")),
            "translate": bool(current_meta.get("translate")),
            "direct_mp3": bool(current_meta.get("direct_mp3")),
            "progress": progress,
        }
    return {
        "queue": {
            "current": current_file,
            "pending": pending_files,
            "progress": current_progress,
            "busy": bool(bot_module.is_bot_busy()),
            "text": queue_text,
            "current_job": current_job,
            "pending_items": pending_items,
            "wait": wait_info if isinstance(wait_info, dict) else None,
        },
        "keys": {"text": keys_text, "info": keys_info},
        "archive": {
            "text": archive_text,
            "active": archive_active,
            "configured": bot_module.archive_uploader.config_has_credentials(
                bot_module.archive_uploader.load_config(base)
            ),
        },
        "files": files,
    }


def _flash_html(session):
    return _notices_html(_pop_flash(session))


def _nav_html(prefix, active, csrf):
    items = [
        ("dashboard", "/", "🏠 الرئيسية"),
        ("files", "/files", "📁 الملفات"),
        ("keys", "/keys", "🔑 المفاتيح"),
        ("settings", "/settings", "⚙️ الإعدادات"),
    ]
    links = "".join(
        f'<a class="tab{" active" if key == active else ""}" href="{prefix}{path}">{label}</a>'
        for key, path, label in items
    )
    return (
        '<header class="topbar">'
        '<div class="brand-wrap"><div class="brand"><span class="logo">v</span><span>voxy</span></div>'
        '<div class="sub">تحويل النصوص والمقالات إلى صوت</div></div>'
        f'<form class="logout-form" method="post" action="{prefix}/logout">'
        f'<input type="hidden" name="csrf" value="{csrf}">'
        '<button class="btn small logout-btn" type="submit" title="تسجيل الخروج">خروج</button></form>'
        '</header>'
        f'<nav class="tabs" aria-label="التنقل">{links}</nav>'
    )


def _page_shell(title, prefix, active, csrf, body, script=""):
    return f"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{html.escape(title)} · voxy</title>
{FONT_LINK}
<style>{STYLE}</style>
</head>
<body>
<div class="wrap">
  {_nav_html(prefix, active, csrf)}
  {body}
  <div class="footer">voxy · واجهة ويب خفيفة ومتصلة بنفس قائمة المعالجة</div>
</div>
{script}
</body>
</html>"""


LINK_ICON_SVG = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M10 13a5 5 0 0 0 7.07 0l2-2a5 5 0 0 0-7.07-7.07l-1.1 1.1"/>'
    '<path d="M14 11a5 5 0 0 0-7.07 0l-2 2a5 5 0 0 0 7.07 7.07l1.1-1.1"/>'
    '</svg>'
)


def _file_card_html(item, idx, prefix, csrf, checkbox=True, removable=True):
    name = html.escape(item["name"])
    output = html.escape(item["output"])
    url = html.escape(item.get("view_url") or "")
    external = html.escape(item.get("external_url") or "")
    ext = html.escape(item.get("ext") or "FILE")
    icon = "🎵" if ext == "MP3" else "🗜️" if ext == "ZIP" else "📄"
    links = []
    if url:
        links.append(f'<a class="btn small primary" href="{url}">تحميل</a>')
    if external:
        links.append(
            f'<a class="btn small icon-btn" href="{external}" target="_blank" rel="noopener" '
            f'title="فتح الرابط الخارجي" aria-label="فتح الرابط الخارجي">{LINK_ICON_SVG}</a>'
        )
    check = ""
    if checkbox and item.get("can_archive"):
        check = (
            '<div class="file-select"><label class="check"><input type="checkbox" name="files" '
            f'value="{output}"> اختيار للرفع</label></div>'
        )
    return (
        f'<article class="file-card searchable" data-name="{name.lower()}" data-ext="{ext.lower()}">'
        f'<div class="file-top"><div class="file-icon">{icon}</div>'
        f'<div class="file-info"><div class="file-name" title="{name}">{name}</div>'
        '<div class="file-meta-row"><span class="file-meta">'
        f'<span class="meta">{html.escape(item["size_text"])}</span>'
        f'<span class="badge">{ext}</span></span>'
        f'<span class="file-links">{"".join(links)}</span></div></div></div>'
        f'{check}</article>'
    )


def _files_markup(files, prefix, csrf, checkbox=True):
    if not files:
        return '<div class="empty">📂 لا توجد ملفات جاهزة للتحميل حالياً.</div>'
    cards = "".join(
        _file_card_html(item, idx, prefix, csrf, checkbox=checkbox)
        for idx, item in enumerate(files, start=1)
    )
    return f'<div class="file-grid">{cards}</div>'


def _queue_panel_html(queue, prefix, csrf):
    current = queue.get("current_job")
    wait = queue.get("wait") if isinstance(queue.get("wait"), dict) else None
    pending = queue.get("pending_items") or []
    if current:
        prog = current.get("progress") or {}
        percent = int(prog.get("percent") or 0)
        badges = []
        if current.get("priority"):
            badges.append('<span class="badge warn">أولوية عاجلة</span>')
        if current.get("translate"):
            badges.append('<span class="badge info">ترجمة</span>')
        if current.get("direct_mp3"):
            badges.append('<span class="badge">MP3 مباشر</span>')
        wait_html = ""
        if wait and wait.get("reset_text"):
            wait_html = (
                '<div class="wait-banner" id="queue-wait-banner">⏸️ لا توجد مفاتيح متاحة حاليًا · '
                f'التجديد {html.escape(str(wait.get("reset_text") or ""))} '
                f'(متبقي {html.escape(str(wait.get("remaining_text") or ""))})</div>'
            )
        current_html = (
            '<div class="queue-current" id="queue-current-card">'
            f'<div class="queue-title"><div class="queue-file" id="queue-current-name">{html.escape(current["name"])}</div>'
            f'<div class="row">{"".join(badges)}</div></div>'
            f'<div class="meta" id="queue-current-meta">{html.escape(current.get("size_text") or "")}'
            f'{" · " + html.escape(prog.get("book") or "") if prog.get("book") else ""}</div>'
            '<div class="progress-track" id="queue-progress"><div class="progress-bar" id="queue-progress-bar" '
            f'style="width:{percent}%"></div></div>'
            f'<div class="progress-label" id="queue-progress-label">{html.escape(prog.get("label") or "بدء المعالجة...")}</div>'
            f'{wait_html}</div>'
        )
    else:
        current_html = (
            '<div class="empty" id="queue-current-card">✅ لا توجد عملية قيد المعالجة حالياً.'
            '<div class="progress-track" id="queue-progress" hidden>'
            '<div class="progress-bar" id="queue-progress-bar" style="width:0%"></div></div></div>'
        )
    if pending:
        items = "".join(
            '<li class="pending-item">'
            f'<span class="pending-name">{idx}. {html.escape(item["name"])}</span>'
            '<span class="row">'
            + ('<span class="badge warn">أولوية</span>' if item.get("priority") else "")
            + ('<span class="badge info">ترجمة</span>' if item.get("translate") else "")
            + (f'<span class="meta">{html.escape(item["size_text"])}</span>' if item.get("size_text") not in ("", "0 B") else "")
            + "</span></li>"
            for idx, item in enumerate(pending, start=1 if not current else 2)
        )
        pending_html = f'<ul class="pending-list" id="queue-pending-list">{items}</ul>'
    else:
        pending_html = '<div class="empty" id="queue-pending-empty">📭 لا توجد ملفات في الانتظار.</div>'
    return f'<div class="queue-panel">{current_html}{pending_html}</div>'


def render_dashboard(request, session):
    base = _base_dir(request)
    data = collect_status_data(request)
    prefix = html.escape(request_prefix(request))
    csrf = html.escape(str(session.get("csrf") or ""))
    queue = data["queue"]
    keys = data["keys"]
    keys_info = keys.get("info") or {}
    files = data["files"]
    archive = data["archive"]
    auth_disabled_banner = ""
    if auth_is_disabled(load_auth_config(base)):
        auth_disabled_banner = (
            '<div class="notice">🔓 كلمة مرور الواجهة معطلة حالياً. '
            'يمكنك تفعيلها من تبويب الإعدادات ← الأمان.</div>'
        )
    key_active = keys_info.get("active", "—")
    key_total = keys_info.get("total", "—")
    stats = (
        '<div class="stats mini-stats">'
        '<div class="stat stat-files"><span class="stat-ico">📁</span>'
        f'<div><div class="num">{len(files)}</div><div class="lbl">ملفات جاهزة</div></div></div>'
        '<div class="stat stat-queue"><span class="stat-ico">📋</span>'
        f'<div><div class="num">{len(queue.get("pending") or [])}</div><div class="lbl">في الانتظار</div></div></div>'
        '<div class="stat stat-keys"><span class="stat-ico">🔑</span>'
        f'<div><div class="num"><span class="num-active">{html.escape(str(key_active))}</span>'
        f'<span class="num-total">/{html.escape(str(key_total))}</span></div>'
        '<div class="lbl">مفاتيح نشطة</div></div></div>'
        '</div>'
    )
    archive_html = ""
    if archive.get("active") or archive.get("text"):
        archive_html = (
            '<section class="card"><div class="section-head"><h2>☁️ رفع Archive.org</h2>'
            f'<form method="post" action="{prefix}/archive/cancel">'
            f'<input type="hidden" name="csrf" value="{csrf}">'
            '<input type="hidden" name="batch_id" value="">'
            '<button class="btn danger small" type="submit">إلغاء الرفع</button></form></div>'
            f'<pre class="status" id="archive-status">{html.escape(archive.get("text") or "")}</pre></section>'
        )
    else:
        archive_html = (
            f'<pre class="sr-only" id="archive-status">{html.escape(archive.get("text") or "لا يوجد رفع نشط حالياً.")}</pre>'
        )
    file_preview = _files_markup(files[:4], prefix, csrf, checkbox=False)
    body = f"""
  {_flash_html(session)}
  {auth_disabled_banner}
  <pre class="sr-only" id="keys-status">{html.escape(keys["text"])}</pre>
  {stats}
  <div class="grid">
    <section class="card half">
      <h2>📤 رفع ملف</h2>
      <form method="post" action="{prefix}/upload" enctype="multipart/form-data">
        <input type="hidden" name="csrf" value="{csrf}">
        <label class="field">ملف .txt أو .zip
          <input type="file" name="file" accept=".txt,.zip" required>
        </label>
        <label class="check"><input type="checkbox" name="translate" value="1"> ترجمة المحتوى إلى العربية</label>
        <div class="actions"><button class="btn primary block" type="submit">رفع وبدء المعالجة</button></div>
      </form>
    </section>

    <section class="card half">
      <h2>🔗 إضافة روابط مقالات</h2>
      <form method="post" action="{prefix}/urls">
        <input type="hidden" name="csrf" value="{csrf}">
        <label class="field">روابط http(s) مفصولة بفاصلة أو مسافة
          <textarea name="urls" placeholder="https://example.com/article" required></textarea>
        </label>
        <div class="row">
          <label class="check"><input type="checkbox" name="translate" value="1"> ترجمة</label>
          <label class="check"><input type="checkbox" name="priority" value="1"> أولوية عاجلة (now)</label>
        </div>
        <div class="actions"><button class="btn primary block" type="submit">استخراج وإضافة</button></div>
      </form>
    </section>

    <section class="card">
      <div class="section-head"><h2>📋 قائمة الانتظار</h2>
        <div class="row">
          <form method="post" action="{prefix}/clear">
            <input type="hidden" name="csrf" value="{csrf}">
            <button class="btn small" type="submit">مسح المنتظرين</button>
          </form>
          <form method="post" action="{prefix}/zip">
            <input type="hidden" name="csrf" value="{csrf}">
            <button class="btn small" type="submit">🗜️ تجميع MP3</button>
          </form>
          <form method="post" action="{prefix}/clean">
            <input type="hidden" name="csrf" value="{csrf}">
            <button class="btn danger small" type="submit">🧹 تنظيف</button>
          </form>
        </div>
      </div>
      <pre class="sr-only" id="queue-status">{html.escape(queue["text"])}</pre>
      {_queue_panel_html(queue, prefix, csrf)}
    </section>

    <section class="card">
      <div class="section-head"><h2>📁 أحدث الملفات</h2>
        <a class="btn small" href="{prefix}/files">عرض الكل</a></div>
      {file_preview}
    </section>
    {archive_html}
  </div>
"""
    script = f"""<script>
(function () {{
  const queueStatusEl = document.getElementById("queue-status");
  const keysStatusEl = document.getElementById("keys-status");
  const archiveEl = document.getElementById("archive-status");
  const pendingList = document.getElementById("queue-pending-list");
  const pendingEmpty = document.getElementById("queue-pending-empty");
  let wasBusy = {str(bool(queue["busy"])).lower()};
  let lastFiles = {len(files)};
  function esc(value) {{
    const div = document.createElement("div");
    div.textContent = value == null ? "" : String(value);
    return div.innerHTML;
  }}
  function drawQueue(queue) {{
    if (queueStatusEl) queueStatusEl.textContent = queue.text || "";
    const current = queue.current_job;
    const card = document.getElementById("queue-current-card");
    const wrap = card ? card.parentElement : null;
    if (current && wrap) {{
      const prog = current.progress || {{}};
      let cur = document.getElementById("queue-current-card");
      if (!cur || !cur.classList.contains("queue-current")) {{
        wrap.innerHTML = '<div class="queue-current" id="queue-current-card"></div>' +
          '<div id="queue-pending-slot"></div>';
      }}
      cur = document.getElementById("queue-current-card");
      const badges = [];
      if (current.priority) badges.push('<span class="badge warn">أولوية عاجلة</span>');
      if (current.translate) badges.push('<span class="badge info">ترجمة</span>');
      if (current.direct_mp3) badges.push('<span class="badge">MP3 مباشر</span>');
      let waitHtml = "";
      if (queue.wait && queue.wait.reset_text) {{
        waitHtml = '<div class="wait-banner" id="queue-wait-banner">⏸️ لا توجد مفاتيح متاحة حاليًا · التجديد ' +
          esc(queue.wait.reset_text) + ' (متبقي ' + esc(queue.wait.remaining_text || "") + ')</div>';
      }}
      cur.innerHTML = '<div class="queue-title"><div class="queue-file" id="queue-current-name">' +
        esc(current.name) + '</div><div class="row">' + badges.join("") + '</div></div>' +
        '<div class="meta" id="queue-current-meta">' + esc((current.size_text || "") +
        (prog.book ? " · " + prog.book : "")) + '</div>' +
        '<div class="progress-track"><div class="progress-bar" id="queue-progress-bar" style="width:' +
        (Number(prog.percent) || 0) + '%"></div></div>' +
        '<div class="progress-label" id="queue-progress-label">' + esc(prog.label || "بدء المعالجة...") + '</div>' + waitHtml;
    }} else if (wrap) {{
      wrap.innerHTML = '<div class="empty" id="queue-current-card">✅ لا توجد عملية قيد المعالجة حالياً.</div>' +
        '<div id="queue-pending-slot"></div>';
    }}
    const slot = document.getElementById("queue-pending-slot") || wrap;
    if (!slot) return;
    const items = queue.pending_items || [];
    let list = document.getElementById("queue-pending-list");
    if (!list && items.length && wrap) {{
      list = document.createElement("ul");
      list.className = "pending-list";
      list.id = "queue-pending-list";
      wrap.appendChild(list);
    }}
    if (list) {{
      if (!items.length) {{
        list.remove();
      }} else {{
        list.innerHTML = items.map(function (item, i) {{
          let extra = "";
          if (item.priority) extra += '<span class="badge warn">أولوية</span>';
          if (item.translate) extra += '<span class="badge info">ترجمة</span>';
          if (item.size_text && item.size_text !== "0 B") extra += '<span class="meta">' + esc(item.size_text) + '</span>';
          return '<li class="pending-item"><span class="pending-name">' + (i + 1) + '. ' +
            esc(item.name) + '</span><span class="row">' + extra + '</span></li>';
        }}).join("");
      }}
    }}
    let empty = document.getElementById("queue-pending-empty");
    if (!items.length) {{
      if (!empty && wrap) {{
        empty = document.createElement("div");
        empty.className = "empty";
        empty.id = "queue-pending-empty";
        empty.textContent = "📭 لا توجد ملفات في الانتظار.";
        wrap.appendChild(empty);
      }}
    }} else if (empty) {{
      empty.remove();
    }}
  }}
  async function refresh() {{
    try {{
      const res = await fetch("{prefix}/api/status", {{cache: "no-store"}});
      if (!res.ok) return;
      const data = await res.json();
      drawQueue(data.queue || {{}});
      if (keysStatusEl) keysStatusEl.textContent = (data.keys && data.keys.text) || "";
      if (archiveEl && data.archive) archiveEl.textContent = data.archive.text || "لا يوجد رفع نشط حالياً.";
      const busy = !!(data.queue && data.queue.busy);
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
</script>"""
    return _page_shell("لوحة التحكم", prefix, "dashboard", csrf, body, script)


def render_files_page(request, session):
    data = collect_status_data(request)
    prefix = html.escape(request_prefix(request))
    csrf = html.escape(str(session.get("csrf") or ""))
    files = data["files"]
    count_mp3 = sum(1 for f in files if f.get("ext") == "MP3")
    count_zip = sum(1 for f in files if f.get("ext") == "ZIP")
    body = f"""
  {_flash_html(session)}
  <div class="stats">
    <div class="stat"><div class="num">{len(files)}</div><div class="lbl">إجمالي الملفات</div></div>
    <div class="stat"><div class="num">{count_mp3}</div><div class="lbl">ملفات MP3</div></div>
    <div class="stat"><div class="num">{count_zip}</div><div class="lbl">ملفات ZIP</div></div>
    <div class="stat"><div class="num">{"مشغول" if data["queue"]["busy"] else "جاهز"}</div><div class="lbl">حالة المعالجة</div></div>
  </div>
  <section class="card">
    <div class="section-head">
      <h2>📁 الملفات الجاهزة</h2>
      <input class="search-box" id="file-search" type="search" placeholder="ابحث باسم الملف..." data-file-search aria-label="بحث في الملفات">
    </div>
    <form method="post" action="{prefix}/archive/upload" id="archive-form">
      <input type="hidden" name="csrf" value="{csrf}">
      {_files_markup(files, prefix, csrf, checkbox=True)}
      <div class="actions row between">
        <span class="note">اختر ملفات ثم ارفعها إلى Archive.org من إعدادات Archive أو من هنا.</span>
        <div class="row">
          <button class="btn primary" type="submit">☁️ رفع المختار إلى Archive.org</button>
        </div>
      </div>
    </form>
  </section>
"""
    script = """<script>
(function () {
  const input = document.getElementById("file-search");
  if (!input) return;
  input.addEventListener("input", function () {
    const q = input.value.trim().toLowerCase();
    document.querySelectorAll(".file-card.searchable").forEach(function (card) {
      card.hidden = !!q && (card.getAttribute("data-name") || "").indexOf(q) === -1;
    });
  });
})();
</script>"""
    return _page_shell("الملفات", prefix, "files", csrf, body, script)


def render_keys_page(request, session):
    base = _base_dir(request)
    data = collect_status_data(request)
    prefix = html.escape(request_prefix(request))
    csrf = html.escape(str(session.get("csrf") or ""))
    info = data["keys"].get("info")
    busy = data["queue"]["busy"]
    key_cards = []
    if isinstance(info, dict):
        for item in info.get("keys") or []:
            status = item.get("status", "active")
            cls, label = STATUS_BADGES.get(status, ("", status))
            idx = item.get("index")
            fp = item.get("fingerprint") or ""
            disabled = bool(item.get("disabled"))
            until_text = item.get("until_text") or ""
            reason = item.get("reason") or ""
            actions = (
                f'<form method="post" action="{prefix}/keys/reset">'
                f'<input type="hidden" name="csrf" value="{csrf}">'
                f'<input type="hidden" name="index" value="{idx}">'
                '<button class="btn small" type="submit">إعادة تعيين الحالة</button></form>'
                f'<form method="post" action="{prefix}/keys/toggle">'
                f'<input type="hidden" name="csrf" value="{csrf}">'
                f'<input type="hidden" name="index" value="{idx}">'
                '<button class="btn small" type="submit">'
                + ("تفعيل" if disabled else "تعطيل") + "</button></form>"
            )
            key_cards.append(
                '<article class="key-card">'
                f'<div class="key-head"><strong>مفتاح #{idx}</strong>'
                f'<span class="badge {cls}">{html.escape(label)}</span></div>'
                f'<div class="meta">المعرّف: <span class="mono">{html.escape(fp[:8])}</span>'
                f'{(" · " + html.escape(reason)) if reason else ""}</div>'
                '<div class="key-stats">'
                f'<span>طلبات اليوم: {html.escape(str(item.get("requests_today", 0)))}</span>'
                f'<span>توكنز اليوم: {html.escape(str(item.get("tokens_today", 0)))}</span>'
                '</div>'
                + (f'<div class="note">التجديد: {html.escape(until_text)}</div>' if until_text else "")
                + f'<div class="key-actions">{actions}</div></article>'
            )
    key_cards_html = "".join(key_cards)
    summary = (
        f'<div class="stats">'
        f'<div class="stat"><div class="num">{html.escape(str(info.get("total", 0)) if info else "0")}</div><div class="lbl">إجمالي المفاتيح</div></div>'
        f'<div class="stat"><div class="num">{html.escape(str(info.get("active", 0)) if info else "0")}</div><div class="lbl">نشطة</div></div>'
        f'<div class="stat"><div class="num">{html.escape(str(info.get("temporary_unavailable", 0)) if info else "0")}</div><div class="lbl">مؤقتة / معطلة</div></div>'
        f'<div class="stat"><div class="num">{html.escape(str(info.get("invalid_dead", 0)) if info else "0")}</div><div class="lbl">تالفة</div></div>'
        '</div>'
    )
    body = f"""
  {_flash_html(session)}
  {summary}
  <p class="note">{html.escape(data["keys"].get("text") or "")}</p>
  {'<div class="notice">⏳ لا يمكن تعديل المفاتيح أثناء وجود عملية معالجة. انتظر انتهاء العمل الحالي.</div>' if busy else ''}
  <section class="card">
    <div class="section-head"><h2>🔑 حالة المفاتيح</h2>
      <span class="badge">لا تُعرض المفاتيح الخام أبداً</span></div>
    {('<div class="key-grid">' + key_cards_html + '</div>') if key_cards_html else '<div class="empty">⚠️ تعذر قراءة قائمة المفاتيح أو لا توجد مفاتيح.</div>'}
  </section>
  <div class="grid" style="margin-top:16px">
    <section class="card half">
      <h2>➕ إضافة مفاتيح</h2>
      <p class="note">أضف مفتاحاً أو أكثر إلى القائمة الحالية دون حذف المفاتيح الموجودة. اكتب مفتاحاً في كل سطر؛ سيتم تجاهل الفراغات والمكرر تلقائياً.</p>
      <form method="post" action="{prefix}/keys/add">
        <input type="hidden" name="csrf" value="{csrf}">
        <label class="field">المفاتيح الإضافية
          <textarea name="keys" dir="ltr" placeholder="AIza...&#10;AIza..." required {'disabled' if busy else ''}></textarea>
        </label>
        <div class="actions"><button class="btn primary" type="submit" {'disabled' if busy else ''}>إضافة المفاتيح</button></div>
      </form>
    </section>
    <section class="card half">
      <h2>✏️ استبدال قائمة المفاتيح</h2>
      <p class="note">ألصق المفاتيح الجديدة (مفتاح في كل سطر). سيتم استبدال القائمة الحالية بالكامل وحفظ الملف بصلاحيات خاصة. لا تُعرض المفاتيح الحالية هنا.</p>
      <form method="post" action="{prefix}/keys/replace">
        <input type="hidden" name="csrf" value="{csrf}">
        <label class="field">المفاتيح الجديدة
          <textarea name="keys" dir="ltr" placeholder="AIza...&#10;AIza..." required {'disabled' if busy else ''}></textarea>
        </label>
        <div class="actions"><button class="btn primary" type="submit" {'disabled' if busy else ''}>حفظ المفاتيح الجديدة</button></div>
      </form>
    </section>
  </div>
"""
    return _page_shell("المفاتيح", prefix, "keys", csrf, body)


def _load_telegram_file(base):
    cfg = _read_json(os.path.join(base, "telegram.json"), {})
    return cfg if isinstance(cfg, dict) else {}


def render_settings_page(request, session):
    base = _base_dir(request)
    prefix = html.escape(request_prefix(request))
    csrf = html.escape(str(session.get("csrf") or ""))
    archive_cfg = _bot(request).archive_uploader.load_config(base)
    archive_configured = _bot(request).archive_uploader.config_has_credentials(archive_cfg)
    tg_cfg = _load_telegram_file(base)
    tg_token_configured = bool(str(tg_cfg.get("bot_token") or "").strip())
    tg_chat = html.escape(str(tg_cfg.get("chat_id") or ""))
    tg_download = html.escape(str(tg_cfg.get("download_base_url") or ""))
    auth_cfg = load_auth_config(base)
    auth_disabled = auth_is_disabled(auth_cfg)

    def val(name):
        return html.escape(str(archive_cfg.get(name) or ""))

    archive_badge = '<span class="badge ok">مضبوط</span>' if archive_configured else '<span class="badge warn">غير مضبوط</span>'
    tg_badge = '<span class="badge ok">التوكن محفوظ</span>' if tg_token_configured else '<span class="badge warn">التوكن غير محفوظ</span>'
    security_badge = '<span class="badge danger">كلمة المرور معطلة</span>' if auth_disabled else '<span class="badge ok">الحماية مفعّلة</span>'
    current_field = (
        '<label class="field">كلمة المرور الحالية'
        '<input type="password" name="current_password" autocomplete="current-password" required></label>'
        if not auth_disabled else ""
    )
    body = f"""
  {_flash_html(session)}
  <div class="subnav" role="tablist">
    <button class="subtab active" type="button" data-settings-tab="archive">☁️ Archive.org</button>
    <button class="subtab" type="button" data-settings-tab="telegram">🤖 بوت تيليجرام</button>
    <button class="subtab" type="button" data-settings-tab="security">🔒 الأمان</button>
  </div>

  <section class="card settings-panel" data-settings-panel="archive">
    <div class="section-head"><h2>☁️ إعدادات Archive.org</h2>{archive_badge}</div>
    <p class="note">تُحفظ المفاتيح والبيانات في <code>archive_config.json</code> بصلاحيات 600 ولا تظهر مرة أخرى بعد الحفظ.</p>
    <form method="post" action="{prefix}/settings/archive">
      <input type="hidden" name="csrf" value="{csrf}">
      <div class="form-grid">
        <label class="field">Access Key
          <input type="password" name="access_key" autocomplete="off" placeholder="اتركه فارغًا للإبقاء على الحالي">
        </label>
        <label class="field">Secret Key
          <input type="password" name="secret_key" autocomplete="off" placeholder="اتركه فارغًا للإبقاء على الحالي">
        </label>
        <label class="field">المجموعة الافتراضية (collection)
          <input type="text" name="default_collection" value="{val('default_collection')}" dir="ltr">
        </label>
        <label class="field">المنشئ الافتراضي (creator)
          <input type="text" name="default_creator" value="{val('default_creator')}">
        </label>
        <label class="field">اللغة (language)
          <input type="text" name="default_language" value="{val('default_language')}" dir="ltr">
        </label>
        <label class="field">الموضوع (subject)
          <input type="text" name="default_subject" value="{val('default_subject')}">
        </label>
      </div>
      <label class="field">قالب الوصف (description_template)
        <input type="text" name="description_template" value="{val('description_template')}">
      </label>
      <div class="actions"><button class="btn primary" type="submit">حفظ إعدادات Archive.org</button></div>
    </form>
  </section>

  <section class="card settings-panel" data-settings-panel="telegram" hidden>
    <div class="section-head"><h2>🤖 إعدادات بوت تيليجرام</h2>{tg_badge}</div>
    <p class="note">التوكن لا يُعرض أبداً. تغيير التوكن يحتاج إعادة تشغيل البوت من PM2 ليعمل، بينما يُطبق chat_id ورابط التحميل فوراً.</p>
    <form method="post" action="{prefix}/settings/telegram">
      <input type="hidden" name="csrf" value="{csrf}">
      <div class="form-grid">
        <label class="field">Bot Token
          <input type="password" name="bot_token" autocomplete="off" placeholder="اتركه فارغًا للإبقاء على التوكن الحالي">
        </label>
        <label class="field">Chat ID
          <input type="text" name="chat_id" value="{tg_chat}" dir="ltr">
        </label>
      </div>
      <label class="field">رابط التحميل الأساسي (download_base_url)
        <input type="text" name="download_base_url" value="{tg_download}" dir="ltr" placeholder="https://example.com/downloads">
      </label>
      <div class="actions"><button class="btn primary" type="submit">حفظ إعدادات تيليجرام</button></div>
    </form>
  </section>

  <section class="card settings-panel" data-settings-panel="security" hidden>
    <div class="section-head"><h2>🔒 إعدادات الأمان</h2>{security_badge}</div>
    <p class="note">تُحفظ كلمة المرور كبصمة PBKDF2 مع ملح عشوائي في <code>web_auth.json</code> ولا تُخزن كنص صريح.</p>
    <form method="post" action="{prefix}/settings/security/password">
      <input type="hidden" name="csrf" value="{csrf}">
      {current_field}
      <div class="form-grid">
        <label class="field">كلمة المرور الجديدة
          <input type="password" name="new_password" autocomplete="new-password" minlength="8" required></label>
        <label class="field">تأكيد كلمة المرور الجديدة
          <input type="password" name="confirm_password" autocomplete="new-password" minlength="8" required></label>
      </div>
      <div class="actions"><button class="btn primary" type="submit">تغيير كلمة المرور</button></div>
    </form>
    <div class="divider"></div>
    <h3>تعطيل كلمة المرور</h3>
    <p class="note">عند التعطيل يمكن فتح الواجهة بدون تسجيل دخول. يمكنك تفعيلها مجدداً بتعيين كلمة مرور جديدة من نفس الصفحة.</p>
    {'<form method="post" action="' + prefix + '/settings/security/disable"><input type="hidden" name="csrf" value="' + csrf + '"><label class="field">كلمة المرور الحالية<input type="password" name="current_password" autocomplete="current-password" required></label><button class="btn danger" type="submit">تعطيل كلمة المرور</button></form>' if not auth_disabled else '<div class="empty">كلمة المرور معطلة حالياً.</div>'}
  </section>
"""
    script = """<script>
(function () {
  const tabs = Array.from(document.querySelectorAll("[data-settings-tab]"));
  const panels = Array.from(document.querySelectorAll("[data-settings-panel]"));
  function show(name) {
    tabs.forEach(function (tab) { tab.classList.toggle("active", tab.getAttribute("data-settings-tab") === name); });
    panels.forEach(function (panel) { panel.hidden = panel.getAttribute("data-settings-panel") !== name; });
  }
  tabs.forEach(function (tab) {
    tab.addEventListener("click", function () { show(tab.getAttribute("data-settings-tab")); });
  });
  if (window.location.hash) {
    const wanted = window.location.hash.slice(1);
    if (["archive", "telegram", "security"].indexOf(wanted) !== -1) show(wanted);
  }
})();
</script>"""
    return _page_shell("الإعدادات", prefix, "settings", csrf, body, script)


def _save_archive_settings(request, data, session, base):
    bot_module = _bot(request)
    uploader = bot_module.archive_uploader
    cfg = uploader.load_config(base)
    access = str(data.get("access_key") or "").strip()
    secret = str(data.get("secret_key") or "").strip()
    if bool(access) != bool(secret):
        _add_flash(session, "⚠️ أدخل access_key وsecret_key معاً أو اتركهما فارغين.", "err")
        return False
    if access and secret:
        cfg["access_key"] = access
        cfg["secret_key"] = secret
    for field in (
        "default_collection", "default_creator", "default_language",
        "default_subject", "description_template",
    ):
        if field in data:
            cfg[field] = str(data.get(field) or "").strip()
    try:
        uploader.save_config(cfg, base_dir=base)
    except Exception as exc:
        print(f"Archive settings save failed: {type(exc).__name__}")
        _add_flash(session, "❌ تعذر حفظ إعدادات Archive.org.", "err")
        return False
    return True


async def handle_files_page(request):
    session = require_auth(request)
    return web.Response(text=render_files_page(request, session), content_type="text/html")


async def handle_keys_page(request):
    session = require_auth(request)
    return web.Response(text=render_keys_page(request, session), content_type="text/html")


async def handle_settings_page(request):
    session = require_auth(request)
    return web.Response(text=render_settings_page(request, session), content_type="text/html")


async def handle_settings_archive(request):
    session = require_auth(request)
    data = await require_csrf(request, session)
    if _save_archive_settings(request, data, session, _base_dir(request)):
        _add_flash(session, "✅ تم حفظ إعدادات Archive.org.", "ok")
    raise web.HTTPSeeOther(public_url(request, "/settings#archive"))


async def handle_settings_telegram(request):
    session = require_auth(request)
    data = await require_csrf(request, session)
    bot_module = _bot(request)
    base = _base_dir(request)
    path = os.path.join(base, "telegram.json")
    cfg = _load_telegram_file(base)
    token = str(data.get("bot_token") or "").strip()
    if token:
        cfg["bot_token"] = token
    if "chat_id" in data:
        cfg["chat_id"] = str(data.get("chat_id") or "").strip()
    if "download_base_url" in data:
        cfg["download_base_url"] = str(data.get("download_base_url") or "").strip()
    try:
        _atomic_json(path, cfg, mode=0o600)
    except Exception as exc:
        print(f"Telegram settings save failed: {type(exc).__name__}")
        _add_flash(session, "❌ تعذر حفظ إعدادات تيليجرام.", "err")
        raise web.HTTPSeeOther(public_url(request, "/settings#telegram"))
    try:
        bot_module.ALLOWED_CHAT_ID = str(cfg.get("chat_id") or "")
        bot_module.DOWNLOAD_BASE_URL = str(cfg.get("download_base_url") or "")
    except Exception:
        pass
    _add_flash(session, "✅ تم حفظ إعدادات تيليجرام. تغيير التوكن يحتاج إعادة تشغيل البوت.", "ok")
    raise web.HTTPSeeOther(public_url(request, "/settings#telegram"))


async def handle_settings_security_password(request):
    session = require_auth(request)
    data = await require_csrf(request, session)
    base = _base_dir(request)
    config = load_auth_config(base)
    if config is None:
        raise web.HTTPSeeOther(public_url(request, "/setup"))
    disabled = auth_is_disabled(config)
    if not disabled:
        current = str(data.get("current_password") or "")
        if not verify_password(current, config):
            _add_flash(session, "⚠️ كلمة المرور الحالية غير صحيحة.", "err")
            raise web.HTTPSeeOther(public_url(request, "/settings#security"))
    new = str(data.get("new_password") or "")
    confirm = str(data.get("confirm_password") or "")
    if len(new) < MIN_PASSWORD_LENGTH:
        _add_flash(session, f"⚠️ كلمة المرور الجديدة يجب أن تكون {MIN_PASSWORD_LENGTH} أحرف على الأقل.", "err")
    elif len(new) > 256:
        _add_flash(session, "⚠️ كلمة المرور طويلة جداً.", "err")
    elif new != confirm:
        _add_flash(session, "⚠️ كلمتا المرور الجديدتان غير متطابقتين.", "err")
    else:
        save_auth_config(new, base)
        sessions = _get_sessions(request.app)
        if disabled:
            sessions.clear()
            raise web.HTTPSeeOther(public_url(request, "/login"))
        current_token = session.get("token")
        for token in list(sessions):
            if token != current_token:
                sessions.pop(token, None)
        _add_flash(session, "✅ تم تحديث كلمة المرور.", "ok")
    raise web.HTTPSeeOther(public_url(request, "/settings#security"))


async def handle_settings_security_disable(request):
    session = require_auth(request)
    data = await require_csrf(request, session)
    base = _base_dir(request)
    config = load_auth_config(base)
    if config is None:
        raise web.HTTPSeeOther(public_url(request, "/setup"))
    if auth_is_disabled(config):
        _add_flash(session, "كلمة المرور معطلة بالفعل.")
        raise web.HTTPSeeOther(public_url(request, "/settings#security"))
    if not verify_password(str(data.get("current_password") or ""), config):
        _add_flash(session, "⚠️ كلمة المرور الحالية غير صحيحة.", "err")
        raise web.HTTPSeeOther(public_url(request, "/settings#security"))
    save_auth_disabled(base)
    sessions = _get_sessions(request.app)
    current_token = session.get("token")
    for token in list(sessions):
        if token != current_token:
            sessions.pop(token, None)
    _add_flash(session, "✅ تم تعطيل كلمة المرور. يمكنك فتح الواجهة بدون تسجيل دخول.", "ok")
    raise web.HTTPSeeOther(public_url(request, "/settings#security"))


def _api_keys_file(base):
    return os.path.join(base, "api_keys.json")


def _load_api_keys_list(base):
    data = _read_json(_api_keys_file(base), [])
    keys = data.get("api_keys", []) if isinstance(data, dict) else data
    if not isinstance(keys, list):
        return []
    return [str(k).strip() for k in keys if isinstance(k, str) and k.strip()]


def _db_file(base):
    return os.path.join(base, "db.json")


def _load_db_file(base):
    data = _read_json(_db_file(base), {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault("settings", {})
    data.setdefault("state", {})
    data.setdefault("keys", {})
    return data


def _keys_busy(request):
    bot_module = _bot(request)
    try:
        return bool(bot_module.is_bot_busy())
    except Exception:
        return False


async def handle_keys_reset(request):
    session = require_auth(request)
    data = await require_csrf(request, session)
    base = _base_dir(request)
    if _keys_busy(request):
        _add_flash(session, "⏳ لا يمكن تعديل المفاتيح أثناء وجود عملية معالجة.", "err")
        raise web.HTTPSeeOther(public_url(request, "/keys"))
    keys = _load_api_keys_list(base)
    try:
        index = int(str(data.get("index") or "0"))
    except ValueError:
        index = 0
    if index < 1 or index > len(keys):
        _add_flash(session, "⚠️ رقم المفتاح غير صالح.", "err")
        raise web.HTTPSeeOther(public_url(request, "/keys"))
    fingerprint = hashlib.sha256(keys[index - 1].encode("utf-8")).hexdigest()[:16]
    db = _load_db_file(base)
    rec = db["keys"].setdefault(fingerprint, {})
    rec["invalid"] = False
    rec["exhausted"] = False
    rec["exhausted_date"] = ""
    rec["exhausted_until"] = 0
    rec["cooldown_until"] = 0
    rec["rate_limit_count"] = 0
    _atomic_json(_db_file(base), db)
    _add_flash(session, f"✅ تمت إعادة تعيين حالة المفتاح #{index}.", "ok")
    raise web.HTTPSeeOther(public_url(request, "/keys"))


async def handle_keys_toggle(request):
    session = require_auth(request)
    data = await require_csrf(request, session)
    base = _base_dir(request)
    if _keys_busy(request):
        _add_flash(session, "⏳ لا يمكن تعديل المفاتيح أثناء وجود عملية معالجة.", "err")
        raise web.HTTPSeeOther(public_url(request, "/keys"))
    keys = _load_api_keys_list(base)
    try:
        index = int(str(data.get("index") or "0"))
    except ValueError:
        index = 0
    if index < 1 or index > len(keys):
        _add_flash(session, "⚠️ رقم المفتاح غير صالح.", "err")
        raise web.HTTPSeeOther(public_url(request, "/keys"))
    fingerprint = hashlib.sha256(keys[index - 1].encode("utf-8")).hexdigest()[:16]
    db = _load_db_file(base)
    disabled = db["settings"].setdefault("disabled_key_fingerprints", [])
    if not isinstance(disabled, list):
        disabled = []
        db["settings"]["disabled_key_fingerprints"] = disabled
    if fingerprint in disabled:
        disabled.remove(fingerprint)
        msg = f"✅ تم تفعيل المفتاح #{index}."
    else:
        disabled.append(fingerprint)
        msg = f"✅ تم تعطيل المفتاح #{index}."
    _atomic_json(_db_file(base), db)
    _add_flash(session, msg, "ok")
    raise web.HTTPSeeOther(public_url(request, "/keys"))


async def handle_keys_add(request):
    session = require_auth(request)
    data = await require_csrf(request, session)
    base = _base_dir(request)
    if _keys_busy(request):
        _add_flash(session, "⏳ لا يمكن تعديل المفاتيح أثناء وجود عملية معالجة.", "err")
        raise web.HTTPSeeOther(public_url(request, "/keys"))
    raw = str(data.get("keys") or "")
    incoming = [token for token in re.split(r"[\s,]+", raw.strip()) if token]
    if not incoming:
        _add_flash(session, "⚠️ أدخل مفتاحاً واحداً على الأقل.", "err")
        raise web.HTTPSeeOther(public_url(request, "/keys"))
    if any(len(token) > 4096 for token in incoming):
        _add_flash(session, "⚠️ أحد المفاتيح طويل جداً.", "err")
        raise web.HTTPSeeOther(public_url(request, "/keys"))
    existing = _load_api_keys_list(base)
    seen = set(existing)
    added = []
    for key in incoming:
        if key not in seen:
            seen.add(key)
            added.append(key)
    if not added:
        _add_flash(session, "⚠️ كل المفاتيح المدخلة موجودة بالفعل في القائمة.", "err")
        raise web.HTTPSeeOther(public_url(request, "/keys"))
    if len(existing) + len(added) > 500:
        _add_flash(session, "⚠️ عدد المفاتيح كبير جداً.", "err")
        raise web.HTTPSeeOther(public_url(request, "/keys"))
    path = _api_keys_file(base)
    payload = _read_json(path, {})
    if not isinstance(payload, dict):
        payload = {}
    payload["api_keys"] = existing + added
    try:
        _atomic_json(path, payload, mode=0o600)
    except Exception as exc:
        print(f"API keys add failed: {type(exc).__name__}")
        _add_flash(session, "❌ تعذر حفظ المفاتيح.", "err")
        raise web.HTTPSeeOther(public_url(request, "/keys"))
    _add_flash(session, f"✅ تمت إضافة {len(added)} مفتاح دون حذف المفاتيح الحالية.", "ok")
    raise web.HTTPSeeOther(public_url(request, "/keys"))


async def handle_keys_replace(request):
    session = require_auth(request)
    data = await require_csrf(request, session)
    base = _base_dir(request)
    if _keys_busy(request):
        _add_flash(session, "⏳ لا يمكن تعديل المفاتيح أثناء وجود عملية معالجة.", "err")
        raise web.HTTPSeeOther(public_url(request, "/keys"))
    raw = str(data.get("keys") or "")
    keys = [token for token in re.split(r"[\s,]+", raw.strip()) if token]
    if not keys:
        _add_flash(session, "⚠️ أدخل مفتاحاً واحداً على الأقل.", "err")
        raise web.HTTPSeeOther(public_url(request, "/keys"))
    if len(keys) > 500:
        _add_flash(session, "⚠️ عدد المفاتيح كبير جداً.", "err")
        raise web.HTTPSeeOther(public_url(request, "/keys"))
    try:
        _atomic_json(_api_keys_file(base), {"api_keys": keys}, mode=0o600)
    except Exception as exc:
        print(f"API keys save failed: {type(exc).__name__}")
        _add_flash(session, "❌ تعذر حفظ المفاتيح.", "err")
        raise web.HTTPSeeOther(public_url(request, "/keys"))
    _add_flash(session, f"✅ تم حفظ {len(keys)} مفتاح. لن تظهر المفاتيح مرة أخرى في الواجهة.", "ok")
    raise web.HTTPSeeOther(public_url(request, "/keys"))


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
    app.router.add_get("/files", handle_files_page)
    app.router.add_get("/keys", handle_keys_page)
    app.router.add_get("/settings", handle_settings_page)
    app.router.add_post("/settings/archive", handle_settings_archive)
    app.router.add_post("/settings/telegram", handle_settings_telegram)
    app.router.add_post("/settings/security/password", handle_settings_security_password)
    app.router.add_post("/settings/security/disable", handle_settings_security_disable)
    app.router.add_post("/keys/reset", handle_keys_reset)
    app.router.add_post("/keys/toggle", handle_keys_toggle)
    app.router.add_post("/keys/add", handle_keys_add)
    app.router.add_post("/keys/replace", handle_keys_replace)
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
