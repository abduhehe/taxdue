"""Single-user password gate with HMAC-signed session cookies and login throttling."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
from collections import defaultdict, deque

from fastapi import Request, Response

from app.config import Settings

SESSION_COOKIE_NAME = "taxdue_session"
_MAX_ATTEMPTS = 10
_WINDOW_SECONDS = 60.0


class LoginRateLimiter:
    """In-memory sliding-window throttle for failed login attempts per client IP."""

    def __init__(self, max_attempts: int = _MAX_ATTEMPTS, window_seconds: float = _WINDOW_SECONDS) -> None:
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds
        self._failures: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque[float]:
        bucket = self._failures[key]
        cutoff = now - self._window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        return bucket

    def is_blocked(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            return len(self._prune(key, now)) >= self._max_attempts

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            bucket = self._prune(key, now)
            bucket.append(now)

    def clear(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


def _sign(payload_b64: str, secret_key: str) -> str:
    digest = hmac.new(secret_key.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def create_session_token(settings: Settings) -> str:
    payload = {
        "u": "owner",
        "exp": int(time.time()) + settings.session_max_age_seconds,
        "pw": hashlib.sha256(settings.app_password.encode("utf-8")).hexdigest()[:12],
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = _sign(payload_b64, settings.secret_key)
    return f"{payload_b64}.{sig}"


def verify_session_token(token: str | None, settings: Settings) -> bool:
    if not token or "." not in token:
        return False
    parts = token.split(".", 1)
    if len(parts) != 2:
        return False
    payload_b64, provided_sig = parts
    expected_sig = _sign(payload_b64, settings.secret_key)
    if not hmac.compare_digest(provided_sig, expected_sig):
        return False
    try:
        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, json.JSONDecodeError):
        return False
    if not isinstance(payload, dict):
        return False
    if int(payload.get("exp", 0)) < int(time.time()):
        return False
    expected_pw_fp = hashlib.sha256(settings.app_password.encode("utf-8")).hexdigest()[:12]
    return hmac.compare_digest(str(payload.get("pw", "")), expected_pw_fp)


def verify_password(candidate: str, configured: str) -> bool:
    if not configured:
        return True
    return hmac.compare_digest(candidate.encode("utf-8"), configured.encode("utf-8"))


def is_authenticated(request: Request, settings: Settings) -> bool:
    if not settings.auth_enabled:
        return True
    token = request.cookies.get(SESSION_COOKIE_NAME)
    return verify_session_token(token, settings)


def set_session_cookie(response: Response, settings: Settings) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=create_session_token(settings),
        max_age=settings.session_max_age_seconds,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").strip()
    if forwarded:
        return forwarded.split(",", 1)[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"
