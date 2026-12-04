"""v14 API usage policy (API-Football Pro: 7,500 calls/day, resets 19:00 Bogotá).

Single source of truth for the daily budget split, per-user chat limits, cache TTLs
and alert thresholds. Exposed (read-only) at GET /api/admin/usage.
Documented in football-plan/API-USAGE.md.
"""

from __future__ import annotations

import hashlib
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

BOGOTA = ZoneInfo("America/Bogota")
DAILY_LIMIT = 7500
PLAN_EXPIRES = "2026-12-17"

# Daily budget split (calls). Sum = DAILY_LIMIT. Enforced by the existing quota guard +
# per-cycle caps (football_module.begin_call_cycle) and the per-user limits below.
BUDGET = {
    "card_build": 3000,     # midnight full odds-first scan + morning top-up (CARD_BUILD_CALL_CAP 1500 x2)
    "chat": 2500,           # Chat VIP league analyses / match analysis cards (450 max per request)
    "grading": 800,         # overnight + post-match grading (80/cycle)
    "dashboard": 900,       # public stats pages (/api/football/*), cached
    "keepalive": 0,         # /health never calls API-Football (/status is free)
    "safety_reserve": 300,  # QUOTA_CACHE_ONLY: below this only cache is served
}

# Per VIP user per Bogotá day.
CHAT_LIMITS = {
    "messages_soft": 80,     # warn in the answer
    "messages_hard": 150,    # refuse politely
    "league_analyses_soft": 20,
    "league_analyses_hard": 40,   # league_analysis / match card tool calls that may spend API calls
    "slip_analyses_hard": 40,
}

CACHE_TTLS = {
    "fixture_list_day": "3 h (FIXTURE_LIST_TTL)",
    "slate_and_odds": "45 min (SLATE_TTL)",
    "team_15_game_samples": "per team per day (_team_hist) + API cache CACHE_TTL_STABLE",
    "chat_fixture_analysis": "45 min (fxr|/fxs| keys)",
    "history_memo": "60 s",
    "app_notifications": "60 s",
}

ALERTS = {"warn_pct": 70, "critical_pct": 90}

_lock = threading.Lock()
_counters: dict = {}      # (day, user_hash, kind) -> n
_alerted: dict = {}       # day -> set(levels)


def _day() -> str:
    # The API-Football day resets at 19:00 Bogotá, but per-user limits use the calendar day.
    return datetime.now(BOGOTA).date().isoformat()


def _uh(user_key: str) -> str:
    return hashlib.sha256((user_key or "anon").encode()).hexdigest()[:12]


def count(user_key: str, kind: str, inc: int = 1) -> int:
    k = (_day(), _uh(user_key), kind)
    with _lock:
        _counters[k] = _counters.get(k, 0) + inc
        if len(_counters) > 50000:
            today = _day()
            for old in [x for x in _counters if x[0] != today]:
                _counters.pop(old, None)
        return _counters[k]


def peek(user_key: str, kind: str) -> int:
    with _lock:
        return _counters.get((_day(), _uh(user_key), kind), 0)


def check_alert(used: int, limit: int = DAILY_LIMIT) -> None:
    """Log one warning per level per day when daily API-Football use crosses 70% / 90%."""
    if not limit:
        return
    pct = 100.0 * used / limit
    day = _day()
    for level, thr in (("critical", ALERTS["critical_pct"]), ("warn", ALERTS["warn_pct"])):
        if pct >= thr:
            with _lock:
                done = _alerted.setdefault(day, set())
                if level in done:
                    return
                done.add(level)
            print(f"HBA-USAGE-ALERT level={level} used={used}/{limit} ({pct:.0f}%)", flush=True)
            return


def policy_snapshot() -> dict:
    today = _day()
    with _lock:
        users = {}
        for (d, uh, kind), n in _counters.items():
            if d == today:
                users.setdefault(uh, {})[kind] = n
    days_left = (datetime.fromisoformat(PLAN_EXPIRES).date() - datetime.now(BOGOTA).date()).days
    return {
        "daily_limit": DAILY_LIMIT,
        "reset": "19:00 America/Bogota",
        "budget_split": BUDGET,
        "chat_limits_per_user_per_day": CHAT_LIMITS,
        "cache_ttls": CACHE_TTLS,
        "alerts": ALERTS,
        "chat_usage_today": {"users": len(users), "by_user_hash": users},
        "plan": {
            "provider_plan": "API-Football Pro",
            "expires": PLAN_EXPIRES,
            "days_left": days_left,
            "action": "Renovar antes del 17-dic. Si no se renueva, el plan gratuito (100 llamadas/día) no alcanza para la "
                      "tarjeta diaria: el backend pasaría a solo caché. Renovar Pro (o Ultra si el chat crece).",
        },
    }
