"""
admin_panel.py — Admin panel web UI and API handlers.

Extracted from main.py to keep the main bot file manageable.
All admin config, HTML generators, HTTP handlers, and server lifecycle live here.

Usage from main.py:
    import admin_panel
    admin_panel.init(bot=bot, ...)
    await admin_panel.start_admin_api()
    await admin_panel.stop_admin_api()
"""

import os
import json
import secrets
import shutil
import asyncio
import hashlib
import time as _time
import discord
from datetime import datetime, timezone

# ── Security Fix: bcrypt for password hashing ──
# Passwords in .env.admin can be stored as bcrypt hashes ($2b$...)
# for secure credential storage. Plaintext fallback is supported
# during migration but will print a warning.
try:
    import bcrypt
    BCRYPT_AVAILABLE = True
except ImportError:
    bcrypt = None
    BCRYPT_AVAILABLE = False
    print("⚠️  bcrypt not installed — password hashing disabled. Run: pip install bcrypt")

try:
    from aiohttp import web
    AIOHTTP_AVAILABLE = True
except Exception:
    web = None
    AIOHTTP_AVAILABLE = False


# ─────────────────────────────────────────────
# Admin configuration (from environment)
# ─────────────────────────────────────────────

def _safe_int_env(name, default):
    raw = os.getenv(name, str(default))
    try:
        return int(raw)
    except Exception:
        return default

BOT_ADMIN_API_ENABLED = os.getenv("BOT_ADMIN_API_ENABLED", "1").strip().lower() in {"1", "true", "yes", "on"}
BOT_ADMIN_HOST = os.getenv("BOT_ADMIN_HOST", "0.0.0.0")
BOT_ADMIN_PORT = _safe_int_env("BOT_ADMIN_PORT", 8081)
BOT_ADMIN_BASE_PATH = os.getenv("BOT_ADMIN_BASE_PATH", "/admin/bot").strip() or "/admin/bot"
BOT_ADMIN_TOKEN = os.getenv("BOT_ADMIN_TOKEN", "").strip()
BOT_ADMIN_LOGIN_ENABLED = os.getenv("BOT_ADMIN_LOGIN_ENABLED", "1").strip().lower() in {"1", "true", "yes", "on"}

# ── Multi-user credentials from .env.admin ──
# Format per line: username:password_or_hash  OR  username:password_or_hash:role
# Passwords can be plaintext or bcrypt hashes (starting with $2b$).
# Use hash_passwords.py to convert plaintext → bcrypt hashes.
# Valid roles: admin (default), moderator
# Moderators can only access: Overview, Members, Discord Post
MODERATOR_ALLOWED_SECTIONS = {"overview", "members-section", "posts-section"}

def _load_admin_credentials():
    """Load credentials from .env.admin (username:password_or_hash[:role] per line).

    Security Fix #1: Supports bcrypt-hashed passwords ($2b$...).
    Security Fix #13: Removed hardcoded fallback credentials.
    """
    creds = []
    has_plaintext = False
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env.admin")
    if os.path.exists(env_path):
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if ":" in line:
                        # Handle bcrypt hashes which contain $ and :
                        # Format: username:$2b$12$hash...:role  OR  username:plaintext:role
                        parts = line.split(":", 1)  # split on first : only
                        user = parts[0].strip()
                        rest = parts[1] if len(parts) > 1 else ""
                        # Detect bcrypt hash (starts with $2b$ or $2a$)
                        if rest.startswith("$2b$") or rest.startswith("$2a$"):
                            # bcrypt hash — may have :role at the end after the 60-char hash
                            if len(rest) >= 60 and ":" in rest[59:]:
                                passwd = rest[:60]
                                role = rest[61:].strip().lower()
                            else:
                                passwd = rest.strip()
                                role = "admin"
                        else:
                            # Plaintext password:role format
                            subparts = rest.rsplit(":", 1)
                            passwd = subparts[0].strip()
                            role = subparts[1].strip().lower() if len(subparts) > 1 else "admin"
                            if passwd and not passwd.startswith("$2b$"):
                                has_plaintext = True
                        if role not in ("admin", "moderator"):
                            role = "admin"
                        if user:
                            creds.append((user, passwd, role))
        except Exception as e:
            print(f"⚠️ Failed to load .env.admin: {e}")
    # Security Fix #13: No hardcoded fallback credentials.
    # If .env.admin is missing, fall back to env vars WITHOUT default values.
    if not creds:
        fallback_user = os.getenv("BOT_ADMIN_USERNAME", "").strip()
        fallback_pass = os.getenv("BOT_ADMIN_PASSWORD", "").strip()
        if fallback_user and fallback_pass:
            creds.append((fallback_user, fallback_pass, "admin"))
        else:
            print("⚠️  No admin credentials found! Create .env.admin or set BOT_ADMIN_USERNAME/BOT_ADMIN_PASSWORD.")
    if has_plaintext:
        print("⚠️  WARNING: Plaintext passwords detected in .env.admin!")
        print("   Run: python3 hash_passwords.py   to convert them to bcrypt hashes.")
    return creds

ADMIN_CREDENTIALS = _load_admin_credentials()
BOT_ADMIN_SESSION_COOKIE = os.getenv("BOT_ADMIN_SESSION_COOKIE", "idate_bot_admin_session").strip() or "idate_bot_admin_session"
BOT_ADMIN_SESSION_TTL_SECONDS = _safe_int_env("BOT_ADMIN_SESSION_TTL_SECONDS", 43200)
BOT_FILE_EDIT_ENABLED = os.getenv("BOT_FILE_EDIT_ENABLED", "1").strip().lower() in {"1", "true", "yes", "on"}
BOT_SOURCE_FILE = os.getenv("BOT_SOURCE_FILE", os.path.abspath(__file__))
BOT_LOG_OUT_FILE = os.getenv("BOT_LOG_OUT_FILE", "/root/.pm2/logs/discord-bot-out.log")
BOT_LOG_ERROR_FILE = os.getenv("BOT_LOG_ERROR_FILE", "/root/.pm2/logs/discord-bot-error.log")
BOT_LOG_MAX_BYTES = _safe_int_env("BOT_LOG_MAX_BYTES", 262144)
if not BOT_ADMIN_BASE_PATH.startswith("/"):
    BOT_ADMIN_BASE_PATH = "/" + BOT_ADMIN_BASE_PATH
BOT_ADMIN_BASE_PATH = BOT_ADMIN_BASE_PATH.rstrip("/") or "/admin/bot"
ADMIN_LOGIN_SESSIONS = {}
ADMIN_API_STARTED = False

# ── Security Fix #7: Configurable secure cookie flag ──
# Set to "0" or "false" only if running behind a non-HTTPS reverse proxy for local dev.
BOT_ADMIN_SECURE_COOKIE = os.getenv("BOT_ADMIN_SECURE_COOKIE", "1").strip().lower() in {"1", "true", "yes", "on"}

# ── Security Fix #6: Login rate limiting ──
# Track failed login attempts per IP to prevent brute force.
# Format: {ip: [timestamp1, timestamp2, ...]}
_LOGIN_ATTEMPT_WINDOW = 60       # seconds
_LOGIN_MAX_ATTEMPTS = 5          # max failed attempts per window
_login_attempts = {}             # {ip: [timestamps]}

# ── Anonymous submission config ──
ANON_SUBMIT_CHANNEL_ID = 1475449667570372729
# Security Fix #8: Increased cooldown from 10s → 60s to reduce spam potential.
ANON_SUBMIT_COOLDOWN = 60  # seconds between submissions per IP
# Security Fix #8: Global hourly submission cap across all IPs.
ANON_SUBMIT_HOURLY_CAP = 20
_anon_submit_last = {}       # {ip: timestamp}
_anon_submit_global = []     # [timestamp, ...] for global hourly cap
ADMIN_API_RUNNER = None

# Channels allowed for posting from the admin panel.
DISCORD_POST_CHANNEL_IDS = [
    1441707411907018802,
    1444544243774259293,
    1453673576292159592,
    1453647525927059638,
    1460594664389476372,
    1440892844125585469,
]


# ─────────────────────────────────────────────
# Dependency injection — set via init()
# ─────────────────────────────────────────────

_bot = None
_get_voice_tracking = None
_get_bot_start_time = None
_get_config = None
_set_config = None
_default_config = None
_config_file = None
_save_json_fn = None
_persist_fn = None
_schedule_shutdown_fn = None
_get_shutdown_flags = None
_get_last_seen = None
_mod_log_file = None
_tickets_dir = None


def init(*, bot, get_voice_tracking, get_bot_start_time,
         get_config, set_config, default_config,
         config_file, save_json_fn, persist_fn, schedule_shutdown_fn,
         get_shutdown_flags, get_last_seen=None, mod_log_file=None, tickets_dir=None):
    """
    Inject references from main.py so admin_panel can access bot state
    without circular imports.
    """
    global _bot, _get_voice_tracking, _get_bot_start_time
    global _get_config, _set_config, _default_config
    global _config_file, _save_json_fn, _persist_fn, _schedule_shutdown_fn
    global _get_shutdown_flags, _get_last_seen, _mod_log_file, _tickets_dir

    _bot = bot
    _get_voice_tracking = get_voice_tracking
    _get_bot_start_time = get_bot_start_time
    _get_config = get_config
    _set_config = set_config
    _default_config = default_config
    _config_file = config_file
    _save_json_fn = save_json_fn
    _persist_fn = persist_fn
    _schedule_shutdown_fn = schedule_shutdown_fn
    _get_shutdown_flags = get_shutdown_flags
    _get_last_seen = get_last_seen or (lambda: {})
    _mod_log_file = mod_log_file
    _tickets_dir = tickets_dir


# ─────────────────────────────────────────────
# Utility functions
# ─────────────────────────────────────────────




def _tail_text_file(path, line_count=120, max_bytes=262144):
    """Return tail lines from a text file with bounded byte reads."""
    line_count = max(1, min(int(line_count), 2000))
    max_bytes = max(4096, int(max_bytes))
    info = {
        "path": path,
        "exists": os.path.exists(path),
        "size_bytes": 0,
        "line_count": 0,
        "truncated": False,
        "lines": [],
    }
    if not info["exists"]:
        return info

    try:
        size = os.path.getsize(path)
        info["size_bytes"] = size
        start = max(0, size - max_bytes)
        with open(path, "rb") as f:
            if start > 0:
                f.seek(start)
            raw = f.read()

        text = raw.decode("utf-8", errors="replace")
        if start > 0:
            # Drop possible partial first line after seeking into the file.
            first_nl = text.find("\n")
            if first_nl != -1:
                text = text[first_nl + 1:]
            info["truncated"] = True

        lines = text.splitlines()
        info["lines"] = lines[-line_count:]
        info["line_count"] = len(info["lines"])
    except Exception as e:
        info["error"] = str(e)

    return info





def _admin_token_is_valid(request):
    """Check if request token matches BOT_ADMIN_TOKEN (header or bearer auth)."""
    if not BOT_ADMIN_TOKEN:
        return False

    token_header = request.headers.get("X-Admin-Token", "").strip()
    auth_header = request.headers.get("Authorization", "").strip()
    bearer_token = ""
    if auth_header.lower().startswith("bearer "):
        bearer_token = auth_header[7:].strip()

    return (
        secrets.compare_digest(token_header, BOT_ADMIN_TOKEN)
        or secrets.compare_digest(bearer_token, BOT_ADMIN_TOKEN)
    )


def _admin_login_credentials_valid(username, password):
    """Validate admin username/password against all credentials in .env.admin.
    Returns the role string ('admin' or 'moderator') on success, or None on failure.

    Security Fix #1: Supports bcrypt-hashed passwords for secure storage.
    If the stored password starts with $2b$ or $2a$, bcrypt.checkpw() is used.
    Otherwise falls back to constant-time string comparison (for migration).
    """
    provided_user = (username or "").strip()
    provided_pass = (password or "").encode("utf-8")
    for expected_user, expected_pass, role in ADMIN_CREDENTIALS:
        if not secrets.compare_digest(provided_user, expected_user):
            continue
        # Check if stored password is a bcrypt hash
        if expected_pass.startswith("$2b$") or expected_pass.startswith("$2a$"):
            if BCRYPT_AVAILABLE:
                try:
                    if bcrypt.checkpw(provided_pass, expected_pass.encode("utf-8")):
                        return role
                except Exception:
                    pass
            continue
        # Plaintext comparison (migration period — will warn at startup)
        if secrets.compare_digest(provided_pass.decode("utf-8"), expected_pass):
            return role
    return None


def _admin_login_rate_limited(ip):
    """Check if an IP has exceeded the login attempt rate limit.

    Security Fix #6: Prevents brute-force attacks by limiting login attempts
    to _LOGIN_MAX_ATTEMPTS per _LOGIN_ATTEMPT_WINDOW seconds per IP.
    Returns True if the IP should be blocked, False if allowed.
    """
    now = _time.time()
    attempts = _login_attempts.get(ip, [])
    # Prune old attempts outside the window
    attempts = [t for t in attempts if now - t < _LOGIN_ATTEMPT_WINDOW]
    _login_attempts[ip] = attempts
    return len(attempts) >= _LOGIN_MAX_ATTEMPTS


def _admin_record_login_attempt(ip):
    """Record a failed login attempt for rate limiting."""
    now = _time.time()
    attempts = _login_attempts.get(ip, [])
    attempts = [t for t in attempts if now - t < _LOGIN_ATTEMPT_WINDOW]
    attempts.append(now)
    _login_attempts[ip] = attempts


def _admin_cleanup_sessions():
    # Security Fix #12: Use timezone-aware datetime instead of deprecated utcnow()
    now_ts = datetime.now(timezone.utc).timestamp()
    expired = [sid for sid, info in ADMIN_LOGIN_SESSIONS.items()
               if (info if isinstance(info, (int, float)) else info.get("expiry", 0)) <= now_ts]
    for sid in expired:
        ADMIN_LOGIN_SESSIONS.pop(sid, None)


def _admin_session_is_valid(request):
    if not BOT_ADMIN_LOGIN_ENABLED:
        return False
    _admin_cleanup_sessions()
    sid = request.cookies.get(BOT_ADMIN_SESSION_COOKIE, "")
    if not sid:
        return False
    info = ADMIN_LOGIN_SESSIONS.get(sid)
    if not info:
        return False
    expiry = info if isinstance(info, (int, float)) else info.get("expiry", 0)
    if expiry <= datetime.now(timezone.utc).timestamp():
        ADMIN_LOGIN_SESSIONS.pop(sid, None)
        return False
    return True


def _admin_get_session_username(request):
    """Return the username for the current session, or None."""
    sid = request.cookies.get(BOT_ADMIN_SESSION_COOKIE, "")
    if not sid:
        return None
    info = ADMIN_LOGIN_SESSIONS.get(sid)
    if not info:
        return None
    if isinstance(info, dict):
        return info.get("username")
    return None


def _admin_get_session_role(request):
    """Return the role ('admin' or 'moderator') for the current session."""
    sid = request.cookies.get(BOT_ADMIN_SESSION_COOKIE, "")
    if not sid:
        return "admin"
    info = ADMIN_LOGIN_SESSIONS.get(sid)
    if not info or not isinstance(info, dict):
        return "admin"
    return info.get("role", "admin")


