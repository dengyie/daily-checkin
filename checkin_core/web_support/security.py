"""Authentication, CSRF, CORS, rate-limiting, SSRF, and input hygiene for web API."""
from __future__ import annotations

import ipaddress
import os
import secrets
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

TOKEN_FILENAME = "web.token"
CSRF_FILENAME = "csrf.token"
WEB_PASSWORD_ENV = "DAILY_CHECKIN_WEB_PASSWORD"

_DEFAULT_ALLOWED_ORIGINS = (
    "http://127.0.0.1:8766,http://localhost:8766,"
    "http://check.example.com:8766,https://check.example.com,"
    "http://check.mangoqwq.com:8766,http://check-api.mangoqwq.com:8766,"
    "https://check.mangoqwq.com,https://check-api.mangoqwq.com,"
    "http://check.mangoqwq.com,http://check-api.mangoqwq.com"
)
CORS_ORIGINS_ENV = "DAILY_CHECKIN_WEB_ORIGINS"
CORS_ALLOW_METHODS = "GET, POST, OPTIONS"
CORS_ALLOW_HEADERS = "Authorization, Content-Type, X-CSRF-Token, X-DailyCheckin-Password"

_MAX_SITE_NAME_LEN = 120


def load_or_create_csrf(csrf_path: Path) -> str:
    """Read durable CSRF token across web process restarts, creating if absent."""
    try:
        token = csrf_path.read_text(encoding="utf-8").strip()
        if token:
            return token
    except FileNotFoundError:
        pass
    token = secrets.token_urlsafe(32)
    csrf_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(csrf_path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(token + "\n")
        finally:
            try:
                os.chmod(csrf_path, 0o600)
            except OSError:
                pass
    except FileExistsError:
        return csrf_path.read_text(encoding="utf-8").strip()
    return token


def load_or_create_token(token_path: Path) -> tuple[str, bool]:
    """Read the bearer token, creating it with 0600 permissions if absent."""
    try:
        token = token_path.read_text(encoding="utf-8").strip()
        if token:
            return token, False
    except FileNotFoundError:
        pass
    token = secrets.token_urlsafe(32)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(token_path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(token + "\n")
        finally:
            try:
                os.chmod(token_path, 0o600)
            except OSError:
                pass
    except FileExistsError:
        return token_path.read_text(encoding="utf-8").strip(), False
    return token, True


def web_password() -> str | None:
    val = os.environ.get(WEB_PASSWORD_ENV)
    if val is not None:
        val = val.strip()
    return val or None


def _constant_eq(a: str | None, b: str | None) -> bool:
    if a is None or b is None:
        return False
    return secrets.compare_digest(a, b)


def allowed_cors_origins() -> set[str]:
    raw = os.environ.get(CORS_ORIGINS_ENV, _DEFAULT_ALLOWED_ORIGINS)
    return {o.strip().rstrip("/") for o in raw.split(",") if o.strip()}


def _clean_site_name(raw: object | None) -> str:
    """Strip and length-check a site/task name."""
    name = str(raw or "").strip()
    if not name:
        raise ValueError("name required")
    if len(name) > _MAX_SITE_NAME_LEN:
        raise ValueError(f"name too long (>{_MAX_SITE_NAME_LEN} chars)")
    if any(ord(ch) < 32 for ch in name):
        raise ValueError("name contains control characters")
    return name


def include_cors_headers(handler) -> None:
    """Emit Access-Control-* headers for a request whose origin is allow-listed."""
    origin = handler.headers.get("Origin", "").strip().rstrip("/")
    if origin in allowed_cors_origins():
        handler.send_header("Access-Control-Allow-Origin", origin)
        handler.send_header("Vary", "Origin")


class _AuthRateLimiter:
    """Thread-safe per-IP sliding-window brute-force limiter for web auth."""

    def __init__(self, window_s: float = 60.0):
        self.window_s = window_s
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}

    @staticmethod
    def max_attempts() -> int:
        raw = os.environ.get("DAILY_CHECKIN_AUTH_RATE_LIMIT", "15").strip()
        try:
            return max(0, int(raw))
        except ValueError:
            return 15

    def is_limited(self, ip: str) -> bool:
        limit = self.max_attempts()
        if limit <= 0:
            return False
        now = time.monotonic()
        cutoff = now - self.window_s
        with self._lock:
            stamps = [t for t in self._failures.get(ip, []) if t >= cutoff]
            if stamps:
                self._failures[ip] = stamps
            else:
                self._failures.pop(ip, None)
            return len(stamps) >= limit

    def record_failure(self, ip: str) -> None:
        if self.max_attempts() <= 0:
            return
        now = time.monotonic()
        cutoff = now - self.window_s
        with self._lock:
            stamps = [t for t in self._failures.get(ip, []) if t >= cutoff]
            stamps.append(now)
            self._failures[ip] = stamps

    def reset(self, ip: str) -> None:
        with self._lock:
            self._failures.pop(ip, None)


def _validate_ai_test_url(base_url: str, *, stored_url: str = "") -> None:
    """Validate `/api/ai/test` target URL against SSRF & unsafe schemes/ports."""
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("AI Base URL 必须为合法的 http/https 地址")
    host = parsed.hostname.strip().lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if port in (9222, 9777, 19777, 19778):
        raise ValueError("禁止访问受保护的本地调试/调度端口")

    allow_local = os.environ.get("DAILY_CHECKIN_ALLOW_LOCAL_AI_TEST", "").strip() == "1"
    is_stored = bool(stored_url and base_url.rstrip("/") == stored_url.rstrip("/"))
    if host in ("localhost", "::1") or host.endswith(".localhost"):
        if not (allow_local or is_stored):
            raise ValueError("禁止探测本地回环地址")
        return

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return

    for _fam, _type, _proto, _canon, sockaddr in infos:
        ip_str = sockaddr[0].split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
            raise ValueError(f"禁止访问受限/元数据地址 ({ip})")
        if ip.is_loopback and not (allow_local or is_stored):
            raise ValueError("禁止探测本地回环地址")
