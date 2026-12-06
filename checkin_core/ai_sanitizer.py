from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse, urlunparse

# Compiled regex patterns for redaction (re.IGNORECASE)
_RE_BEARER = re.compile(r"Bearer\s+[a-zA-Z0-9_\-\.\+\/=]{6,}", re.IGNORECASE)
_RE_BASIC_AUTH = re.compile(r"Basic\s+[a-zA-Z0-9_\-\.\+\/=]{6,}", re.IGNORECASE)
_RE_JWT = re.compile(r"eyJ[a-zA-Z0-9_\-]{6,}\.[a-zA-Z0-9_\-]{3,}\.[a-zA-Z0-9_\-]+")
_RE_SK_TOKEN = re.compile(r"\bsk-[a-zA-Z0-9_\-]{16,}\b")
_RE_GH_TOKEN = re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[a-zA-Z0-9]{20,}\b")
_RE_TG_BOT = re.compile(r"\bbot\d{6,}:[a-zA-Z0-9_\-]{20,}\b")
_RE_COOKIE_HEADER = re.compile(r"(?im)\b(Set-Cookie|Cookie)\s*:\s*[^\r\n]+")
_RE_JSON_SECRET = re.compile(
    r'(?i)("(?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|secret|password|passwd|pwd|auth|cookie|session)"\s*:\s*)"[^"]*"'
)
_RE_CRED_KV = re.compile(
    r'(?i)(token|key|secret|password|passwd|pwd|auth|cookie|session)[=:]\s*(?!\[[A-Z_]*REDACTED\])["\']?[^\s"\'&;,]{6,}["\']?'
)
_RE_EMAIL = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")
_RE_UID = re.compile(r"(?i)\b(uid|user_?id)\b[=:]\s*\d{4,}")
_RE_CN_MOBILE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")


class EvidenceSanitizer:
    """Zero-leakage evidence sanitizer. Redacts credentials, tokens, PII from error logs."""

    @classmethod
    def sanitize_text(cls, text: str, max_length: int = 400) -> str:
        if not text:
            return ""
        s = text
        s = _RE_BEARER.sub("Bearer [REDACTED]", s)
        s = _RE_BASIC_AUTH.sub("Basic [REDACTED]", s)
        s = _RE_JWT.sub("[JWT_REDACTED]", s)
        s = _RE_SK_TOKEN.sub("[SK_REDACTED]", s)
        s = _RE_GH_TOKEN.sub("[GH_REDACTED]", s)
        s = _RE_TG_BOT.sub("bot[TG_REDACTED]", s)
        s = _RE_COOKIE_HEADER.sub(r"\1: [REDACTED]", s)
        s = _RE_JSON_SECRET.sub(r'\1"[REDACTED]"', s)
        s = _RE_CRED_KV.sub(r"\1=[REDACTED]", s)
        s = _RE_EMAIL.sub("[EMAIL_REDACTED]", s)
        s = _RE_UID.sub(r"\1=[UID_REDACTED]", s)
        s = _RE_CN_MOBILE.sub("[PHONE_REDACTED]", s)
        # Bounded truncation to protect prompt token budget
        if len(s) > max_length:
            s = s[:max_length] + "…[truncated]"
        return s

    @classmethod
    def sanitize_url(cls, url: str) -> str:
        raw = str(url or "").strip()
        if not raw:
            return ""
        try:
            parsed = urlparse(raw)
            if parsed.scheme and parsed.netloc:
                # Strip userinfo, query params (may carry ?token=/ticket=), and fragment
                netloc = parsed.netloc.rsplit("@", 1)[-1]
                clean = urlunparse((parsed.scheme, netloc, parsed.path, "", "", ""))
                return cls.sanitize_text(clean, max_length=240)
        except Exception:
            pass
        return cls.sanitize_text(raw, max_length=240)

    @classmethod
    def sanitize_task_context(cls, raw_ctx: dict[str, Any]) -> dict[str, Any]:
        """Convert a task failure object or dict into a safe, credential-free prompt payload."""
        site_name = str(raw_ctx.get("name") or raw_ctx.get("site") or "").strip()
        url = cls.sanitize_url(str(raw_ctx.get("url") or ""))
        adapter = str(raw_ctx.get("adapter") or raw_ctx.get("kind") or "").strip()
        stage = cls.sanitize_text(str(raw_ctx.get("stage") or "").strip(), max_length=80)
        reason = cls.sanitize_text(str(raw_ctx.get("reason") or "").strip(), max_length=120)
        raw_detail = str(raw_ctx.get("detail") or raw_ctx.get("error") or "")

        try:
            elapsed_s = round(float(raw_ctx.get("elapsed_s", 0)), 1)
        except (ValueError, TypeError):
            elapsed_s = 0.0

        try:
            historical_failures = int(raw_ctx.get("historical_failures", 0))
        except (ValueError, TypeError):
            historical_failures = 0

        return {
            "site": site_name,
            "url": url,
            "adapter": adapter,
            "stage": stage,
            "reason": reason,
            "detail": cls.sanitize_text(raw_detail),
            "elapsed_s": elapsed_s,
            "historical_failures": historical_failures,
        }