def _admin_create_session(response, username="", role="admin"):
    """Create a new admin session with CSRF token.

    Security Fix #4: Each session gets a unique CSRF token.
    Security Fix #7: Cookie secure flag is configurable via BOT_ADMIN_SECURE_COOKIE.
    Security Fix #12: Uses timezone-aware datetime.
    """
    if not BOT_ADMIN_LOGIN_ENABLED:
        return None
    _admin_cleanup_sessions()
    sid = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    expiry = datetime.now(timezone.utc).timestamp() + max(300, BOT_ADMIN_SESSION_TTL_SECONDS)
    ADMIN_LOGIN_SESSIONS[sid] = {
        "expiry": expiry,
        "username": username,
        "role": role,
        "csrf_token": csrf_token,
    }
    response.set_cookie(
        BOT_ADMIN_SESSION_COOKIE,
        sid,
        max_age=max(300, BOT_ADMIN_SESSION_TTL_SECONDS),
        httponly=True,
        secure=BOT_ADMIN_SECURE_COOKIE,  # Security Fix #7
        samesite="Strict",
        path=BOT_ADMIN_BASE_PATH,
    )
    return csrf_token


def _admin_clear_session(response, request=None):
    if request is not None:
        sid = request.cookies.get(BOT_ADMIN_SESSION_COOKIE, "")
        if sid:
            ADMIN_LOGIN_SESSIONS.pop(sid, None)
    response.del_cookie(BOT_ADMIN_SESSION_COOKIE, path=BOT_ADMIN_BASE_PATH)


def _admin_request_is_authorized(request):
    if _admin_token_is_valid(request):
        return True
    return _admin_session_is_valid(request)


def _admin_api_unauthorized():
    return web.json_response({"ok": False, "error": "unauthorized"}, status=401)


def _admin_moderator_guard(request):
    """Return a 403 response if the user is a moderator (admin-only endpoint), or None if allowed."""
    role = _admin_get_session_role(request)
    if role == "moderator":
        return web.json_response({"ok": False, "error": "forbidden: admin only"}, status=403)
    return None


def _admin_get_csrf_token(request):
    """Return the CSRF token for the current session.

    Security Fix #4: CSRF tokens are generated per-session and must be
    included in all state-changing (POST) requests via X-CSRF-Token header.
    """
    sid = request.cookies.get(BOT_ADMIN_SESSION_COOKIE, "")
    if not sid:
        return None
    info = ADMIN_LOGIN_SESSIONS.get(sid)
    if not info or not isinstance(info, dict):
        return None
    return info.get("csrf_token")


def _admin_validate_csrf(request):
    """Validate the CSRF token on a POST request.

    Security Fix #4: Returns a 403 response if the token is missing or invalid.
    Token-authenticated requests (via X-Admin-Token header) skip CSRF checks
    since they are already protected by a secret bearer token.
    Returns None if valid, or a web.Response if invalid.
    """
    # Skip CSRF check for token-based auth (API clients)
    if _admin_token_is_valid(request):
        return None
    expected = _admin_get_csrf_token(request)
    if not expected:
        return web.json_response({"ok": False, "error": "session expired"}, status=403)
    provided = request.headers.get("X-CSRF-Token", "").strip()
    if not provided or not secrets.compare_digest(provided, expected):
        return web.json_response({"ok": False, "error": "CSRF token invalid"}, status=403)
    return None


def _safe_error_msg(exc):
    """Sanitize exception messages before sending to clients.

    Security Fix #11: Strips file paths and internal details from error
    messages to prevent information disclosure.
    """
    msg = str(exc)
    # Redact absolute file paths
    import re
    msg = re.sub(r'(/[\w./-]+)', '[path-redacted]', msg)
    # Truncate overly long messages
    if len(msg) > 200:
        msg = msg[:200] + "..."
    return msg


def _admin_api_json_response(payload):
    payload.setdefault("ok", True)
    # Security Fix #12: Use timezone-aware datetime
    payload.setdefault("timestamp", datetime.now(timezone.utc).isoformat())
    return web.json_response(payload)


# ─────────────────────────────────────────────
# HTML generators
# ─────────────────────────────────────────────

