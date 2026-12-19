"""Single-password login, CSRF tokens and login rate limiting (spec §9)."""

from __future__ import annotations

import hmac
import secrets
import threading
import time

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import Request

_hasher = PasswordHasher()

SESSION_USER_KEY = "auth"
SESSION_CSRF_KEY = "csrf"
SESSION_MAX_AGE = 30 * 24 * 3600


def verify_password(password_hash: str, password: str) -> bool:
    if not password_hash or not password:
        return False
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def is_logged_in(request: Request) -> bool:
    data = request.session.get(SESSION_USER_KEY)
    return isinstance(data, dict) and data.get("ok") is True and data.get("exp", 0) > time.time()


def log_in(request: Request) -> None:
    request.session.clear()  # new session on login: no fixation
    request.session[SESSION_USER_KEY] = {"ok": True, "exp": int(time.time()) + SESSION_MAX_AGE}
    request.session[SESSION_CSRF_KEY] = secrets.token_urlsafe(32)


def log_out(request: Request) -> None:
    request.session.clear()


def csrf_token(request: Request) -> str:
    token = request.session.get(SESSION_CSRF_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        request.session[SESSION_CSRF_KEY] = token
    return token


def csrf_ok(request: Request, submitted: str | None) -> bool:
    expected = request.session.get(SESSION_CSRF_KEY)
    candidate = submitted or request.headers.get("x-csrf-token") or ""
    return bool(expected) and hmac.compare_digest(str(expected), candidate)


LOOPBACK = {"127.0.0.1", "::1"}
GLOBAL_KEY = "*"


def client_ip(request: Request) -> str:
    """Behind Cloudflare Tunnel -> Caddy every request arrives from loopback; the real
    visitor is in CF-Connecting-IP. Only trusted when the peer is loopback. The header
    can still be forged by anyone who reaches Caddy another way, which is why the
    limiter also keeps a global cap."""
    peer = request.client.host if request.client else "unknown"
    if peer in LOOPBACK:
        forwarded = request.headers.get("cf-connecting-ip", "").strip()
        if forwarded:
            return forwarded[:64]
    return peer


class LoginLimiter:
    """At most `max_failures` failed logins per client and `max_global` in total per
    `window` seconds. In-process memory is enough: the app runs as one uvicorn worker."""

    def __init__(self, max_failures: int = 5, window: int = 15 * 60, max_global: int = 30):
        self.max_failures = max_failures
        self.max_global = max_global
        self.window = window
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> list[float]:
        recent = [t for t in self._failures.get(key, []) if now - t < self.window]
        self._failures[key] = recent
        return recent

    def blocked_for(self, key: str) -> int:
        with self._lock:
            now = time.time()
            waits = []
            for k, limit in ((key, self.max_failures), (GLOBAL_KEY, self.max_global)):
                recent = self._recent(k, now)
                if len(recent) >= limit:
                    waits.append(int(self.window - (now - recent[0])) + 1)
            return max(waits, default=0)

    def fail(self, key: str) -> None:
        with self._lock:
            now = time.time()
            self._recent(key, now).append(now)
            self._recent(GLOBAL_KEY, now).append(now)

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
