"""v14 security helpers: client IP, in-memory rate limits, brute-force lockout, safe errors.

In-memory on purpose (one Render instance). Limits reset on deploy/restart, which is fine
for abuse protection. Nothing here logs tokens or secrets.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from collections import deque
from typing import Optional

LOGGER = logging.getLogger("hba.security")

ALLOWED_ORIGIN_REGEX = r"^https://((www\.)?hbabetting\.com|hba-betting(-[a-z0-9-]+)?\.vercel\.app)$"

_lock = threading.Lock()
_hits: dict = {}        # key -> deque[timestamps]
_fails: dict = {}       # key -> deque[timestamps] of failed auth attempts

# (window seconds, max requests) per bucket; applied per client IP unless noted.
PATH_LIMITS = [
    # prefix, bucket, window, limit
    ("/api/vip/chat", "chat", 60, 12),
    ("/api/vip/slip", "slip", 60, 8),
    ("/api/admin/", "admin", 60, 20),
    ("/api/insight", "ai_public", 60, 20),
    ("/analyze", "ai_public", 60, 20),
    ("/api/football/analyze", "analyze_public", 60, 30),
    ("/api/nba/analyze", "analyze_public", 60, 30),
    ("/football/", "analyze_public", 60, 30),
    ("/api/pay/checkout", "pay_checkout", 60, 6),
    ("/api/pay/webhook", "pay_webhook", 60, 240),
    ("/api/pay/", "pay", 60, 60),
    ("/api/vip/", "vip", 60, 90),
    ("/api/", "api", 60, 180),
]
AUTH_FAIL_WINDOW = 15 * 60
AUTH_FAIL_MAX = 12          # failed VIP/admin tokens per IP per 15 min before a lockout


def client_ip(request) -> str:
    fwd = request.headers.get("x-forwarded-for") or ""
    if fwd:
        return fwd.split(",")[0].strip()[:64]
    real = request.headers.get("x-real-ip")
    if real:
        return real.strip()[:64]
    return (request.client.host if request.client else "unknown")[:64]


def _anon(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:10]


def hit(bucket: str, key: str, window: int, limit: int) -> bool:
    """Record one request. Returns False when the limit is exceeded."""
    now = time.time()
    k = (bucket, key)
    with _lock:
        dq = _hits.setdefault(k, deque())
        while dq and now - dq[0] > window:
            dq.popleft()
        if len(dq) >= limit:
            return False
        dq.append(now)
        if len(_hits) > 20000:  # bound memory
            for old in list(_hits)[:5000]:
                _hits.pop(old, None)
    return True


def path_bucket(path: str) -> Optional[tuple[str, int, int]]:
    for prefix, bucket, window, limit in PATH_LIMITS:
        if path.startswith(prefix):
            return bucket, window, limit
    return None


def note_auth_failure(ip: str, kind: str) -> None:
    now = time.time()
    with _lock:
        dq = _fails.setdefault(ip, deque())
        while dq and now - dq[0] > AUTH_FAIL_WINDOW:
            dq.popleft()
        dq.append(now)
        n = len(dq)
    if n in (AUTH_FAIL_MAX, AUTH_FAIL_MAX * 3):
        LOGGER.warning("HBA-SEC auth_fail_lockout kind=%s ip=%s fails=%s", kind, _anon(ip), n)
        print(f"HBA-SEC auth_fail_lockout kind={kind} ip={_anon(ip)} fails={n}", flush=True)


def auth_locked(ip: str) -> bool:
    now = time.time()
    with _lock:
        dq = _fails.get(ip)
        if not dq:
            return False
        while dq and now - dq[0] > AUTH_FAIL_WINDOW:
            dq.popleft()
        return len(dq) >= AUTH_FAIL_MAX


_LEAKY = re.compile(r"(traceback|\bapi\b|quota|status code|errors?:|https?://|/[a-z_]+/[a-z_]+|key|token|secret|apikey|supabase|api-sports|x\.ai|\bfile\b|line \d+|errno|sql|postgres)", re.I)
GENERIC_ERROR = "No se pudo procesar la solicitud. Inténtalo de nuevo en un momento."


def safe_error(exc: Exception) -> str:
    """User-facing message: keep short Spanish validation messages, hide internals."""
    msg = str(exc or "").strip()
    if isinstance(exc, (ValueError, LookupError)) and msg and len(msg) <= 160 and not _LEAKY.search(msg):
        return msg
    LOGGER.warning("HBA-ERR %s: %s", type(exc).__name__, msg[:300])
    print(f"HBA-ERR {type(exc).__name__}: {msg[:300]}", flush=True)
    return GENERIC_ERROR


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "Cache-Control": "no-store",
}


def clean_text(text: Optional[str], limit: int) -> str:
    """Strip control characters and cap length of user/tool text."""
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", str(text or ""))
    return s[:limit]