def _admin_login_html(error_text=""):
    base = BOT_ADMIN_BASE_PATH
    error_block = ""
    if error_text:
        safe_error = str(error_text).replace("<", "&lt;").replace(">", "&gt;")
        error_block = f'''<div class="error-banner">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/></svg>
          <span>{safe_error}</span>
        </div>'''
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>iDate Bot &mdash; Admin Login</title>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet" />
  <style>
    *,*::before,*::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: 'Inter', system-ui, -apple-system, sans-serif;
      min-height: 100vh;
      display: grid;
      place-items: center;
      background: #070b14;
      color: #e2e8f0;
      overflow: hidden;
    }}
    /* ── animated gradient bg ── */
    .bg {{
      position: fixed; inset: 0; z-index: 0;
      background: linear-gradient(135deg, #0c1222 0%, #0a0f1f 40%, #101829 70%, #0c1222 100%);
    }}
    .orb {{
      position: absolute; border-radius: 50%; filter: blur(80px); opacity: .35;
      animation: drift 18s ease-in-out infinite alternate;
    }}
    .orb-1 {{ width: 420px; height: 420px; background: #6366f1; top: -10%; left: -5%; animation-delay: 0s; }}
    .orb-2 {{ width: 360px; height: 360px; background: #8b5cf6; bottom: -15%; right: -8%; animation-delay: -6s; }}
    .orb-3 {{ width: 280px; height: 280px; background: #3b82f6; top: 50%; left: 55%; animation-delay: -12s; }}
    @keyframes drift {{
      0%   {{ transform: translate(0, 0) scale(1); }}
      50%  {{ transform: translate(30px, -20px) scale(1.08); }}
      100% {{ transform: translate(-20px, 15px) scale(.95); }}
    }}
    /* ── card ── */
    .card {{
      position: relative; z-index: 1;
      width: min(440px, calc(100vw - 32px));
      background: rgba(15, 23, 42, .65);
      backdrop-filter: blur(24px) saturate(1.4);
      -webkit-backdrop-filter: blur(24px) saturate(1.4);
      border: 1px solid rgba(99, 102, 241, .18);
      border-radius: 20px;
      padding: 40px 36px 36px;
      box-shadow: 0 8px 32px rgba(0,0,0,.45), 0 0 0 1px rgba(255,255,255,.04) inset;
      animation: cardIn .6s cubic-bezier(.16,1,.3,1) both;
    }}
    @keyframes cardIn {{
      from {{ opacity: 0; transform: translateY(24px) scale(.97); }}
    }}
    /* ── branding ── */
    .brand {{
      display: flex; align-items: center; gap: 12px;
      margin-bottom: 8px;
    }}
    .brand-icon {{
      width: 44px; height: 44px;
      background: linear-gradient(135deg, #6366f1, #8b5cf6);
      border-radius: 12px;
      display: grid; place-items: center;
      box-shadow: 0 4px 12px rgba(99,102,241,.35);
    }}
    .brand-icon svg {{ color: #fff; }}
    .brand h1 {{
      font-size: 22px; font-weight: 700;
      background: linear-gradient(135deg, #c7d2fe, #e0e7ff);
      -webkit-background-clip: text; -webkit-text-fill-color: transparent;
      line-height: 1.2;
    }}
    .subtitle {{
      color: #64748b; font-size: 13px; margin-bottom: 28px;
    }}
    /* ── error banner ── */
    .error-banner {{
      display: flex; align-items: center; gap: 8px;
      background: rgba(239,68,68,.12);
      border: 1px solid rgba(239,68,68,.25);
      border-radius: 10px;
      padding: 10px 14px;
      margin-bottom: 20px;
      color: #fca5a5; font-size: 13px;
      animation: shake .4s ease;
    }}
    @keyframes shake {{
      0%,100% {{ transform: translateX(0); }}
      25% {{ transform: translateX(-6px); }}
      75% {{ transform: translateX(6px); }}
    }}
    /* ── form fields ── */
    .field {{ margin-bottom: 18px; }}
    .field label {{
      display: block; font-size: 12px; font-weight: 500;
      color: #94a3b8; margin-bottom: 6px; text-transform: uppercase; letter-spacing: .5px;
    }}
    .field input {{
      width: 100%; padding: 12px 14px;
      border-radius: 10px;
      border: 1px solid rgba(51,65,85,.6);
      background: rgba(2,6,23,.5);
      color: #e2e8f0;
      font-family: inherit; font-size: 14px;
      transition: border-color .2s, box-shadow .2s;
      outline: none;
    }}
    .field input:focus {{
      border-color: #6366f1;
      box-shadow: 0 0 0 3px rgba(99,102,241,.18);
    }}
    .field input::placeholder {{ color: #475569; }}
    /* ── submit btn ── */
    .submit-btn {{
      width: 100%; padding: 13px;
      border: none; border-radius: 10px;
      background: linear-gradient(135deg, #6366f1, #8b5cf6);
      color: #fff; font-family: inherit;
      font-size: 14px; font-weight: 600;
      cursor: pointer;
      transition: transform .15s, box-shadow .15s;
      box-shadow: 0 4px 14px rgba(99,102,241,.35);
    }}
    .submit-btn:hover {{
      transform: translateY(-1px);
      box-shadow: 0 6px 20px rgba(99,102,241,.45);
    }}
    .submit-btn:active {{ transform: translateY(0); }}
    .footer {{
      text-align: center; margin-top: 22px;
      font-size: 11px; color: #475569;
    }}
  </style>
</head>
<body>
  <div class="bg">
    <div class="orb orb-1"></div>
    <div class="orb orb-2"></div>
    <div class="orb orb-3"></div>
  </div>
  <form class="card" method="post" action="{base}/login" autocomplete="on">
    <div class="brand">
      <div class="brand-icon">
        <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>
        </svg>
      </div>
      <h1>iDate Bot Admin</h1>
    </div>
    <p class="subtitle">Sign in to your admin dashboard</p>
    {error_block}
    <div class="field">
      <label for="username">Username</label>
      <input id="username" name="username" type="text" placeholder="Enter your username" autocomplete="username" required />
    </div>
    <div class="field">
      <label for="password">Password</label>
      <input id="password" name="password" type="password" placeholder="Enter your password" autocomplete="current-password" required />
    </div>
    <button class="submit-btn" type="submit">Sign In</button>
    <p class="footer">Protected area &middot; {base}</p>
  </form>
</body>
</html>"""


def _admin_panel_html(role="admin", csrf_token=""):
    """Generate the admin dashboard HTML.

    Security Fix #4: Accepts a CSRF token to inject into the page
    as a meta tag, which the JavaScript request() helper reads
    and sends as X-CSRF-Token on all POST requests.
    """
    base = BOT_ADMIN_BASE_PATH
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta name="csrf-token" content="{csrf_token}" />
  <title>iDate Bot &mdash; Admin Dashboard</title>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet" />
  <style>
    /* ── reset & base ── */
    *,*::before,*::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
    :root {{
      --bg-body: #070b14;
      --bg-sidebar: rgba(10,15,31,.92);
      --bg-card: rgba(15,23,42,.55);
      --bg-card-solid: #0f172a;
      --bg-input: rgba(2,6,23,.6);
      --border: rgba(51,65,85,.45);
      --border-accent: rgba(99,102,241,.22);
      --text: #e2e8f0;
      --text-muted: #64748b;
      --text-label: #94a3b8;
      --accent: #6366f1;
      --accent-light: #818cf8;
      --accent-glow: rgba(99,102,241,.3);
      --green: #22c55e;
      --yellow: #eab308;
      --red: #ef4444;
      --sidebar-w: 260px;
      --header-h: 64px;
    }}
    html {{ scroll-behavior: smooth; }}
    body {{
      font-family: 'Inter', system-ui, -apple-system, sans-serif;
      background: var(--bg-body);
      color: var(--text);
      min-height: 100vh;
    }}
    /* ── sidebar ── */
    .sidebar {{
      position: fixed; top: 0; left: 0; bottom: 0;
      width: var(--sidebar-w);
      background: var(--bg-sidebar);
      backdrop-filter: blur(16px);
      border-right: 1px solid var(--border);
      display: flex; flex-direction: column;
      z-index: 100;
      transition: transform .3s cubic-bezier(.4,0,.2,1);
    }}
    .sidebar-brand {{
      padding: 22px 20px;
      display: flex; align-items: center; gap: 12px;
      border-bottom: 1px solid var(--border);
    }}
    .sidebar-brand .icon {{
      width: 38px; height: 38px;
      background: linear-gradient(135deg, var(--accent), #8b5cf6);
      border-radius: 10px;
      display: grid; place-items: center;
      box-shadow: 0 4px 12px var(--accent-glow);
      flex-shrink: 0;
    }}
    .sidebar-brand .icon svg {{ color: #fff; }}
    .sidebar-brand span {{
      font-weight: 700; font-size: 16px;
      background: linear-gradient(135deg, #c7d2fe, #e0e7ff);
      -webkit-background-clip: text; -webkit-text-fill-color: transparent;
    }}
    .sidebar-nav {{ flex: 1; padding: 16px 12px; display: flex; flex-direction: column; gap: 4px; }}
    .sidebar-nav a {{
      display: flex; align-items: center; gap: 12px;
      padding: 10px 14px;
      border-radius: 10px;
      color: var(--text-label);
      text-decoration: none;
      font-size: 14px; font-weight: 500;
      transition: all .15s;
    }}
    .sidebar-nav a:hover, .sidebar-nav a.active {{
      background: rgba(99,102,241,.1);
      color: var(--accent-light);
    }}
    .sidebar-nav a svg {{ flex-shrink: 0; opacity: .7; }}
    .sidebar-nav a:hover svg, .sidebar-nav a.active svg {{ opacity: 1; }}
    .sidebar-footer {{
      padding: 16px; border-top: 1px solid var(--border);
    }}
    .sidebar-footer button {{
      width: 100%; padding: 9px; border-radius: 8px;
      border: 1px solid var(--border);
      background: transparent; color: var(--text-muted);
      font-family: inherit; font-size: 13px;
      cursor: pointer; transition: all .15s;
      display: flex; align-items: center; justify-content: center; gap: 8px;
    }}
    .sidebar-footer button:hover {{
      background: rgba(239,68,68,.08); color: #fca5a5; border-color: rgba(239,68,68,.3);
    }}

    /* ── mobile hamburger ── */
    .hamburger {{
      display: none; position: fixed; top: 16px; left: 16px; z-index: 200;
      width: 40px; height: 40px; border-radius: 10px;
      background: var(--bg-card); border: 1px solid var(--border);
      cursor: pointer; place-items: center;
    }}
    .hamburger svg {{ color: var(--text); }}

    /* ── main content ── */
    .main {{
      margin-left: var(--sidebar-w);
      min-height: 100vh;
      padding: 32px 36px 60px;
      animation: fadeIn .5s both;
    }}
    @keyframes fadeIn {{ from {{ opacity: 0; transform: translateY(10px); }} }}

    /* ── header ── */
    .page-header {{
      display: flex; align-items: center; justify-content: space-between;
      margin-bottom: 32px;
    }}
    .page-header h1 {{
      font-size: 26px; font-weight: 700;
    }}
    .header-badge {{
      display: inline-flex; align-items: center; gap: 6px;
      padding: 5px 12px; border-radius: 20px;
      background: rgba(34,197,94,.1);
      border: 1px solid rgba(34,197,94,.2);
      color: var(--green); font-size: 12px; font-weight: 500;
    }}
    .header-badge .dot {{
      width: 7px; height: 7px; border-radius: 50%;
      background: var(--green);
      animation: pulse 2s ease-in-out infinite;
    }}
    @keyframes pulse {{ 0%,100% {{ opacity: 1; }} 50% {{ opacity: .4; }} }}

    /* ── section titles ── */
    .section-title {{
      font-size: 13px; font-weight: 600; text-transform: uppercase;
      letter-spacing: .8px; color: var(--text-muted);
      margin-bottom: 16px; margin-top: 36px;
      display: flex; align-items: center; gap: 8px;
    }}
    .section-title::after {{
      content: ''; flex: 1; height: 1px;
      background: var(--border);
    }}

    /* ── cards ── */
    .card {{
      background: var(--bg-card);
      backdrop-filter: blur(12px);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 20px;
      margin-bottom: 16px;
      transition: border-color .2s;
    }}
    .card:hover {{ border-color: var(--border-accent); }}

    /* ── status metric grid ── */
    .metrics {{
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(200px, 1fr));
      gap: 14px;
    }}
    .metric {{
      background: var(--bg-card);
      backdrop-filter: blur(12px);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 18px 20px;
      position: relative;
      overflow: hidden;
      transition: border-color .2s, transform .15s;
    }}
    .metric:hover {{ border-color: var(--border-accent); transform: translateY(-2px); }}
    .metric::before {{
      content: '';
      position: absolute; top: 0; left: 0; right: 0; height: 3px;
      border-radius: 14px 14px 0 0;
    }}
    .metric.m-latency::before {{ background: linear-gradient(90deg, #6366f1, #8b5cf6); }}
    .metric.m-guilds::before  {{ background: linear-gradient(90deg, #3b82f6, #06b6d4); }}
    .metric.m-uptime::before  {{ background: linear-gradient(90deg, #22c55e, #10b981); }}
    .metric.m-voice::before   {{ background: linear-gradient(90deg, #f59e0b, #eab308); }}
    .metric .metric-label {{
      font-size: 12px; color: var(--text-muted); font-weight: 500;
      text-transform: uppercase; letter-spacing: .4px;
      margin-bottom: 8px;
    }}
    .metric .metric-value {{
      font-size: 28px; font-weight: 700;
      font-variant-numeric: tabular-nums;
    }}
    .metric .metric-sub {{
      font-size: 11px; color: var(--text-muted); margin-top: 4px;
    }}

    /* ── token card ── */
    .token-row {{
      display: flex; gap: 10px; align-items: center;
    }}
    .token-row input {{
      flex: 1; min-width: 0;
    }}

    /* ── form elements ── */
    input, select {{
      padding: 10px 14px;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: var(--bg-input);
      color: var(--text);
      font-family: inherit; font-size: 13px;
      outline: none;
      transition: border-color .2s, box-shadow .2s;
    }}
    input:focus, select:focus {{
      border-color: var(--accent);
      box-shadow: 0 0 0 3px var(--accent-glow);
    }}
    textarea {{
      width: 100%;
      min-height: 380px;
      padding: 14px;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: var(--bg-input);
      color: var(--text);
      font-family: 'JetBrains Mono', Consolas, monospace;
      font-size: 13px; line-height: 1.6;
      outline: none; resize: vertical;
      transition: border-color .2s, box-shadow .2s;
    }}
    textarea:focus {{
      border-color: var(--accent);
      box-shadow: 0 0 0 3px var(--accent-glow);
    }}

    /* ── buttons ── */
    .btn {{
      display: inline-flex; align-items: center; gap: 6px;
      padding: 10px 18px;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: var(--bg-card);
      color: var(--text);
      font-family: inherit; font-size: 13px; font-weight: 500;
      cursor: pointer;
      transition: all .15s;
    }}
    .btn:hover {{ background: rgba(99,102,241,.1); border-color: var(--border-accent); }}
    .btn-primary {{
      background: linear-gradient(135deg, var(--accent), #8b5cf6);
      border-color: transparent; color: #fff;
      box-shadow: 0 4px 14px var(--accent-glow);
    }}
    .btn-primary:hover {{ transform: translateY(-1px); box-shadow: 0 6px 20px var(--accent-glow); }}
    .btn-danger {{
      background: rgba(127,29,29,.5); border-color: rgba(153,27,27,.6); color: #fca5a5;
    }}
    .btn-danger:hover {{ background: rgba(153,27,27,.6); }}
    .btn-sm {{ padding: 7px 12px; font-size: 12px; }}

    /* ── button group ── */
    .btn-group {{ display: flex; gap: 8px; flex-wrap: wrap; }}

    /* ── log viewer ── */
    .log-controls {{
      display: flex; gap: 10px; align-items: center; flex-wrap: wrap;
      margin-bottom: 14px;
    }}
    .log-output {{
      background: #020617;
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 16px;
      max-height: 420px;
      overflow: auto;
      font-family: 'JetBrains Mono', Consolas, monospace;
      font-size: 12px; line-height: 1.7;
      white-space: pre-wrap; word-break: break-word;
      color: #a5b4c8;
    }}

    /* ── editor section ── */
    .editor-header {{
      display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
      margin-bottom: 14px;
    }}
    .file-pills {{ display: flex; gap: 0; }}
    .file-pill {{
      padding: 8px 16px;
      border: 1px solid var(--border);
      background: transparent;
      color: var(--text-muted);
      font-family: inherit; font-size: 13px; font-weight: 500;
      cursor: pointer; transition: all .15s;
    }}
    .file-pill:first-child {{ border-radius: 8px 0 0 8px; }}
    .file-pill:last-child  {{ border-radius: 0 8px 8px 0; }}
    .file-pill.active {{
      background: rgba(99,102,241,.15); color: var(--accent-light);
      border-color: var(--accent);
    }}
    .toggle-row {{
      display: flex; align-items: center; gap: 10px;
      margin: 12px 0 14px;
    }}
    .toggle {{
      position: relative; width: 40px; height: 22px;
      background: #1e293b; border-radius: 11px;
      cursor: pointer; transition: background .2s;
      flex-shrink: 0;
    }}
    .toggle.on {{ background: var(--accent); }}
    .toggle::after {{
      content: '';
      position: absolute; top: 3px; left: 3px;
      width: 16px; height: 16px; border-radius: 50%;
      background: #fff; transition: transform .2s;
    }}
    .toggle.on::after {{ transform: translateX(18px); }}
    .toggle-label {{ font-size: 13px; color: var(--text-muted); }}

    /* ── tab panels ── */
    .tab-panel {{ display: none; }}
    .tab-panel.active {{ display: block; }}

    /* ── footer ── */
    .panel-footer {{
      margin-top: 48px;
      padding: 20px 0;
      border-top: 1px solid var(--border);
      text-align: center;
      font-size: 12px;
      color: var(--text-muted);
    }}
    .panel-footer .dev-tag {{
      color: var(--accent-light);
      font-weight: 600;
    }}

    /* ── action cards ── */
    .actions-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
      gap: 14px;
    }}
    .action-card {{
      background: var(--bg-card);
      backdrop-filter: blur(12px);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 20px;
      text-align: center;
      transition: border-color .2s, transform .15s;
    }}
    .action-card:hover {{ border-color: var(--border-accent); transform: translateY(-2px); }}
    .action-card .action-icon {{
      width: 44px; height: 44px; margin: 0 auto 12px;
      border-radius: 12px;
      display: grid; place-items: center;
    }}
    .action-card .action-icon.save   {{ background: rgba(34,197,94,.12); color: var(--green); }}
    .action-card .action-icon.restart {{ background: rgba(234,179,8,.12); color: var(--yellow); }}
    .action-card .action-icon.shutdown {{ background: rgba(239,68,68,.12); color: var(--red); }}
    .action-card h3 {{ font-size: 15px; font-weight: 600; margin-bottom: 6px; }}
    .action-card p {{ font-size: 12px; color: var(--text-muted); margin-bottom: 14px; }}

    /* ── confirmation modal ── */
    .modal-overlay {{
      display: none; position: fixed; inset: 0; z-index: 500;
      background: rgba(0,0,0,.6); backdrop-filter: blur(4px);
      place-items: center;
    }}
    .modal-overlay.show {{ display: grid; }}
    .modal {{
      background: var(--bg-card-solid);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 28px;
      width: min(400px, calc(100vw - 32px));
      text-align: center;
      animation: cardIn .3s cubic-bezier(.16,1,.3,1) both;
    }}
    @keyframes cardIn {{ from {{ opacity: 0; transform: translateY(16px) scale(.97); }} }}
    .modal h3 {{ font-size: 18px; margin-bottom: 8px; }}
    .modal p {{ font-size: 13px; color: var(--text-muted); margin-bottom: 22px; }}
    .modal .btn-group {{ justify-content: center; }}

    /* ── toast notifications ── */
    .toast-container {{
      position: fixed; bottom: 24px; right: 24px; z-index: 600;
      display: flex; flex-direction: column-reverse; gap: 10px;
    }}
    .toast {{
      padding: 12px 18px;
      border-radius: 12px;
      font-size: 13px; font-weight: 500;
      background: var(--bg-card-solid);
      border: 1px solid var(--border);
      color: var(--text);
      box-shadow: 0 8px 24px rgba(0,0,0,.4);
      animation: toastIn .35s cubic-bezier(.16,1,.3,1) both;
      max-width: 380px;
      display: flex; align-items: center; gap: 10px;
    }}
    .toast.success {{ border-color: rgba(34,197,94,.35); }}
    .toast.success .toast-dot {{ background: var(--green); }}
    .toast.error {{ border-color: rgba(239,68,68,.35); }}
    .toast.error .toast-dot {{ background: var(--red); }}
    .toast.info {{ border-color: rgba(99,102,241,.35); }}
    .toast.info .toast-dot {{ background: var(--accent); }}
    .toast-dot {{ width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; }}
    @keyframes toastIn {{ from {{ opacity: 0; transform: translateY(12px) scale(.95); }} }}
    .toast.fade-out {{ animation: toastOut .3s ease forwards; }}
    @keyframes toastOut {{ to {{ opacity: 0; transform: translateY(-8px) scale(.95); }} }}

    /* ── members table ── */
    .members-toolbar {{
      display: flex; gap: 10px; align-items: center; flex-wrap: wrap;
      margin-bottom: 16px;
    }}
    .members-toolbar input {{
      flex: 1; min-width: 200px;
    }}
    .members-count {{
      font-size: 12px; color: var(--text-muted); white-space: nowrap;
    }}
    .members-table-wrap {{
      overflow-x: auto; border-radius: 12px;
      border: 1px solid var(--border);
    }}
    .members-table {{
      width: 100%; border-collapse: collapse;
      font-size: 13px;
    }}
    .members-table th {{
      background: rgba(2,6,23,.6);
      padding: 10px 14px;
      text-align: left;
      font-size: 11px; font-weight: 600;
      text-transform: uppercase; letter-spacing: .5px;
      color: var(--text-muted);
      border-bottom: 1px solid var(--border);
      white-space: nowrap;
      cursor: pointer;
      user-select: none;
    }}
    .members-table th:hover {{ color: var(--accent-light); }}
    .members-table td {{
      padding: 10px 14px;
      border-bottom: 1px solid rgba(51,65,85,.25);
      vertical-align: middle;
    }}
    .members-table tr:hover td {{
      background: rgba(99,102,241,.04);
    }}
    .members-table tr:last-child td {{ border-bottom: none; }}
    .member-user {{
      display: flex; align-items: center; gap: 10px;
    }}
    .member-avatar {{
      width: 32px; height: 32px; border-radius: 50%;
      border: 2px solid var(--border);
      flex-shrink: 0;
      object-fit: cover;
    }}
    .member-name {{
      font-weight: 600; font-size: 13px;
      white-space: nowrap;
    }}
    .member-discrim {{
      font-size: 11px; color: var(--text-muted);
    }}
    .status-dot {{
      display: inline-block;
      width: 9px; height: 9px; border-radius: 50%;
      margin-right: 6px; vertical-align: middle;
    }}
    .status-dot.online {{ background: var(--green); box-shadow: 0 0 6px rgba(34,197,94,.5); }}
    .status-dot.idle {{ background: var(--yellow); box-shadow: 0 0 6px rgba(234,179,8,.5); }}
    .status-dot.dnd {{ background: var(--red); box-shadow: 0 0 6px rgba(239,68,68,.5); }}
    .status-dot.offline {{ background: #475569; }}
    .status-dot.streaming {{ background: #9333ea; box-shadow: 0 0 6px rgba(147,51,234,.5); }}
    .activity-tag {{
      display: inline-flex; align-items: center; gap: 5px;
      padding: 3px 8px; border-radius: 6px;
      font-size: 11px; font-weight: 500;
      background: rgba(99,102,241,.1); color: var(--accent-light);
      max-width: 220px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    }}
    .activity-tag.playing {{ background: rgba(34,197,94,.1); color: #4ade80; }}
    .activity-tag.streaming {{ background: rgba(147,51,234,.1); color: #c084fc; }}
    .activity-tag.listening {{ background: rgba(34,197,94,.1); color: #86efac; }}
    .activity-tag.watching {{ background: rgba(234,179,8,.1); color: #fde047; }}
    .activity-tag.competing {{ background: rgba(239,68,68,.1); color: #fca5a5; }}
    .voice-tag {{
      display: inline-flex; align-items: center; gap: 4px;
      padding: 3px 8px; border-radius: 6px;
      font-size: 11px; font-weight: 500;
      background: rgba(234,179,8,.1); color: #fde047;
      max-width: 180px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    }}
    .role-pill {{
      display: inline-block;
      padding: 2px 8px; border-radius: 10px;
      font-size: 10px; font-weight: 600;
      margin: 1px 2px;
      border: 1px solid rgba(255,255,255,.1);
    }}
    .members-loading {{
      text-align: center; padding: 40px;
      color: var(--text-muted); font-size: 14px;
    }}

    /* ── ticket cards ── */
    .tickets-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
      gap: 14px;
      margin-top: 16px;
    }}
    .ticket-card {{
      background: var(--bg-card);
      backdrop-filter: blur(12px);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 18px 20px;
      cursor: pointer;
      transition: border-color .2s, transform .15s;
    }}
    .ticket-card:hover {{ border-color: var(--border-accent); transform: translateY(-2px); }}
    .ticket-card .ticket-header {{
      display: flex; align-items: center; justify-content: space-between;
      margin-bottom: 10px;
    }}
    .ticket-card .ticket-id {{
      font-weight: 700; font-size: 15px;
    }}
    .ticket-status-badge {{
      padding: 2px 10px; border-radius: 10px;
      font-size: 11px; font-weight: 600;
    }}
    .ticket-status-badge.open {{ background: rgba(34,197,94,.15); color: #4ade80; }}
    .ticket-status-badge.closed {{ background: rgba(239,68,68,.15); color: #fca5a5; }}
    .ticket-card .ticket-meta {{
      font-size: 12px; color: var(--text-muted);
      line-height: 1.7;
    }}
    .ticket-card .ticket-meta strong {{ color: var(--text); }}

    /* ── ticket conversation modal ── */
    .ticket-modal-overlay {{
      display: none; position: fixed; inset: 0; z-index: 500;
      background: rgba(0,0,0,.65); backdrop-filter: blur(4px);
      place-items: center;
    }}
    .ticket-modal-overlay.show {{ display: grid; }}
    .ticket-modal {{
      background: var(--bg-card-solid);
      border: 1px solid var(--border);
      border-radius: 16px;
      width: min(700px, calc(100vw - 32px));
      max-height: 85vh;
      display: flex; flex-direction: column;
      animation: cardIn .3s cubic-bezier(.16,1,.3,1) both;
    }}
    .ticket-modal-header {{
      padding: 20px 24px 14px;
      border-bottom: 1px solid var(--border);
      display: flex; align-items: center; justify-content: space-between;
    }}
    .ticket-modal-header h3 {{ margin: 0; font-size: 17px; }}
    .ticket-modal-close {{
      background: none; border: none; color: var(--text-muted);
      font-size: 22px; cursor: pointer; padding: 4px 8px;
      border-radius: 8px; transition: background .15s;
    }}
    .ticket-modal-close:hover {{ background: rgba(255,255,255,.08); color: var(--text); }}
    .ticket-modal-body {{
      padding: 16px 24px;
      overflow-y: auto; flex: 1;
    }}
    .ticket-msg {{
      margin-bottom: 12px;
      display: flex; flex-direction: column;
    }}
    .ticket-msg-author {{
      font-size: 13px; font-weight: 600; margin-bottom: 2px;
      display: flex; align-items: center; gap: 8px;
    }}
    .ticket-msg-author .bot-tag {{
      font-size: 9px; font-weight: 700;
      background: rgba(88,101,242,.3); color: #a5b4fc;
      padding: 1px 6px; border-radius: 4px;
    }}
    .ticket-msg-time {{
      font-size: 10px; color: var(--text-muted); margin-left: auto;
    }}
    .ticket-msg-content {{
      font-size: 13px; color: var(--text);
      padding: 8px 12px;
      background: rgba(255,255,255,.03);
      border-radius: 0 10px 10px 10px;
      border: 1px solid rgba(255,255,255,.04);
      line-height: 1.5;
    }}
    .ticket-msg-attachments {{
      margin-top: 4px;
    }}
    .ticket-msg-attachments a {{
      font-size: 11px; color: var(--accent-light);
      text-decoration: none;
    }}
    .ticket-msg-attachments a:hover {{ text-decoration: underline; }}
    .ticket-no-convo {{
      text-align: center; padding: 40px;
      color: var(--text-muted); font-size: 14px;
    }}

    /* ── responsive ── */
    @media (max-width: 768px) {{
      .sidebar {{ transform: translateX(-100%); }}
      .sidebar.open {{ transform: translateX(0); }}
      .hamburger {{ display: grid; }}
      .main {{ margin-left: 0; padding: 24px 16px 60px; padding-top: 68px; }}
      .metrics {{ grid-template-columns: 1fr 1fr; }}
      .actions-grid {{ grid-template-columns: 1fr; }}
      .tickets-grid {{ grid-template-columns: 1fr; }}
    }}
    @media (max-width: 480px) {{
      .metrics {{ grid-template-columns: 1fr; }}
    }}
  </style>
</head>
<body>

<!-- sidebar -->
<aside class="sidebar" id="sidebar">
  <div class="sidebar-brand">
    <div class="icon">
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>
    </div>
    <span>iDate Bot</span>
  </div>
  <nav class="sidebar-nav">
    <a href="#overview" class="active" onclick="setActive(this)">
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>
      Overview
    </a>
    <a href="#members-section" onclick="setActive(this)">
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>
      Members
    </a>
    <a href="#logs-section" onclick="setActive(this)">
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/></svg>
      Logs
    </a>
    <a href="#modlogs-section" onclick="setActive(this)">
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>
      Moderation
    </a>
    <a href="#tickets-section" onclick="setActive(this)">
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 4h16c1.1 0 2 .9 2 2v12c0 1.1-.9 2-2 2H4c-1.1 0-2-.9-2-2V6c0-1.1.9-2 2-2z"/><polyline points="22,6 12,13 2,6"/></svg>
      Tickets
    </a>

    <a href="#actions-section" onclick="setActive(this)">
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>
      Actions
    </a>
    <a href="#posts-section" onclick="setActive(this)">
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>
      Discord Post
    </a>
    <a href="#token-section" onclick="setActive(this)">
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>
      Token
    </a>
  </nav>
  <div class="sidebar-footer">
    <button onclick="logoutPanel()">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/></svg>
      Logout
    </button>
  </div>
</aside>

<!-- mobile hamburger -->
<button class="hamburger" id="hamburger" onclick="toggleSidebar()">
  <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="3" y1="6" x2="21" y2="6"/><line x1="3" y1="12" x2="21" y2="12"/><line x1="3" y1="18" x2="21" y2="18"/></svg>
</button>

<div class="main">
  <!-- page header -->
  <div class="page-header">
    <h1>Dashboard</h1>
    <div style="display:flex;align-items:center;gap:12px;">
      <div class="header-badge"><div class="dot"></div> Online</div>
      <div id="profile-badge" style="display:none;background:var(--card);border:1px solid var(--border);border-radius:20px;padding:4px 14px 4px 8px;font-size:13px;color:var(--text);display:none;align-items:center;gap:8px;">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="opacity:.6;"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>
        <span id="profile-name">—</span>
      </div>
    </div>
  </div>

  <!-- ── overview ── -->
  <div class="tab-panel active" data-tab="overview">
  <div id="overview" class="section-title">Overview</div>
  <div class="metrics" id="metrics">
    <div class="metric m-latency">
      <div class="metric-label">Latency</div>
      <div class="metric-value" id="s-latency">&mdash;</div>
      <div class="metric-sub">ms</div>
    </div>
    <div class="metric m-guilds">
      <div class="metric-label">Guilds</div>
      <div class="metric-value" id="s-guilds">&mdash;</div>
      <div class="metric-sub">servers</div>
    </div>
    <div class="metric m-uptime">
      <div class="metric-label">Uptime</div>
      <div class="metric-value" id="s-uptime">&mdash;</div>
      <div class="metric-sub" id="s-uptime-sub">seconds</div>
    </div>
    <div class="metric m-voice">
      <div class="metric-label">Voice Users</div>
      <div class="metric-value" id="s-voice">&mdash;</div>
      <div class="metric-sub">tracked</div>
    </div>
  </div>
  <div style="margin-top:12px;">
    <button class="btn btn-primary btn-sm" onclick="refreshStatus()">
      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>
      Refresh Status
    </button>
  </div>
  </div>

  <!-- ── members ── -->
  <div class="tab-panel" data-tab="members-section">
  <div id="members-section" class="section-title">Server Members</div>
  <div class="card">
    <div class="members-toolbar">
      <input type="text" id="members-search" placeholder="Search by username or display name\u2026" oninput="filterMembers()" />
      <select id="members-status-filter" onchange="filterMembers()" style="min-width:120px;">
        <option value="all">All Status</option>
        <option value="online">Online</option>
        <option value="idle">Idle</option>
        <option value="dnd">Do Not Disturb</option>
        <option value="offline">Offline</option>
      </select>
      <select id="members-role-filter" onchange="filterMembers()" style="min-width:150px;">
        <option value="all">All Roles</option>
      </select>
      <select id="members-activity-filter" onchange="filterMembers()" style="min-width:140px;">
        <option value="all">All Activity</option>
        <option value="any">Has Activity</option>
        <option value="none">No Activity</option>
        <option value="Playing">Playing</option>
        <option value="Streaming">Streaming</option>
        <option value="Listening">Listening</option>
        <option value="Watching">Watching</option>
        <option value="Custom">Custom Status</option>
      </select>
      <span class="members-count" id="members-count"></span>
      <button class="btn btn-primary btn-sm" onclick="loadMembers()">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>
        Refresh
      </button>
    </div>
    <div class="members-table-wrap">
      <table class="members-table" id="members-table">
        <thead>
          <tr>
            <th onclick="sortMembers('name')">User</th>
            <th onclick="sortMembers('status')">Status</th>
            <th onclick="sortMembers('activity')">Activity</th>
            <th onclick="sortMembers('voice')">Voice</th>
            <th onclick="sortMembers('role')">Top Role</th>
            <th onclick="sortMembers('joined')">Joined</th>
            <th onclick="sortMembers('lastseen')">Last Seen</th>
          </tr>
        </thead>
        <tbody id="members-body">
          <tr><td colspan="7" class="members-loading">Click Refresh to load members</td></tr>
        </tbody>
      </table>
    </div>
  </div>
  </div>

  <!-- ── moderation logs ── -->
  <div class="tab-panel" data-tab="modlogs-section">
  <div id="modlogs-section" class="section-title">Moderation Logs</div>
  <div class="card">
    <div class="members-toolbar">
      <input type="text" id="modlog-search" placeholder="Search by username or reason\u2026" oninput="filterModLogs()" />
      <select id="modlog-action-filter" onchange="filterModLogs()" style="min-width:120px;">
        <option value="all">All Actions</option>
        <option value="warning">Warnings</option>
        <option value="mute">Mutes</option>
        <option value="command">Commands</option>
        <option value="ticket_open">Ticket Opened</option>
        <option value="ticket_close">Ticket Closed</option>
      </select>
      <span class="members-count" id="modlog-count"></span>
      <button class="btn btn-primary btn-sm" onclick="loadModLogs()">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>
        Refresh
      </button>
    </div>
    <div class="members-table-wrap">
      <table class="members-table" id="modlog-table">
        <thead>
          <tr>
            <th>Date / Time</th>
            <th>User</th>
            <th>Action</th>
            <th>Reason</th>
            <th>Channel</th>
            <th>Message Preview</th>
          </tr>
        </thead>
        <tbody id="modlog-body">
          <tr><td colspan="6" class="members-loading">Click Refresh to load moderation logs</td></tr>
        </tbody>
      </table>
    </div>
  </div>
  </div>

  <!-- ── tickets ── -->
  <div class="tab-panel" data-tab="tickets-section">
  <div id="tickets-section" class="section-title">Ticket Management</div>
  <div class="card">
    <div class="members-toolbar">
      <input type="text" id="tickets-search" placeholder="Search by user or ticket ID\u2026" oninput="filterTickets()" />
      <select id="tickets-status-filter" onchange="filterTickets()" style="min-width:120px;">
        <option value="all">All Status</option>
        <option value="open">Open</option>
        <option value="closed">Closed</option>
      </select>
      <select id="tickets-type-filter" onchange="filterTickets()" style="min-width:140px;">
        <option value="all">All Types</option>
        <option value="ban_appeal">Ban Appeal</option>
        <option value="gm_assistance">GM Assistance</option>
        <option value="donation">Donation</option>
      </select>
      <span class="members-count" id="tickets-count"></span>
      <button class="btn btn-primary btn-sm" onclick="loadTickets()">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>
        Refresh
      </button>
    </div>
    <div class="tickets-grid" id="tickets-grid">
      <div class="ticket-no-convo">Click Refresh to load tickets</div>
    </div>
  </div>
  </div>

  <!-- ticket conversation modal -->
  <div class="ticket-modal-overlay" id="ticket-modal">
    <div class="ticket-modal">
      <div class="ticket-modal-header">
        <h3 id="ticket-modal-title">Ticket Conversation</h3>
        <button class="ticket-modal-close" onclick="closeTicketModal()">&times;</button>
      </div>
      <div class="ticket-modal-body" id="ticket-modal-body">
      </div>
    </div>
  </div>

  <!-- ── logs ── -->
  <div class="tab-panel" data-tab="logs-section">
  <div id="logs-section" class="section-title">Monitoring Logs</div>
  <div class="card">
    <div class="log-controls">
      <select id="log_stream">
        <option value="both">Both streams</option>
        <option value="out">Stdout</option>
        <option value="error">Stderr</option>
      </select>
      <input id="log_lines" type="number" min="1" max="2000" value="120" style="width:90px;" placeholder="Lines" />
      <button class="btn btn-sm" onclick="loadLogs()">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
        Load Logs
      </button>
    </div>
    <div class="log-output" id="log_output">Logs will appear here&hellip;</div>
  </div>
  </div>



  <!-- ── actions ── -->
  <div class="tab-panel" data-tab="actions-section">
  <div id="actions-section" class="section-title">Bot Actions</div>
  <div class="actions-grid">
    <div class="action-card">
      <div class="action-icon save">
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/><polyline points="17 21 17 13 7 13 7 21"/><polyline points="7 3 7 8 15 8"/></svg>
      </div>
      <h3>Save State</h3>
      <p>Persist levels &amp; config to disk</p>
      <button class="btn btn-sm" onclick="doAction('action/save', 'State saved successfully', 'Save failed')">Save Now</button>
    </div>
    <div class="action-card">
      <div class="action-icon restart">
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>
      </div>
      <h3>Restart Bot</h3>
      <p>Graceful restart via PM2</p>
      <button class="btn btn-sm" onclick="confirmAction('Restart Bot?', 'The bot will gracefully restart. Users may experience a brief interruption.', () => doAction('action/restart', 'Restart scheduled', 'Restart failed'))">Restart</button>
    </div>
    <div class="action-card">
      <div class="action-icon shutdown">
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M18.36 6.64a9 9 0 1 1-12.73 0"/><line x1="12" y1="2" x2="12" y2="12"/></svg>
      </div>
      <h3>Shutdown Bot</h3>
      <p>Stop the bot process completely</p>
      <button class="btn btn-danger btn-sm" onclick="confirmAction('Shutdown Bot?', 'The bot will shut down and go offline. This cannot be undone remotely.', () => doAction('action/shutdown', 'Shutdown scheduled', 'Shutdown failed'))">Shutdown</button>
    </div>
  </div>
  </div>

  <!-- ── discord post ── -->
  <div class="tab-panel" data-tab="posts-section">
  <div id="posts-section" class="section-title">Discord Post</div>
  <div class="card">
    <div class="post-header" style="display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:14px;">
      <select id="post_channel" style="min-width:220px;flex:1;">
        <option value="">Loading channels&hellip;</option>
      </select>
      <button class="btn btn-primary btn-sm" onclick="sendPost()">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/></svg>
        Send Message
      </button>
    </div>
    <textarea id="post_content" placeholder="Type your message here&hellip; Supports Discord markdown." style="min-height:180px;" spellcheck="true"></textarea>
    <div style="margin-top:12px;display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
      <label for="post_file" class="btn btn-sm" style="cursor:pointer;margin:0;display:inline-flex;align-items:center;gap:6px;">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.49"/></svg>
        Attach File
      </label>
      <input type="file" id="post_file" style="display:none;" accept="image/*,video/*,.gif,.pdf,.txt,.zip" onchange="showFilePreview()" />
      <button class="btn btn-sm" onclick="toggleEmojiPicker()" style="display:inline-flex;align-items:center;gap:6px;" type="button">
        <span style="font-size:16px;">😀</span> Emoji
      </button>
      <span id="post_file_name" style="font-size:12px;color:var(--text-muted);"></span>
      <button id="post_file_remove" class="btn btn-sm" style="display:none;padding:2px 8px;font-size:11px;" onclick="removeFile()">&times; Remove</button>
    </div>
    <div id="emoji-picker" style="display:none;margin-top:8px;background:var(--card);border:1px solid var(--border);border-radius:12px;padding:12px;max-width:380px;box-shadow:0 8px 32px rgba(0,0,0,.4);">
      <input type="text" id="emoji-search" placeholder="Search emoji\u2026" oninput="filterEmojis()" style="width:100%;margin-bottom:8px;font-size:12px;padding:6px 10px;" />
      <div id="emoji-tabs" style="display:flex;gap:2px;margin-bottom:8px;flex-wrap:wrap;"></div>
      <div id="emoji-grid" style="max-height:200px;overflow-y:auto;display:grid;grid-template-columns:repeat(8,1fr);gap:2px;"></div>
    </div>
    <div id="post_file_preview" style="display:none;margin-top:10px;">
      <img id="post_file_img" style="max-width:300px;max-height:200px;border-radius:8px;border:1px solid var(--border);display:none;" />
    </div>
    <p style="font-size:11px;color:var(--text-muted);margin-top:10px;">
      Messages are sent as the bot. Supports **bold**, *italic*, `code`, and other Discord markdown. Attach an image to send with photos.
    </p>
  </div>
  </div>

  <!-- ── token ── -->
  <div class="tab-panel" data-tab="token-section">
  <div id="token-section" class="section-title">API Token</div>
  <div class="card">
    <div class="token-row">
      <input id="token" type="password" placeholder="Paste your admin token here&hellip;" />
      <button class="btn btn-sm" onclick="saveToken()">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/><polyline points="17 21 17 13 7 13 7 21"/><polyline points="7 3 7 8 15 8"/></svg>
        Save
      </button>
    </div>
    <p style="font-size:12px;color:var(--text-muted);margin-top:10px;">
      Token is stored in your browser&rsquo;s localStorage. Keep it private.
    </p>
  </div>
  </div>

  <!-- ── footer ── -->
  <div class="panel-footer">
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="vertical-align:-2px;opacity:.5;margin-right:4px;"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>
    This admin panel is monitored and made by <span class="dev-tag">[DEV]keitanishi</span>
  </div>
</div>

<!-- confirmation modal -->
<div class="modal-overlay" id="modal">
  <div class="modal">
    <h3 id="modal-title">Confirm</h3>
    <p id="modal-body">Are you sure?</p>
    <div class="btn-group">
      <button class="btn btn-sm" onclick="closeModal()">Cancel</button>
      <button class="btn btn-danger btn-sm" id="modal-confirm" onclick="closeModal()">Confirm</button>
    </div>
  </div>
</div>

<!-- toast container -->
<div class="toast-container" id="toasts"></div>

<script>
  const base = "{base}";
  const USER_ROLE = "{role}";
  const MODERATOR_ALLOWED = ["overview", "members-section", "posts-section"];
  const tokenInput = document.getElementById("token");
  if (tokenInput) tokenInput.value = localStorage.getItem("idate_bot_admin_token") || "";

  /* ── role-based visibility ── */
  if (USER_ROLE === "moderator") {{
    document.querySelectorAll(".sidebar-nav a").forEach(a => {{
      const href = (a.getAttribute("href") || "").replace("#", "");
      if (!MODERATOR_ALLOWED.includes(href)) a.style.display = "none";
    }});
    document.querySelectorAll(".tab-panel").forEach(p => {{
      const tab = p.getAttribute("data-tab") || "";
      if (!MODERATOR_ALLOWED.includes(tab)) p.remove();
    }});
  }}

  /* ── sidebar ── */
  function setActive(el) {{
    document.querySelectorAll(".sidebar-nav a").forEach(a => a.classList.remove("active"));
    el.classList.add("active");
    const href = el.getAttribute("href") || "";
    const tab = href.replace("#", "");
    document.querySelectorAll(".tab-panel").forEach(p => p.classList.remove("active"));
    const target = document.querySelector(`.tab-panel[data-tab="${{tab}}"]`);
    if (target) target.classList.add("active");
    if (window.innerWidth <= 768) document.getElementById("sidebar").classList.remove("open");
    window.scrollTo(0, 0);
  }}
  function toggleSidebar() {{
    document.getElementById("sidebar").classList.toggle("open");
  }}

  /* ── toast system ── */
  /* Security Fix #14: Use textContent instead of innerHTML to prevent XSS
     in toast notifications. Error messages from the server could contain
     user-controlled content that would be executed as HTML. */
  function toast(msg, type = "info") {{
    const c = document.getElementById("toasts");
    const t = document.createElement("div");
    t.className = `toast ${{type}}`;
    const dot = document.createElement("div");
    dot.className = "toast-dot";
    const span = document.createElement("span");
    span.textContent = msg;
    t.appendChild(dot);
    t.appendChild(span);
    c.appendChild(t);
    setTimeout(() => {{
      t.classList.add("fade-out");
      setTimeout(() => t.remove(), 300);
    }}, 4000);
  }}

  /* ── confirmation modal ── */
  let _modalCallback = null;
  function confirmAction(title, body, callback) {{
    document.getElementById("modal-title").textContent = title;
    document.getElementById("modal-body").textContent = body;
    _modalCallback = callback;
    const confirmBtn = document.getElementById("modal-confirm");
    confirmBtn.onclick = () => {{
      closeModal();
      if (_modalCallback) _modalCallback();
    }};
    document.getElementById("modal").classList.add("show");
  }}
  function closeModal() {{
    document.getElementById("modal").classList.remove("show");
  }}

  /* ── token ── */
  function saveToken() {{
    localStorage.setItem("idate_bot_admin_token", tokenInput.value.trim());
    toast("Token saved to localStorage", "success");
  }}

  /* ── API helper ── */
  /* Security Fix #4: Include CSRF token in all requests.
     The token is read from the <meta name="csrf-token"> tag injected by the server
     and sent as X-CSRF-Token header. This prevents cross-site request forgery
     attacks on all state-changing endpoints. */
  const _csrfMeta = document.querySelector('meta[name="csrf-token"]');
  const _csrfToken = _csrfMeta ? _csrfMeta.getAttribute('content') : '';

  async function request(path, method = "GET", body = null) {{
    const token = tokenInput.value.trim();
    const url = `${{base}}/${{path}}`;
    const opts = {{
      method,
      headers: {{
        "Content-Type": "application/json",
        "X-Admin-Token": token,
        "X-CSRF-Token": _csrfToken
      }}
    }};
    if (body !== null) opts.body = JSON.stringify(body);
    const res = await fetch(url, opts);
    return await res.json();
  }}

  /* ── uptime formatter ── */
  function fmtUptime(secs) {{
    if (secs < 60) return [secs + "s", "seconds"];
    if (secs < 3600) return [Math.floor(secs / 60) + "m", "minutes"];
    if (secs < 86400) {{
      const h = Math.floor(secs / 3600);
      const m = Math.floor((secs % 3600) / 60);
      return [`${{h}}h ${{m}}m`, "hours"];
    }}
    const d = Math.floor(secs / 86400);
    const h = Math.floor((secs % 86400) / 3600);
    return [`${{d}}d ${{h}}h`, "days"];
  }}

  /* ── status ── */
  async function refreshStatus() {{
    try {{
      const data = await request("status");
      if (data && data.ok) {{
        document.getElementById("s-latency").textContent = data.latency_ms ?? "\u2014";
        document.getElementById("s-guilds").textContent = data.guild_count ?? "\u2014";
        const [upVal, upLabel] = fmtUptime(data.uptime_seconds || 0);
        document.getElementById("s-uptime").textContent = upVal;
        document.getElementById("s-uptime-sub").textContent = upLabel;
        document.getElementById("s-voice").textContent = data.tracked_voice_users ?? "\u2014";
        toast("Status refreshed", "success");
      }} else {{
        toast(data.error || "Status request failed", "error");
      }}
    }} catch (err) {{
      toast(String(err), "error");
    }}
  }}

  /* ── actions ── */
  async function doAction(path, successMsg, failMsg) {{
    try {{
      const data = await request(path, "POST");
      toast(data.ok ? successMsg : (data.error || failMsg), data.ok ? "success" : "error");
    }} catch (err) {{
      toast(String(err), "error");
    }}
  }}

  /* ── logs ── */
  async function loadLogs() {{
    const stream = document.getElementById("log_stream").value;
    const lines = document.getElementById("log_lines").value || "120";
    const output = document.getElementById("log_output");
    output.textContent = "Loading logs\u2026";
    try {{
      const path = `logs?stream=${{encodeURIComponent(stream)}}&lines=${{encodeURIComponent(lines)}}`;
      const data = await request(path, "GET");
      if (data && data.ok) {{
        let text = "";
        if (data.out && data.out.lines) text += data.out.lines.join("\\n");
        if (data.error && data.error.lines) {{
          if (text) text += "\\n\u2500\u2500\u2500\u2500\u2500 stderr \u2500\u2500\u2500\u2500\u2500\\n";
          text += data.error.lines.join("\\n");
        }}
        output.textContent = text || "(empty)";
        toast("Logs loaded", "success");
      }} else {{
        output.textContent = data.error || "Failed to load logs";
        toast(data.error || "Log load failed", "error");
      }}
    }} catch (err) {{
      output.textContent = String(err);
      toast(String(err), "error");
    }}
  }}



  /* ── discord post ── */
  async function loadChannels() {{
    try {{
      const data = await request("channels", "GET");
      const sel = document.getElementById("post_channel");
      sel.innerHTML = "";
      if (data && data.ok && data.channels) {{
        data.channels.forEach(ch => {{
          const opt = document.createElement("option");
          opt.value = ch.id;
          opt.textContent = ch.name ? `#${{ch.name}}` : `Channel ${{ch.id}}`;
          sel.appendChild(opt);
        }});
      }} else {{
        sel.innerHTML = `<option value="">Failed to load channels</option>`;
      }}
    }} catch (err) {{
      document.getElementById("post_channel").innerHTML = `<option value="">Error loading channels</option>`;
    }}
  }}

  function showFilePreview() {{
    const input = document.getElementById("post_file");
    const nameEl = document.getElementById("post_file_name");
    const removeBtn = document.getElementById("post_file_remove");
    const previewDiv = document.getElementById("post_file_preview");
    const previewImg = document.getElementById("post_file_img");
    if (input.files && input.files[0]) {{
      const file = input.files[0];
      nameEl.textContent = `${{file.name}} (${{(file.size / 1024).toFixed(1)}} KB)`;
      removeBtn.style.display = "inline-block";
      if (file.type.startsWith("image/")) {{
        const reader = new FileReader();
        reader.onload = e => {{ previewImg.src = e.target.result; previewImg.style.display = "block"; previewDiv.style.display = "block"; }};
        reader.readAsDataURL(file);
      }} else {{
        previewImg.style.display = "none";
        previewDiv.style.display = "none";
      }}
    }} else {{
      nameEl.textContent = "";
      removeBtn.style.display = "none";
      previewImg.style.display = "none";
      previewDiv.style.display = "none";
    }}
  }}

  function removeFile() {{
    const input = document.getElementById("post_file");
    input.value = "";
    showFilePreview();
  }}

  /* ── emoji picker ── */
  const EMOJI_DATA = {{
    "😀 People": ["😀","😃","😄","😁","😆","😅","🤣","😂","🙂","🙃","😉","😊","😇","🥰","😍","🤩","😘","😗","😚","😙","🥲","😋","😛","😜","🤪","😝","🤑","🤗","🤭","🤫","🤔","🫡","🤐","🤨","😐","😑","😶","🫥","😏","😒","🙄","😬","🤥","😌","😔","😪","🤤","😴","😷","🤒","🤕","🤢","🤮","🥵","🥶","🥴","😵","🤯","🤠","🥳","🥸","😎","🤓","🧐","😕","🫤","😟","🙁","😮","😯","😲","😳","🥺","🥹","😦","😧","😨","😰","😥","😢","😭","😱","😖","😣","😞","😓","😩","😫","🥱","😤","😡","😠","🤬","😈","👿","💀","☠️","💩","🤡","👹","👺","👻","👽","👾","🤖"],
    "🐻 Nature": ["🐶","🐱","🐭","🐹","🐰","🦊","🐻","🐼","🐨","🐯","🦁","🐮","🐷","🐸","🐵","🙈","🙉","🙊","🐒","🐔","🐧","🐦","🐤","🐣","🐥","🦆","🦅","🦉","🦇","🐺","🐗","🐴","🦄","🐝","🪱","🐛","🦋","🐌","🐞","🐜","🪰","🪲","🪳","🌸","🌺","🌻","🌹","🌷","🌼","🌿","🍀","🍁","🍂","🍃","🌲","🌳","🌴","🌵","🌾","🌱","🪴","☀️","🌤️","⛅","🌥️","🌦️","🌧️","⛈️","🌩️","🌨️","❄️","☃️","⛄","🔥","💧","🌊","🌈","⭐","🌟","💫","✨","🌙","🌕","🌎","🌍","🌏"],
    "🍔 Food": ["🍎","🍊","🍋","🍌","🍉","🍇","🍓","🫐","🍈","🍒","🍑","🥭","🍍","🥥","🥝","🍅","🥑","🍆","🌶️","🫑","🥦","🥬","🧄","🧅","🥕","🌽","🥔","🍠","🥐","🍞","🥖","🥨","🧀","🥚","🍳","🥞","🧇","🥓","🥩","🍗","🍖","🌭","🍔","🍟","🍕","🫔","🌮","🌯","🥙","🧆","🥗","🍝","🍜","🍲","🍛","🍣","🍱","🥟","🍤","🍙","🍚","🍘","🍥","🥠","🍧","🍨","🍦","🎂","🍰","🧁","🥧","🍫","🍬","🍭","🍮","🍯","☕","🍵","🧃","🥤","🧋","🍶","🍺","🍻","🥂","🍷","🍸","🍹","🧉"],
    "⚽ Activities": ["⚽","🏀","🏈","⚾","🥎","🎾","🏐","🏉","🥏","🎱","🪀","🏓","🏸","🏒","🥅","⛳","🪁","🏹","🎣","🤿","🥊","🥋","🎽","🛹","🛼","🛷","⛸️","🥌","🎿","⛷️","🏂","🎮","🕹️","🎲","🧩","🎯","🎳","🎪","🎭","🎨","🎬","🎤","🎧","🎼","🎹","🥁","🎷","🎺","🎸","🪕","🎻","🎰","🏆","🥇","🥈","🥉","🏅","🎖️","🎗️","🎀","🎁","🎉","🎊","🎈","🎄","🎃","🪔","🎆","🎇","✨","🎑","🧨"],
    "✈️ Travel": ["🚗","🚕","🚙","🚌","🚎","🏎️","🚓","🚑","🚒","🚜","🛵","🏍️","🚲","🛴","🚂","🚆","🚇","🚈","✈️","🛩️","🚀","🛸","🚁","⛵","🚤","🛥️","🛳️","🚢","⚓","🏠","🏡","🏢","🏣","🏥","🏦","🏪","🏫","🏩","💒","🏛️","⛪","🕌","🕍","🛕","🏰","🏯","🗼","🗽","⛲","🎡","🎢","🎠","🏖️","🏝️","🏔️","⛰️","🌋","🗻","🏕️","🌄","🌅","🌃","🌆","🌇","🌉","🌌"],
    "💡 Objects": ["⌚","📱","💻","⌨️","🖥️","🖨️","🖱️","🖲️","💽","💾","💿","📀","📷","📸","📹","🎥","📽️","📞","☎️","📟","📺","📻","🎙️","⏰","⌛","📡","🔋","🔌","💡","🔦","🕯️","📦","💰","💵","💴","💶","💷","💎","🔧","🔨","🪛","🔩","⚙️","🔗","📎","🖇️","📌","📍","🔒","🔓","🔑","🗝️","📝","📁","📂","📄","📃","📑","📊","📈","📉","📚","📖","🔖","🏷️","✉️","📧","📮","📬","📥","📤"],
    "💜 Symbols": ["❤️","🧡","💛","💚","💙","💜","🖤","🤍","🤎","💔","❣️","💕","💞","💓","💗","💖","💘","💝","💟","☮️","✝️","☪️","🕉️","☸️","✡️","🔯","🕎","☯️","⛎","♈","♉","♊","♋","♌","♍","♎","♏","♐","♑","♒","♓","🆔","⚛️","🔀","🔁","🔂","▶️","⏩","⏭️","⏯️","◀️","⏪","⏮️","🔼","⏫","🔽","⏬","⏸️","⏹️","⏺️","⏏️","🔅","🔆","📶","✅","❌","❓","❕","❗","‼️","⁉️","🔴","🟠","🟡","🟢","🔵","🟣","⚫","⚪","🟤"],
    "👋 Hands": ["👋","🤚","🖐️","✋","🖖","🫱","🫲","🫳","🫴","👌","🤌","🤏","✌️","🤞","🫰","🤟","🤘","🤙","👈","👉","👆","🖕","👇","☝️","🫵","👍","👎","✊","👊","🤛","🤜","👏","🙌","🫶","👐","🤲","🤝","🙏","✍️","💅","🤳","💪","🦾","🦿","🦵","🦶","👂","🦻","👃","👀","👁️","👅","👄"],
  }};
  let _emojiPickerOpen = false;
  let _currentEmojiCat = null;

  function toggleEmojiPicker() {{
    const picker = document.getElementById("emoji-picker");
    _emojiPickerOpen = !_emojiPickerOpen;
    picker.style.display = _emojiPickerOpen ? "block" : "none";
    if (_emojiPickerOpen && !_currentEmojiCat) {{
      buildEmojiTabs();
      switchEmojiCat(Object.keys(EMOJI_DATA)[0]);
    }}
  }}

  function buildEmojiTabs() {{
    const tabsEl = document.getElementById("emoji-tabs");
    tabsEl.innerHTML = "";
    for (const cat of Object.keys(EMOJI_DATA)) {{
      const btn = document.createElement("button");
      btn.textContent = cat.split(" ")[0];
      btn.title = cat;
      btn.className = "btn btn-sm";
      btn.style.cssText = "padding:4px 8px;font-size:16px;min-width:32px;";
      btn.onclick = () => switchEmojiCat(cat);
      btn.dataset.cat = cat;
      tabsEl.appendChild(btn);
    }}
  }}

  function switchEmojiCat(cat) {{
    _currentEmojiCat = cat;
    document.getElementById("emoji-search").value = "";
    document.querySelectorAll("#emoji-tabs button").forEach(b => {{
      b.style.background = b.dataset.cat === cat ? "var(--accent)" : "";
    }});
    renderEmojis(EMOJI_DATA[cat]);
  }}

  function renderEmojis(list) {{
    const grid = document.getElementById("emoji-grid");
    grid.innerHTML = "";
    for (const e of list) {{
      const btn = document.createElement("button");
      btn.textContent = e;
      btn.style.cssText = "font-size:22px;background:none;border:none;cursor:pointer;padding:4px;border-radius:6px;transition:background .1s;";
      btn.onmouseover = () => btn.style.background = "rgba(255,255,255,.1)";
      btn.onmouseout = () => btn.style.background = "none";
      btn.onclick = () => insertEmoji(e);
      grid.appendChild(btn);
    }}
  }}

  function filterEmojis() {{
    const q = document.getElementById("emoji-search").value.trim().toLowerCase();
    if (!q) {{ switchEmojiCat(_currentEmojiCat || Object.keys(EMOJI_DATA)[0]); return; }}
    const all = Object.values(EMOJI_DATA).flat();
    renderEmojis(all.filter(e => e.includes(q)));
  }}

  function insertEmoji(emoji) {{
    const ta = document.getElementById("post_content");
    const start = ta.selectionStart;
    const end = ta.selectionEnd;
    ta.value = ta.value.substring(0, start) + emoji + ta.value.substring(end);
    ta.selectionStart = ta.selectionEnd = start + emoji.length;
    ta.focus();
  }}

  async function sendPost() {{
    const channelId = document.getElementById("post_channel").value;
    const content = document.getElementById("post_content").value.trim();
    const fileInput = document.getElementById("post_file");
    const file = fileInput.files && fileInput.files[0] ? fileInput.files[0] : null;
    if (!channelId) {{ toast("Select a channel first", "error"); return; }}
    if (!content && !file) {{ toast("Provide a message or attach a file", "error"); return; }}
    toast("Sending message\u2026", "info");
    try {{
      const token = tokenInput.value.trim();
      const formData = new FormData();
      formData.append("channel_id", channelId);
      if (content) formData.append("content", content);
      if (file) formData.append("file", file);
      const res = await fetch(`${{base}}/post`, {{
        method: "POST",
        headers: {{
          "X-Admin-Token": token,
          "X-CSRF-Token": _csrfToken
        }},
        body: formData
      }});
      const data = await res.json();
      if (data && data.ok) {{
        toast("Message sent successfully", "success");
        document.getElementById("post_content").value = "";
        fileInput.value = "";
        showFilePreview();
      }} else {{
        toast(data.error || "Failed to send message", "error");
      }}
    }} catch (err) {{
      toast(String(err), "error");
    }}
  }}

  /* ── logout ── */
  async function logoutPanel() {{
    try {{
      await fetch(`${{base}}/logout`, {{ method: "POST" }});
    }} catch (_err) {{}}
    window.location.href = base;
  }}

  /* ── members ── */
  let _allMembers = [];
  let _sortKey = "status";
  let _sortAsc = true;

  async function loadMembers() {{
    const tbody = document.getElementById("members-body");
    tbody.innerHTML = '<tr><td colspan="7" class="members-loading">Loading members\u2026</td></tr>';
    try {{
      const data = await request("members", "GET");
      if (data && data.ok && data.members) {{
        _allMembers = data.members;
        populateRoleFilter(_allMembers);
        filterMembers();
        toast(`Loaded ${{data.members.length}} members`, "success");
      }} else {{
        tbody.innerHTML = '<tr><td colspan="7" class="members-loading">Failed to load members</td></tr>';
        toast(data.error || "Failed to load members", "error");
      }}
    }} catch (err) {{
      tbody.innerHTML = '<tr><td colspan="7" class="members-loading">Error loading members</td></tr>';
      toast(String(err), "error");
    }}
  }}

  function renderMembers(members) {{
    const tbody = document.getElementById("members-body");
    const countEl = document.getElementById("members-count");
    const total = _allMembers.length;
    const online = _allMembers.filter(m => m.status !== "offline").length;
    countEl.textContent = `${{online}} online / ${{total}} total`;
    if (!members.length) {{
      tbody.innerHTML = '<tr><td colspan="7" class="members-loading">No members match your search</td></tr>';
      return;
    }}
    let html = "";
    for (const m of members) {{
      const avatar = m.avatar_url || "https://cdn.discordapp.com/embed/avatars/0.png";
      const displayName = m.display_name || m.name;
      const username = m.name || "";
      const statusClass = m.status || "offline";
      const statusLabel = statusClass.charAt(0).toUpperCase() + statusClass.slice(1);

      let activityHtml = '<span style="color:var(--text-muted);font-size:12px;">\u2014</span>';
      if (m.activity) {{
        const aType = (m.activity_type || "playing").toLowerCase();
        activityHtml = `<span class="activity-tag ${{aType}}">${{m.activity_type || "Playing"}}: ${{esc(m.activity)}}</span>`;
      }}

      let voiceHtml = '<span style="color:var(--text-muted);font-size:12px;">\u2014</span>';
      if (m.voice_channel) {{
        voiceHtml = `<span class="voice-tag">&#127925; ${{esc(m.voice_channel)}}</span>`;
      }}

      let roleHtml = '<span style="color:var(--text-muted);font-size:12px;">\u2014</span>';
      if (m.top_role && m.top_role !== "@everyone") {{
        const rc = m.top_role_color || "#64748b";
        roleHtml = `<span class="role-pill" style="color:${{rc}};border-color:${{rc}}44;">${{esc(m.top_role)}}</span>`;
      }}

      const joinedStr = m.joined_at ? new Date(m.joined_at).toLocaleDateString() : "\u2014";
      const lastSeenStr = m.status !== "offline" ? '<span style="color:var(--green);font-weight:600;">Online Now</span>' : (m.last_seen ? timeAgo(m.last_seen) : '\u2014');

      html += `<tr>
        <td><div class="member-user">
          <img class="member-avatar" src="${{avatar}}" alt="" loading="lazy" onerror="this.src='https://cdn.discordapp.com/embed/avatars/0.png'" />
          <div><div class="member-name">${{esc(displayName)}}</div><div class="member-discrim">${{esc(username)}}</div></div>
        </div></td>
        <td><span class="status-dot ${{statusClass}}"></span>${{statusLabel}}</td>
        <td>${{activityHtml}}</td>
        <td>${{voiceHtml}}</td>
        <td>${{roleHtml}}</td>
        <td style="font-size:12px;color:var(--text-muted);white-space:nowrap;">${{joinedStr}}</td>
        <td style="font-size:12px;white-space:nowrap;">${{lastSeenStr}}</td>
      </tr>`;
    }}
    tbody.innerHTML = html;
  }}

  function esc(s) {{
    const d = document.createElement("div"); d.textContent = s || ""; return d.innerHTML;
  }}

  function timeAgo(isoStr) {{
    if (!isoStr) return "\u2014";
    const d = new Date(isoStr);
    const now = new Date();
    const diff = Math.floor((now - d) / 1000);
    if (diff < 60) return `${{diff}}s ago`;
    if (diff < 3600) return `${{Math.floor(diff/60)}}m ago`;
    if (diff < 86400) return `${{Math.floor(diff/3600)}}h ago`;
    if (diff < 604800) return `${{Math.floor(diff/86400)}}d ago`;
    return d.toLocaleDateString();
  }}

  function populateRoleFilter(members) {{
    const sel = document.getElementById("members-role-filter");
    const current = sel.value;
    const roles = new Map();
    members.forEach(m => {{
      if (m.top_role && m.top_role !== "@everyone") {{
        if (!roles.has(m.top_role)) roles.set(m.top_role, m.top_role_position || 0);
      }}
    }});
    const sorted = [...roles.entries()].sort((a, b) => b[1] - a[1]);
    sel.innerHTML = '<option value="all">All Roles</option>';
    sorted.forEach(([name]) => {{
      const opt = document.createElement("option");
      opt.value = name; opt.textContent = name;
      sel.appendChild(opt);
    }});
    sel.value = current || "all";
  }}

  function filterMembers() {{
    const q = (document.getElementById("members-search").value || "").toLowerCase();
    const statusFilter = document.getElementById("members-status-filter").value;
    const roleFilter = document.getElementById("members-role-filter").value;
    const activityFilter = document.getElementById("members-activity-filter").value;
    let filtered = _allMembers;
    if (statusFilter !== "all") {{
      filtered = filtered.filter(m => m.status === statusFilter);
    }}
    if (roleFilter !== "all") {{
      filtered = filtered.filter(m => m.top_role === roleFilter);
    }}
    if (activityFilter === "any") {{
      filtered = filtered.filter(m => m.activity);
    }} else if (activityFilter === "none") {{
      filtered = filtered.filter(m => !m.activity);
    }} else if (activityFilter !== "all") {{
      filtered = filtered.filter(m => m.activity_type === activityFilter);
    }}
    if (q) {{
      filtered = filtered.filter(m =>
        (m.name || "").toLowerCase().includes(q) ||
        (m.display_name || "").toLowerCase().includes(q)
      );
    }}
    renderMembers(filtered);
  }}

  const _statusOrder = {{"online":0,"streaming":1,"idle":2,"dnd":3,"offline":4}};
  function sortMembers(key) {{
    if (_sortKey === key) _sortAsc = !_sortAsc;
    else {{ _sortKey = key; _sortAsc = true; }}
    const dir = _sortAsc ? 1 : -1;
    _allMembers.sort((a, b) => {{
      if (key === "status") return dir * ((_statusOrder[a.status]||5) - (_statusOrder[b.status]||5));
      if (key === "name") return dir * ((a.display_name||a.name||"").localeCompare(b.display_name||b.name||""));
      if (key === "activity") return dir * ((a.activity||"").localeCompare(b.activity||""));
      if (key === "voice") return dir * ((a.voice_channel||"").localeCompare(b.voice_channel||""));
      if (key === "role") return dir * ((b.top_role_position||0) - (a.top_role_position||0));
      if (key === "joined") return dir * ((a.joined_at||"").localeCompare(b.joined_at||""));
      if (key === "lastseen") return dir * ((a.last_seen||"").localeCompare(b.last_seen||""));
      return 0;
    }});
    filterMembers();
  }}

  /* ── moderation logs ── */
  let _allModLogs = [];

  async function loadModLogs() {{
    const tbody = document.getElementById("modlog-body");
    tbody.innerHTML = '<tr><td colspan="6" class="members-loading">Loading moderation logs\u2026</td></tr>';
    try {{
      const data = await request("modlogs", "GET");
      if (data && data.ok && data.logs) {{
        _allModLogs = data.logs;
        filterModLogs();
        toast(`Loaded ${{data.logs.length}} moderation log(s)`, "success");
      }} else {{
        tbody.innerHTML = '<tr><td colspan="6" class="members-loading">No moderation logs yet</td></tr>';
      }}
    }} catch (err) {{
      tbody.innerHTML = '<tr><td colspan="6" class="members-loading">Error loading moderation logs</td></tr>';
      toast(String(err), "error");
    }}
  }}

  function filterModLogs() {{
    const q = (document.getElementById("modlog-search").value || "").toLowerCase();
    const actionFilter = document.getElementById("modlog-action-filter").value;
    let filtered = _allModLogs;
    if (actionFilter !== "all") {{
      filtered = filtered.filter(e => e.action === actionFilter);
    }}
    if (q) {{
      filtered = filtered.filter(e =>
        (e.user_name || "").toLowerCase().includes(q) ||
        (e.display_name || "").toLowerCase().includes(q) ||
        (e.reason || "").toLowerCase().includes(q) ||
        (e.message_content || "").toLowerCase().includes(q)
      );
    }}
    renderModLogs(filtered);
  }}

  function renderModLogs(logs) {{
    const tbody = document.getElementById("modlog-body");
    const countEl = document.getElementById("modlog-count");
    countEl.textContent = `${{logs.length}} event(s)`;
    if (!logs.length) {{
      tbody.innerHTML = '<tr><td colspan="6" class="members-loading">No moderation logs match your search</td></tr>';
      return;
    }}
    // Show newest first
    const sorted = [...logs].reverse();
    let html = "";
    for (const e of sorted) {{
      const dt = e.timestamp ? new Date(e.timestamp) : null;
      const dateStr = dt ? dt.toLocaleString() : "\u2014";
      const actionBadge = e.action === "mute"
        ? `<span style="background:#e74c3c;color:#fff;padding:2px 8px;border-radius:10px;font-size:11px;font-weight:600;">MUTE ${{e.mute_duration || 0}}m</span>`
        : e.action === "command"
        ? `<span style="background:#3498db;color:#fff;padding:2px 8px;border-radius:10px;font-size:11px;font-weight:600;">COMMAND</span>`
        : e.action === "ticket_open"
        ? `<span style="background:#9b59b6;color:#fff;padding:2px 8px;border-radius:10px;font-size:11px;font-weight:600;">TICKET OPENED</span>`
        : e.action === "ticket_close"
        ? `<span style="background:#8b0000;color:#fff;padding:2px 8px;border-radius:10px;font-size:11px;font-weight:600;">TICKET CLOSED</span>`
        : `<span style="background:#f39c12;color:#fff;padding:2px 8px;border-radius:10px;font-size:11px;font-weight:600;">WARNING #${{e.warning_number || 1}}</span>`;
      const preview = esc((e.message_content || "").substring(0, 80));
      html += `<tr>
        <td style="font-size:12px;white-space:nowrap;">${{dateStr}}</td>
        <td><strong>${{esc(e.display_name || e.user_name || "Unknown")}}</strong><br><span style="font-size:11px;color:var(--text-muted);">${{esc(e.user_name || "")}}</span></td>
        <td>${{actionBadge}}</td>
        <td style="font-size:12px;">${{esc(e.reason || "\u2014")}}</td>
        <td style="font-size:12px;">#${{esc(e.channel || "\u2014")}}</td>
        <td style="font-size:11px;color:var(--text-muted);max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${{preview || "\u2014"}}</td>
      </tr>`;
    }}
    tbody.innerHTML = html;
  }}

  /* ── tickets ── */
  let _allTickets = [];

  async function loadTickets() {{
    const grid = document.getElementById("tickets-grid");
    grid.innerHTML = '<div class="ticket-no-convo">Loading tickets\u2026</div>';
    try {{
      const data = await request("tickets", "GET");
      if (data && data.ok && data.tickets) {{
        _allTickets = data.tickets;
        filterTickets();
        toast(`Loaded ${{data.tickets.length}} ticket(s)`, "success");
      }} else {{
        grid.innerHTML = '<div class="ticket-no-convo">No tickets found</div>';
      }}
    }} catch (err) {{
      grid.innerHTML = '<div class="ticket-no-convo">Error loading tickets</div>';
      toast(String(err), "error");
    }}
  }}

  function filterTickets() {{
    const q = (document.getElementById("tickets-search").value || "").toLowerCase();
    const statusFilter = document.getElementById("tickets-status-filter").value;
    const typeFilter = document.getElementById("tickets-type-filter").value;
    let filtered = _allTickets;
    if (statusFilter !== "all") {{
      filtered = filtered.filter(t => t.status === statusFilter);
    }}
    if (typeFilter !== "all") {{
      filtered = filtered.filter(t => t.ticket_type === typeFilter);
    }}
    if (q) {{
      filtered = filtered.filter(t =>
        (t.user_name || "").toLowerCase().includes(q) ||
        (t.display_name || "").toLowerCase().includes(q) ||
        String(t.ticket_id).includes(q)
      );
    }}
    renderTickets(filtered);
  }}

  function renderTickets(tickets) {{
    const grid = document.getElementById("tickets-grid");
    const countEl = document.getElementById("tickets-count");
    countEl.textContent = `${{tickets.length}} ticket(s)`;
    if (!tickets.length) {{
      grid.innerHTML = '<div class="ticket-no-convo">No tickets match your filters</div>';
      return;
    }}
    // Sort newest first
    const sorted = [...tickets].sort((a, b) => (b.ticket_id || 0) - (a.ticket_id || 0));
    let html = "";
    for (const t of sorted) {{
      const statusClass = t.status === "open" ? "open" : "closed";
      const statusText = t.status === "open" ? "Open" : "Closed";
      const typeLabel = t.ticket_label || t.ticket_type || "Unknown";
      const created = t.created_at ? new Date(t.created_at).toLocaleString() : "\u2014";
      const closed = t.closed_at ? new Date(t.closed_at).toLocaleString() : "";
      const convoCount = (t.conversation || []).length;
      html += `<div class="ticket-card" onclick='viewTicket(${{JSON.stringify(JSON.stringify(t))}})'>
        <div class="ticket-header">
          <span class="ticket-id">#${{t.ticket_id}}</span>
          <span class="ticket-status-badge ${{statusClass}}">${{statusText}}</span>
        </div>
        <div class="ticket-meta">
          <strong>${{esc(t.display_name || t.user_name || "Unknown")}}</strong><br>
          Type: ${{esc(typeLabel)}}<br>
          Created: ${{created}}
          ${{closed ? "<br>Closed: " + closed : ""}}
          ${{t.closed_by ? "<br>Closed by: " + esc(t.closed_by) : ""}}
          <br>Messages: ${{convoCount}}
        </div>
      </div>`;
    }}
    grid.innerHTML = html;
  }}

  function viewTicket(jsonStr) {{
    const t = JSON.parse(jsonStr);
    const titleEl = document.getElementById("ticket-modal-title");
    const bodyEl = document.getElementById("ticket-modal-body");
    const typeLabel = t.ticket_label || t.ticket_type || "";
    titleEl.textContent = `Ticket #${{t.ticket_id}} \u2014 ${{typeLabel}} (${{t.status || "unknown"}})`;

    const convo = t.conversation || [];
    if (!convo.length) {{
      bodyEl.innerHTML = '<div class="ticket-no-convo">No conversation recorded for this ticket</div>';
    }} else {{
      let html = "";
      for (const msg of convo) {{
        const time = msg.timestamp ? new Date(msg.timestamp).toLocaleString() : "";
        const botTag = msg.is_bot ? ' <span class="bot-tag">BOT</span>' : "";
        let content = esc(msg.content || "");
        // Embeds
        if (msg.embeds && msg.embeds.length) {{
          for (const emb of msg.embeds) {{
            content += `<div style="margin-top:6px;padding:8px 10px;border-left:3px solid var(--accent);background:rgba(99,102,241,.06);border-radius:0 8px 8px 0;font-size:12px;"><strong>${{esc(emb.title || "Embed")}}</strong><br>${{esc(emb.description || "")}}</div>`;
          }}
        }}
        // Attachments
        let attachHtml = "";
        if (msg.attachments && msg.attachments.length) {{
          attachHtml = '<div class="ticket-msg-attachments">' + msg.attachments.map(a => `&#128206; <a href="${{esc(a.url)}}" target="_blank">${{esc(a.filename)}}</a>`).join(" ") + "</div>";
        }}
        html += `<div class="ticket-msg">
          <div class="ticket-msg-author">${{esc(msg.author || "Unknown")}}${{botTag}}<span class="ticket-msg-time">${{time}}</span></div>
          <div class="ticket-msg-content">${{content || "<em style='color:var(--text-muted);'>No text content</em>"}}</div>
          ${{attachHtml}}
        </div>`;
      }}
      bodyEl.innerHTML = html;
    }}
    document.getElementById("ticket-modal").classList.add("show");
  }}

  function closeTicketModal() {{
    document.getElementById("ticket-modal").classList.remove("show");
  }}

  /* close ticket modal on outside click */
  document.getElementById("ticket-modal").addEventListener("click", function(e) {{
    if (e.target === this) closeTicketModal();
  }});

  /* ── auto-refresh on load ── */
  refreshStatus();
  loadChannels();

  /* ── profile ── */
  (async function loadProfile() {{
    try {{
      const data = await request("whoami", "GET");
      if (data && data.ok && data.username) {{
        document.getElementById("profile-name").textContent = data.username;
        const badge = document.getElementById("profile-badge");
        badge.style.display = "flex";
      }}
    }} catch (_) {{}}
  }})();
</script>
</body>
</html>"""


# ─────────────────────────────────────────────
# HTTP handlers
# ─────────────────────────────────────────────

async def admin_login_handler(request):
    """Handle admin login form submissions.

    Security Fix #6: Rate limits login attempts to prevent brute force.
    Max _LOGIN_MAX_ATTEMPTS failed attempts per _LOGIN_ATTEMPT_WINDOW seconds per IP.
    """
    if not BOT_ADMIN_LOGIN_ENABLED:
        return web.json_response({"ok": False, "error": "login disabled"}, status=403)

    # Security Fix #6: Check rate limit BEFORE processing credentials
    ip = request.remote or "unknown"
    if _admin_login_rate_limited(ip):
        return web.Response(
            text=_admin_login_html("Too many login attempts. Please wait 60 seconds."),
            content_type="text/html", status=429
        )

    username = ""
    password = ""
    try:
        if request.content_type and "application/json" in request.content_type.lower():
            body = await request.json()
            username = str(body.get("username", "")).strip()
            password = str(body.get("password", ""))
        else:
            form = await request.post()
            username = str(form.get("username", "")).strip()
            password = str(form.get("password", ""))
    except Exception:
        username = ""
        password = ""

    role = _admin_login_credentials_valid(username, password)
    if not role:
        # Record failed attempt for rate limiting
        _admin_record_login_attempt(ip)
        return web.Response(text=_admin_login_html("Invalid username or password."), content_type="text/html", status=401)

    response = web.HTTPFound(BOT_ADMIN_BASE_PATH)
    _admin_create_session(response, username=username, role=role)
    return response


async def admin_logout_handler(request):
    response = web.HTTPFound(BOT_ADMIN_BASE_PATH)
    _admin_clear_session(response, request=request)
    return response


async def admin_panel_handler(request):
    """Serve the admin dashboard HTML.

    Security Fix #4: Injects the session's CSRF token into the HTML
    so the JavaScript can include it in all POST requests.
    """
    if BOT_ADMIN_LOGIN_ENABLED and not _admin_session_is_valid(request):
        return web.Response(text=_admin_login_html(), content_type="text/html")
    role = _admin_get_session_role(request)
    csrf_token = _admin_get_csrf_token(request) or ""
    return web.Response(text=_admin_panel_html(role=role, csrf_token=csrf_token), content_type="text/html")


async def admin_status_handler(request):
    if not _admin_request_is_authorized(request):
        return _admin_api_unauthorized()

    uptime_seconds = int((datetime.now() - _get_bot_start_time()).total_seconds())
    latency_ms = (_bot.latency * 1000.0) if _bot.latency is not None else 0.0
    tracked_voice_users = sum(len(users) for users in _get_voice_tracking().values())

    payload = {
        "bot_user": str(_bot.user) if _bot.user else None,
        "bot_id": str(_bot.user.id) if _bot.user else None,
        "guild_count": len(_bot.guilds),
        "latency_ms": round(latency_ms, 2),
        "voice_xp_loop_running": False,  # not accessible from admin_panel module
        "tracked_voice_users": tracked_voice_users,
        "uptime_seconds": uptime_seconds,
        "shutdown_in_progress": _get_shutdown_flags()[0],
        "restart_requested": _get_shutdown_flags()[1],
    }
    return _admin_api_json_response(payload)


async def admin_save_handler(request):
    if not _admin_request_is_authorized(request):
        return _admin_api_unauthorized()
    # Security Fix #4: Validate CSRF token on state-changing POST
    csrf_err = _admin_validate_csrf(request)
    if csrf_err: return csrf_err

    _persist_fn()
    return _admin_api_json_response({"message": "state saved"})


async def admin_restart_handler(request):
    if not _admin_request_is_authorized(request):
        return _admin_api_unauthorized()
    guard = _admin_moderator_guard(request)
    if guard: return guard
    # Security Fix #4: Validate CSRF token on state-changing POST
    csrf_err = _admin_validate_csrf(request)
    if csrf_err: return csrf_err

    _schedule_shutdown_fn("admin api restart", restart=True)
    return _admin_api_json_response({"message": "restart scheduled"})


async def admin_shutdown_handler(request):
    if not _admin_request_is_authorized(request):
        return _admin_api_unauthorized()
    guard = _admin_moderator_guard(request)
    if guard: return guard
    # Security Fix #4: Validate CSRF token on state-changing POST
    csrf_err = _admin_validate_csrf(request)
    if csrf_err: return csrf_err

    _schedule_shutdown_fn("admin api shutdown", restart=False)
    return _admin_api_json_response({"message": "shutdown scheduled"})


async def admin_logs_handler(request):
    if not _admin_request_is_authorized(request):
        return _admin_api_unauthorized()
    guard = _admin_moderator_guard(request)
    if guard: return guard

    try:
        lines = int(request.query.get("lines", "120"))
    except Exception:
        lines = 120
    lines = max(1, min(lines, 2000))
    stream = (request.query.get("stream", "both") or "both").strip().lower()

    payload = {"stream": stream, "requested_lines": lines}
    if stream in {"both", "out"}:
        payload["out"] = _tail_text_file(BOT_LOG_OUT_FILE, line_count=lines, max_bytes=BOT_LOG_MAX_BYTES)
    if stream in {"both", "error", "err"}:
        payload["error"] = _tail_text_file(BOT_LOG_ERROR_FILE, line_count=lines, max_bytes=BOT_LOG_MAX_BYTES)

    if stream not in {"both", "out", "error", "err"}:
        return web.json_response(
            {"ok": False, "error": "invalid stream. use: both, out, error"},
            status=400
        )
    return _admin_api_json_response(payload)





# ─────────────────────────────────────────────
# Server lifecycle
# ─────────────────────────────────────────────
# Discord post handlers
# ─────────────────────────────────────────────


async def admin_whoami_handler(request):
    """Return the username of the currently logged-in admin."""
    if not _admin_request_is_authorized(request):
        return _admin_api_unauthorized()
    username = _admin_get_session_username(request)
    active_sessions = []
    for sid, info in ADMIN_LOGIN_SESSIONS.items():
        if isinstance(info, dict) and info.get("username"):
            active_sessions.append(info["username"])
    return _admin_api_json_response({
        "username": username or "token-auth",
        "active_users": list(set(active_sessions)),
    })


async def admin_channels_handler(request):
    """Return list of allowed posting channels with names resolved from bot."""
    if not _admin_request_is_authorized(request):
        return _admin_api_unauthorized()

    channels = []
    for cid in DISCORD_POST_CHANNEL_IDS:
        ch = _bot.get_channel(cid) if _bot else None
        channels.append({
            "id": str(cid),
            "name": getattr(ch, "name", None),
            "guild": getattr(getattr(ch, "guild", None), "name", None),
        })
    return _admin_api_json_response({"channels": channels})


async def admin_post_handler(request):
    """Send a message (with optional file attachment) to a specific Discord channel.

    Security Fix #4: Validates CSRF token.
    Security Fix #10: Restricts @everyone/@here mentions.
    """
    if not _admin_request_is_authorized(request):
        return _admin_api_unauthorized()
    # Security Fix #4: Validate CSRF token on state-changing POST
    csrf_err = _admin_validate_csrf(request)
    if csrf_err: return csrf_err

    # Accept both JSON and multipart form data (for file uploads)
    import io as _io
    content_type = request.content_type or ""
    file_data = None
    file_name = None

    if "multipart" in content_type:
        try:
            reader = await request.multipart()
            channel_id_raw = None
            content = ""
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.name == "channel_id":
                    channel_id_raw = (await part.text()).strip()
                elif part.name == "content":
                    content = (await part.text()).strip()
                elif part.name == "file":
                    file_name = part.filename
                    file_data = await part.read(decode=False)
        except Exception as exc:
            import traceback; traceback.print_exc()
            return web.json_response({"ok": False, "error": f"invalid multipart data: {exc}"}, status=400)
    else:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json body"}, status=400)
        channel_id_raw = body.get("channel_id")
        content = body.get("content", "").strip()

    if not channel_id_raw:
        return web.json_response({"ok": False, "error": "channel_id is required"}, status=400)
    if not content and not file_data:
        return web.json_response({"ok": False, "error": "provide content or a file"}, status=400)

    try:
        channel_id = int(channel_id_raw)
    except (ValueError, TypeError):
        return web.json_response({"ok": False, "error": "invalid channel_id"}, status=400)

    if channel_id not in DISCORD_POST_CHANNEL_IDS:
        return web.json_response({"ok": False, "error": "channel not in allowed list"}, status=403)

    if not _bot:
        return web.json_response({"ok": False, "error": "bot not available"}, status=503)

    channel = _bot.get_channel(channel_id)
    if not channel:
        return web.json_response({"ok": False, "error": f"channel {channel_id} not found"}, status=404)
    # Resolve @mentions: convert @RoleName / @Username to Discord mention format.
    guild = getattr(channel, "guild", None)
    if guild and content and "@" in content:
        import re
        # Find all @mentions (but skip @everyone and @here which Discord handles natively)
        for match in re.finditer(r"@(\S+)", content):
            name = match.group(1)
            if name.lower() in ("everyone", "here"):
                continue
            # Try role match (case-insensitive)
            for role in guild.roles:
                if role.name.lower() == name.lower():
                    content = content.replace(match.group(0), role.mention)
                    break
            else:
                # Try member match by display name or username
                for member in guild.members:
                    if (member.display_name.lower() == name.lower()
                            or member.name.lower() == name.lower()):
                        content = content.replace(match.group(0), member.mention)
                        break

    # Build send kwargs
    send_kwargs = {
        "allowed_mentions": discord.AllowedMentions(
            everyone=False, users=True, roles=True
        ),
    }
    if content:
        send_kwargs["content"] = content
    discord_file = None
    if file_data and file_name:
        discord_file = discord.File(_io.BytesIO(file_data), filename=file_name)
        send_kwargs["file"] = discord_file

    try:
        msg = await channel.send(**send_kwargs)
        return _admin_api_json_response({
            "message": "sent",
            "channel_id": str(channel_id),
            "channel_name": getattr(channel, "name", None),
            "message_id": str(msg.id),
        })
    except Exception as e:
        # Security Fix #11: Sanitize error to prevent info disclosure
        return web.json_response({"ok": False, "error": f"send failed: {_safe_error_msg(e)}"}, status=500)

async def admin_members_handler(request):
    """Return all guild members with status, activity, roles, and voice state."""
    if not _admin_request_is_authorized(request):
        return _admin_api_unauthorized()

    members_list = []
    voice_tracking = _get_voice_tracking()
    last_seen_data = _get_last_seen()

    for guild in _bot.guilds:
        for member in guild.members:
            if member.bot:
                continue

            # Status
            status = str(member.status) if member.status else "offline"

            # Activity
            activity_name = None
            activity_type = None
            if member.activity:
                activity_name = member.activity.name or None
                atype = member.activity.type
                if atype == discord.ActivityType.playing:
                    activity_type = "Playing"
                elif atype == discord.ActivityType.streaming:
                    activity_type = "Streaming"
                    status = "streaming"
                elif atype == discord.ActivityType.listening:
                    activity_type = "Listening"
                elif atype == discord.ActivityType.watching:
                    activity_type = "Watching"
                elif atype == discord.ActivityType.competing:
                    activity_type = "Competing"
                elif atype == discord.ActivityType.custom:
                    activity_type = "Custom"
                    if hasattr(member.activity, 'state') and member.activity.state:
                        activity_name = member.activity.state
                else:
                    activity_type = "Playing"

            # Top role
            top_role = member.top_role
            top_role_name = top_role.name if top_role else None
            top_role_color = str(top_role.color) if top_role and str(top_role.color) != "#000000" else None

            # Voice channel
            voice_channel = None
            if member.voice and member.voice.channel:
                voice_channel = member.voice.channel.name

            # Avatar
            avatar_url = None
            if member.display_avatar:
                avatar_url = str(member.display_avatar.with_size(64))

            # Joined at
            joined_at = member.joined_at.isoformat() if member.joined_at else None

            members_list.append({
                "id": str(member.id),
                "name": member.name,
                "display_name": member.display_name,
                "status": status,
                "activity": activity_name,
                "activity_type": activity_type,
                "top_role": top_role_name,
                "top_role_color": top_role_color,
                "top_role_position": top_role.position if top_role else 0,
                "voice_channel": voice_channel,
                "avatar_url": avatar_url,
                "joined_at": joined_at,
                "last_seen": last_seen_data.get(str(member.id)),
            })

    # Sort: online first, then by display name
    status_order = {"online": 0, "streaming": 0, "idle": 1, "dnd": 2, "offline": 3}
    members_list.sort(key=lambda m: (status_order.get(m["status"], 4), (m["display_name"] or m["name"] or "").lower()))

    return _admin_api_json_response({"members": members_list, "total": len(members_list)})


async def admin_modlogs_handler(request):
    """Return moderation logs from the log file."""
    if not _admin_request_is_authorized(request):
        return _admin_api_unauthorized()
    guard = _admin_moderator_guard(request)
    if guard: return guard

    logs = []
    if _mod_log_file and os.path.exists(_mod_log_file):
        try:
            with open(_mod_log_file, 'r', encoding='utf-8') as f:
                logs = json.load(f)
        except Exception:
            logs = []

    return _admin_api_json_response({"logs": logs, "total": len(logs)})


async def admin_tickets_handler(request):
    """Return all ticket data from the tickets directory."""
    if not _admin_request_is_authorized(request):
        return _admin_api_unauthorized()
    guard = _admin_moderator_guard(request)
    if guard: return guard

    tickets = []
    if _tickets_dir and os.path.isdir(_tickets_dir):
        for fname in os.listdir(_tickets_dir):
            if fname.endswith(".json"):
                fpath = os.path.join(_tickets_dir, fname)
                try:
                    with open(fpath, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                    if isinstance(data, dict):
                        tickets.append(data)
                except Exception:
                    pass
    # Sort by ticket_id descending
    tickets.sort(key=lambda t: t.get("ticket_id", 0), reverse=True)
    return _admin_api_json_response({"tickets": tickets, "total": len(tickets)})


# ─────────────────────────────────────────────
# Anonymous public submission (no auth)
# ─────────────────────────────────────────────

def _anon_submit_html(result_msg="", is_error=False):
    """Return the anonymous submission form HTML."""
    base = BOT_ADMIN_BASE_PATH
    result_block = ""
    if result_msg:
        safe = str(result_msg).replace("<", "&lt;").replace(">", "&gt;")
        color = "#fca5a5" if is_error else "#86efac"
        bg = "rgba(239,68,68,.12)" if is_error else "rgba(34,197,94,.12)"
        border = "rgba(239,68,68,.25)" if is_error else "rgba(34,197,94,.25)"
        icon = '❌' if is_error else '✅'
        result_block = f'''<div style="display:flex;align-items:center;gap:8px;background:{bg};border:1px solid {border};border-radius:10px;padding:10px 14px;margin-bottom:20px;color:{color};font-size:13px;">
          <span>{icon}</span><span>{safe}</span>
        </div>'''
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1"/>
  <title>Submit Data</title>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet"/>
  <style>
    *,*::before,*::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: 'Inter', system-ui, sans-serif;
      min-height: 100vh; display: grid; place-items: center;
      background: #070b14; color: #e2e8f0; overflow: hidden;
    }}
    .bg {{ position: fixed; inset: 0; z-index: 0;
      background: linear-gradient(135deg, #0c1222 0%, #0a0f1f 40%, #101829 70%, #0c1222 100%);
    }}
    .orb {{ position: absolute; border-radius: 50%; filter: blur(80px); opacity: .35;
      animation: drift 18s ease-in-out infinite alternate; }}
    .orb-1 {{ width: 420px; height: 420px; background: #6366f1; top: -10%; left: -5%; }}
    .orb-2 {{ width: 360px; height: 360px; background: #8b5cf6; bottom: -15%; right: -8%; animation-delay: -6s; }}
    @keyframes drift {{
      0%   {{ transform: translate(0,0) scale(1); }}
      50%  {{ transform: translate(30px,-20px) scale(1.08); }}
      100% {{ transform: translate(-20px,15px) scale(.95); }}
    }}
    .card {{
      position: relative; z-index: 1;
      width: min(480px, calc(100vw - 32px));
      background: rgba(15,23,42,.65);
      backdrop-filter: blur(24px) saturate(1.4);
      border: 1px solid rgba(99,102,241,.18);
      border-radius: 20px; padding: 36px;
      box-shadow: 0 8px 32px rgba(0,0,0,.45);
      animation: cardIn .6s cubic-bezier(.16,1,.3,1) both;
    }}
    @keyframes cardIn {{ from {{ opacity: 0; transform: translateY(24px) scale(.97); }} }}
    h1 {{ font-size: 22px; font-weight: 700; margin-bottom: 6px;
      background: linear-gradient(135deg, #c7d2fe, #e0e7ff);
      -webkit-background-clip: text; -webkit-text-fill-color: transparent; }}
    .sub {{ color: #64748b; font-size: 13px; margin-bottom: 24px; }}
    .field {{ margin-bottom: 16px; }}
    .field label {{ display: block; font-size: 12px; font-weight: 500;
      color: #94a3b8; margin-bottom: 6px; text-transform: uppercase; letter-spacing: .5px; }}
    textarea, input[type=file] {{
      width: 100%; padding: 12px 14px; border-radius: 10px;
      border: 1px solid rgba(51,65,85,.6); background: rgba(2,6,23,.5);
      color: #e2e8f0; font-family: inherit; font-size: 14px;
      outline: none; transition: border-color .2s, box-shadow .2s;
    }}
    textarea {{ min-height: 120px; resize: vertical; }}
    textarea:focus {{ border-color: #6366f1; box-shadow: 0 0 0 3px rgba(99,102,241,.18); }}
    input[type=file] {{ cursor: pointer; }}
    .btn {{
      width: 100%; padding: 13px; border: none; border-radius: 10px;
      background: linear-gradient(135deg, #6366f1, #8b5cf6);
      color: #fff; font-family: inherit; font-size: 14px; font-weight: 600;
      cursor: pointer; transition: transform .15s, box-shadow .15s;
      box-shadow: 0 4px 14px rgba(99,102,241,.35);
    }}
    .btn:hover {{ transform: translateY(-1px); box-shadow: 0 6px 20px rgba(99,102,241,.45); }}
    .footer {{ text-align: center; margin-top: 18px; font-size: 11px; color: #475569; }}
  </style>
</head>
<body>
  <div class="bg"><div class="orb orb-1"></div><div class="orb orb-2"></div></div>
  <form class="card" method="post" action="{base}/submit" enctype="multipart/form-data">
    <h1>📨 Submit Data</h1>
    <p class="sub">Send a message or file — no account needed.</p>
    {result_block}
    <div class="field">
      <label for="message">Message</label>
      <textarea id="message" name="message" placeholder="Type your message here…" required></textarea>
    </div>
    <div class="field">
      <label for="file">Attach File (optional)</label>
      <input type="file" id="file" name="file"/>
    </div>
    <button class="btn" type="submit">Send</button>
    <p class="footer">Your submission is anonymous.</p>
  </form>
</body>
</html>"""


async def anon_submit_form_handler(request):
    """GET handler — serve the anonymous submission form."""
    return web.Response(text=_anon_submit_html(), content_type="text/html")


async def anon_submit_post_handler(request):
    """POST handler — receive anonymous text + optional file and forward to Discord.

    Security Fix #8: Enhanced rate limiting with per-IP cooldown (60s)
    and global hourly submission cap (20/hour) to prevent spam flooding.
    """

    # ── Security Fix #8: Rate limiting by IP + global cap ──
    ip = request.remote or "unknown"
    now = _time.time()
    last = _anon_submit_last.get(ip, 0)
    if now - last < ANON_SUBMIT_COOLDOWN:
        remaining = int(ANON_SUBMIT_COOLDOWN - (now - last)) + 1
        html = _anon_submit_html(f"Too fast! Please wait {remaining}s before submitting again.", is_error=True)
        return web.Response(text=html, content_type="text/html", status=429)

    # Security Fix #8: Global hourly cap across all IPs
    hour_ago = now - 3600
    _anon_submit_global[:] = [t for t in _anon_submit_global if t > hour_ago]
    if len(_anon_submit_global) >= ANON_SUBMIT_HOURLY_CAP:
        html = _anon_submit_html("Submission limit reached. Please try again later.", is_error=True)
        return web.Response(text=html, content_type="text/html", status=429)

    # ── Parse multipart form data ──
    try:
        reader = await request.multipart()
    except Exception:
        html = _anon_submit_html("Invalid form data.", is_error=True)
        return web.Response(text=html, content_type="text/html", status=400)

    message_text = ""
    file_data = None
    file_name = None

    while True:
        part = await reader.next()
        if part is None:
            break
        if part.name == "message":
            raw = await part.read(decode=True)
            message_text = raw.decode("utf-8", errors="replace").strip()
        elif part.name == "file":
            file_name = part.filename
            if file_name:
                file_data = await part.read(decode=False)
                # Limit file size to 8 MB
                if len(file_data) > 8 * 1024 * 1024:
                    html = _anon_submit_html("File too large (max 8 MB).", is_error=True)
                    return web.Response(text=html, content_type="text/html", status=400)

    if not message_text:
        html = _anon_submit_html("Message cannot be empty.", is_error=True)
        return web.Response(text=html, content_type="text/html", status=400)

    # ── Send to Discord ──
    if not _bot:
        html = _anon_submit_html("Bot is not available right now. Try again later.", is_error=True)
        return web.Response(text=html, content_type="text/html", status=503)

    channel = _bot.get_channel(ANON_SUBMIT_CHANNEL_ID)
    if not channel:
        html = _anon_submit_html("Target channel not found. Contact an admin.", is_error=True)
        return web.Response(text=html, content_type="text/html", status=500)

    embed = discord.Embed(
        title="📨 Anonymous Submission",
        description=message_text[:4000],
        color=discord.Color.from_rgb(99, 102, 241),
        timestamp=datetime.utcnow(),
    )
    embed.set_footer(text="Submitted via web form")

    try:
        kwargs = {"embed": embed}
        if file_data and file_name:
            import io as _io
            kwargs["file"] = discord.File(fp=_io.BytesIO(file_data), filename=file_name)
        await channel.send(**kwargs)
    except Exception as e:
        html = _anon_submit_html(f"Failed to send: {e}", is_error=True)
        return web.Response(text=html, content_type="text/html", status=500)

    # Record timestamp for rate limiting
    _anon_submit_last[ip] = now
    _anon_submit_global.append(now)

    html = _anon_submit_html("Your submission has been sent successfully!")
    return web.Response(text=html, content_type="text/html")


async def start_admin_api():
    global ADMIN_API_STARTED, ADMIN_API_RUNNER

    if ADMIN_API_STARTED:
        return
    if not BOT_ADMIN_API_ENABLED:
        return
    if not AIOHTTP_AVAILABLE:
        print("⚠️ Admin API disabled: aiohttp is not available.")
        return
    if not BOT_ADMIN_TOKEN and not BOT_ADMIN_LOGIN_ENABLED:
        print("⚠️ Admin API disabled: set BOT_ADMIN_TOKEN or enable BOT_ADMIN_LOGIN_ENABLED.")
        return

    # ── Security Fix #15: Security headers middleware ──
    # Adds protective HTTP headers to every response to prevent
    # clickjacking (X-Frame-Options), MIME sniffing (X-Content-Type-Options),
    # and enforce referrer policy.
    @web.middleware
    async def security_headers_middleware(request, handler):
        response = await handler(request)
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['X-XSS-Protection'] = '1; mode=block'
        response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
        response.headers['Content-Security-Policy'] = (
            "default-src 'self' 'unsafe-inline'; "
            "font-src 'self' fonts.googleapis.com fonts.gstatic.com; "
            "style-src 'self' 'unsafe-inline' fonts.googleapis.com; "
            "img-src 'self' cdn.discordapp.com data:; "
            "connect-src 'self'"
        )
        return response

    app = web.Application(middlewares=[security_headers_middleware])
    base = BOT_ADMIN_BASE_PATH
    app.router.add_get(base, admin_panel_handler)
    app.router.add_get(f"{base}/", admin_panel_handler)
    app.router.add_post(f"{base}/login", admin_login_handler)
    app.router.add_post(f"{base}/logout", admin_logout_handler)
    app.router.add_get(f"{base}/status", admin_status_handler)
    app.router.add_get(f"{base}/logs", admin_logs_handler)

    app.router.add_post(f"{base}/action/save", admin_save_handler)
    app.router.add_post(f"{base}/action/restart", admin_restart_handler)
    app.router.add_post(f"{base}/action/shutdown", admin_shutdown_handler)
    app.router.add_get(f"{base}/channels", admin_channels_handler)
    app.router.add_post(f"{base}/post", admin_post_handler)
    app.router.add_get(f"{base}/whoami", admin_whoami_handler)
    app.router.add_get(f"{base}/members", admin_members_handler)
    app.router.add_get(f"{base}/modlogs", admin_modlogs_handler)
    app.router.add_get(f"{base}/tickets", admin_tickets_handler)

    # ── Anonymous public submission (no auth) ──
    app.router.add_get(f"{base}/submit", anon_submit_form_handler)
    app.router.add_post(f"{base}/submit", anon_submit_post_handler)

    try:
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, BOT_ADMIN_HOST, BOT_ADMIN_PORT)
        await site.start()
        ADMIN_API_RUNNER = runner
        ADMIN_API_STARTED = True
        print(
            f"✅ Admin API started on http://{BOT_ADMIN_HOST}:{BOT_ADMIN_PORT}{BOT_ADMIN_BASE_PATH} "
            f"(proxy this path from your domain)"
        )
    except Exception as e:
        print(f"⚠️ Failed to start admin API: {e}")


async def stop_admin_api():
    global ADMIN_API_STARTED, ADMIN_API_RUNNER
    if not ADMIN_API_RUNNER:
        return
    try:
        await ADMIN_API_RUNNER.cleanup()
    except Exception as e:
        print(f"⚠️ Failed to stop admin API cleanly: {e}")
    finally:
        ADMIN_API_RUNNER = None
        ADMIN_API_STARTED = False

