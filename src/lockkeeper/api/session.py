"""Signed session cookies: `username|issued_at|hmac`, valid for twelve hours."""

from __future__ import annotations

import hashlib
import hmac

COOKIE = "lk_session"
MAX_AGE_S = 43_200
SEPARATOR = "|"


def _mac(username: str, issued_at: str, secret: bytes) -> str:
    message = f"{username}{SEPARATOR}{issued_at}".encode()
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def sign(username: str, secret: bytes, now_s: int) -> str:
    """Return the cookie value for `username` issued at `now_s` (epoch seconds).

    Raises:
        ValueError: The username contains `'|'`, which would make the value ambiguous.
    """
    if SEPARATOR in username:
        raise ValueError(f"a username cannot contain {SEPARATOR!r}")
    issued_at = str(int(now_s))
    return f"{username}{SEPARATOR}{issued_at}{SEPARATOR}{_mac(username, issued_at, secret)}"


def verify(cookie: str, secret: bytes, now_s: int) -> str | None:
    """Return the username a cookie proves, or None if it is forged, malformed or expired."""
    parts = cookie.split(SEPARATOR)
    if len(parts) != 3:
        return None
    username, issued_at, mac = parts
    if not username or not issued_at.isascii() or not issued_at.isdigit():
        return None
    if not hmac.compare_digest(mac.encode(), _mac(username, issued_at, secret).encode()):
        return None
    age = int(now_s) - int(issued_at)
    if age < 0 or age > MAX_AGE_S:
        return None
    return username
