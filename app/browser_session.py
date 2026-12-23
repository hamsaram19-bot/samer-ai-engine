"""Signed, HttpOnly browser sessions for the private SAMER dashboard."""
from __future__ import annotations

import hashlib
import hmac
import time

SESSION_COOKIE_NAME = "samer_session"
SESSION_TTL_SECONDS = 30 * 24 * 60 * 60


def issue_session_cookie_value(internal_token: str, now: int | None = None) -> str:
    issued = int(time.time() if now is None else now)
    expires = issued + SESSION_TTL_SECONDS
    message = f"samer-dashboard-session:v1:{expires}".encode("ascii")
    signature = hmac.new(internal_token.encode("ascii"), message, hashlib.sha256).hexdigest()
    return f"v1.{expires}.{signature}"


def verify_session_cookie_value(internal_token: str, value: str | None, now: int | None = None) -> bool:
    if not isinstance(value, str) or not internal_token or not internal_token.isascii():
        return False
    try:
        version, expires_text, supplied = value.split(".", 2)
        expires = int(expires_text)
    except (ValueError, TypeError):
        return False
    current = int(time.time() if now is None else now)
    if version != "v1" or expires <= current or expires > current + SESSION_TTL_SECONDS:
        return False
    expected = issue_session_cookie_value(internal_token, expires - SESSION_TTL_SECONDS).rsplit(".", 1)[1]
    return hmac.compare_digest(supplied, expected)
