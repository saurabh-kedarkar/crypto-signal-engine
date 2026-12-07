"""Optional Basic Auth + signed cookie authentication for public deployments."""
from __future__ import annotations

import base64
import hashlib
import hmac
import time

from starlette.requests import HTTPConnection

from app.config import Settings

SESSION_COOKIE = "cse_session"
SESSION_TTL_SECONDS = 7 * 86400


def _signing_key(settings: Settings) -> bytes:
    raw = f"{settings.auth_username}\0{settings.auth_password}".encode("utf-8")
    return hashlib.sha256(raw).digest()


def verify_credentials(settings: Settings, username: str, password: str) -> bool:
    """Verify username and password using constant-time comparison."""
    if not settings.auth_enabled:
        return True
    u_ok = hmac.compare_digest(username.encode("utf-8"), settings.auth_username.encode("utf-8"))
    p_ok = hmac.compare_digest(password.encode("utf-8"), settings.auth_password.encode("utf-8"))
    return u_ok and p_ok


def parse_basic_auth(header_value: str | None) -> tuple[str, str] | None:
    """Extract (username, password) from an HTTP Basic Authorization header."""
    if not header_value:
        return None
    scheme, _, encoded = header_value.partition(" ")
    if scheme.lower() != "basic" or not encoded:
        return None
    try:
        decoded = base64.b64decode(encoded.strip(), validate=True).decode("utf-8")
    except Exception:
        return None
    if ":" not in decoded:
        return None
    username, password = decoded.split(":", 1)
    return username, password


def make_session_token(settings: Settings, now: int | None = None) -> str:
    """Create an HMAC-signed session token valid for SESSION_TTL_SECONDS."""
    exp = int(time.time() if now is None else now) + SESSION_TTL_SECONDS
    payload = f"{settings.auth_username}:{exp}".encode("utf-8")
    sig = hmac.new(_signing_key(settings), payload, hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def verify_session_token(settings: Settings, token: str | None, now: int | None = None) -> bool:
    """Validate signature and expiry of a signed session cookie token."""
    if not token or "." not in token or not settings.auth_enabled:
        return False
    exp_str, sig = token.split(".", 1)
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    cur = int(time.time() if now is None else now)
    if exp < cur:
        return False
    payload = f"{settings.auth_username}:{exp}".encode("utf-8")
    expected = hmac.new(_signing_key(settings), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def is_authenticated(settings: Settings, conn: HTTPConnection) -> bool:
    """Return True if auth is disabled or the HTTP/WebSocket connection is authenticated."""
    if not settings.auth_enabled:
        return True
    creds = parse_basic_auth(conn.headers.get("authorization"))
    if creds is not None and verify_credentials(settings, creds[0], creds[1]):
        return True
    return verify_session_token(settings, conn.cookies.get(SESSION_COOKIE))


def is_https_request(conn: HTTPConnection) -> bool:
    """Detect HTTPS directly or behind a reverse proxy (e.g. Hugging Face Spaces)."""
    proto = conn.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return proto == "https" or conn.url.scheme == "https"


LOGIN_HTML = """<!doctype html>
<html lang="en" class="dark">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Crypto Signal Engine — Sign In</title>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
      background: #0b0e14; color: #e2e8f0; font-family: system-ui, -apple-system, sans-serif;
    }
    .card {
      width: 100%; max-width: 360px; margin: 16px; padding: 24px;
      background: #121722; border: 1px solid #262e40; border-radius: 12px;
      box-shadow: 0 20px 50px rgba(0,0,0,.45);
    }
    h1 { margin: 0 0 6px; font-size: 18px; color: #f8fafc; }
    p { margin: 0 0 18px; font-size: 13px; color: #94a3b8; }
    label { display: block; margin-bottom: 12px; font-size: 12px; color: #cbd5e1; }
    input {
      width: 100%; margin-top: 6px; padding: 10px 12px; border-radius: 8px;
      border: 1px solid #2d374d; background: #0b0e14; color: #f8fafc; font-size: 14px;
    }
    input:focus { outline: none; border-color: #38bdf8; }
    button {
      width: 100%; margin-top: 8px; padding: 10px 14px; border: 0; border-radius: 8px;
      background: #0284c7; color: #fff; font-weight: 600; font-size: 14px; cursor: pointer;
    }
    button:hover { background: #0369a1; }
    .err { margin-top: 12px; font-size: 12px; color: #f87171; min-height: 16px; }
  </style>
</head>
<body>
  <form class="card" id="loginForm">
    <h1>Crypto Signal Engine</h1>
    <p>Sign in to view signals and manage paper trades.</p>
    <label>Username
      <input id="u" name="username" type="text" autocomplete="username" required autofocus>
    </label>
    <label>Password
      <input id="p" name="password" type="password" autocomplete="current-password" required>
    </label>
    <button type="submit">Sign in</button>
    <div class="err" id="err"></div>
  </form>
  <script>
    document.getElementById('loginForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const err = document.getElementById('err');
      err.textContent = '';
      const res = await fetch('/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          username: document.getElementById('u').value,
          password: document.getElementById('p').value,
        }),
      });
      if (res.ok) { location.reload(); return; }
      err.textContent = 'Invalid username or password.';
    });
  </script>
</body>
</html>
"""
