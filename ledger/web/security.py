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


class LoginLimiter:
    """At most `max_failures` failed logins per client per `window` seconds. In-process
    memory is enough: the app runs as one uvicorn worker."""

    def __init__(self, max_failures: int = 5, window: int = 15 * 60):
        self.max_failures = max_failures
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
            recent = self._recent(key, now)
            if len(recent) < self.max_failures:
                return 0
            return int(self.window - (now - recent[0])) + 1

    def fail(self, key: str) -> None:
        with self._lock:
            self._recent(key, time.time()).append(time.time())

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
