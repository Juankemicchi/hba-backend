"""v19: free ESPN public feeds used to keep NBA data current.

- Recent games: BigBalls (primary, matches official box scores) sometimes lags a few
  days. ESPN's public athlete game log fills any game newer than BigBalls' latest one.
- Market lines: ESPN's public prop feed (DraftKings lines) gives the real sportsbook
  line per player and market for the player's next game. Only the line is used; the
  feed does not label which price is over/under, so no odds are shown from it.

No API key. Every call is cached in memory and all failures return empty results, so
the analyzer always falls back to BigBalls only.
"""

from __future__ import annotations

import re
import threading
import time
import unicodedata
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import requests

ET = ZoneInfo("America/New_York")
SITE = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
WEB = "https://site.web.api.espn.com/apis"
CORE = "https://sports.core.api.espn.com/v2/sports/basketball/leagues/nba"
UA = {"User-Agent": "Mozilla/5.0 (HBA stats)", "Accept": "application/json"}

TTL_GAMELOG = 15 * 60
TTL_IDS = 7 * 24 * 3600
TTL_SCOREBOARD = 15 * 60
TTL_PROPS = 20 * 60

_cache: dict = {}
_lock = threading.Lock()

# Standard NBA abbreviations (chart labels) for every name variant we see.
NBA_ABBR = {
    "atlanta hawks": "ATL", "boston celtics": "BOS", "brooklyn nets": "BKN",
    "charlotte hornets": "CHA", "chicago bulls": "CHI", "cleveland cavaliers": "CLE",
    "dallas mavericks": "DAL", "denver nuggets": "DEN", "detroit pistons": "DET",
    "golden state warriors": "GSW", "houston rockets": "HOU", "indiana pacers": "IND",
    "la clippers": "LAC", "los angeles clippers": "LAC", "los angeles lakers": "LAL",
    "memphis grizzlies": "MEM", "miami heat": "MIA", "milwaukee bucks": "MIL",
    "minnesota timberwolves": "MIN", "new orleans pelicans": "NOP", "new york knicks": "NYK",
    "oklahoma city thunder": "OKC", "orlando magic": "ORL", "philadelphia 76ers": "PHI",
    "phoenix suns": "PHX", "portland trail blazers": "POR", "sacramento kings": "SAC",
    "san antonio spurs": "SAS", "toronto raptors": "TOR", "utah jazz": "UTA",
    "washington wizards": "WAS",
}
# ESPN short codes -> standard ones.
ESPN_TO_STD = {"GS": "GSW", "NO": "NOP", "NY": "NYK", "SA": "SAS", "UTAH": "UTA", "WSH": "WAS"}

# ESPN prop type name -> HBA market key.
PROP_TYPES = {
    "total points": "PTS",
    "total rebounds": "REB",
    "total assists": "AST",
    "total points, rebounds, and assists": "PRA",
    "total points and rebounds": "PR",
    "total points and assists": "PA",
    "total assists and rebounds": "RA",
    "total 3-point field goals": "FG3M",
    "total steals": "STL",
    "total blocks": "BLK",
    "total turnovers": "TO",
}


def team_abbr(name) -> Optional[str]:
    if not name:
        return None
    s = str(name).strip()
    if s.upper() in ESPN_TO_STD:
        return ESPN_TO_STD[s.upper()]
    if 2 <= len(s) <= 4 and s.isupper():
        return s
    return NBA_ABBR.get(s.lower())


def _norm(name: str) -> str:
    s = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode()
    s = re.sub(r"\b(jr|sr|ii|iii|iv)\b\.?", " ", s.lower())
    return re.sub(r"[^a-z]+", "", s)


def _get(url: str, params=None, ttl: int = 600, force: bool = False):
    key = url + "?" + "&".join(f"{k}={v}" for k, v in sorted((params or {}).items()))
    now = time.time()
    with _lock:
        item = _cache.get(key)
    if item and not force and now - item[0] < ttl:
        return item[1]
    try:
        r = requests.get(url, params=params, headers=UA, timeout=8)
        if r.status_code == 404:
            # e.g. no props posted yet for that game: remember the miss for this TTL
            with _lock:
                _cache[key] = (now, {})
            return {}
        if r.status_code != 200:
            raise ValueError(f"http {r.status_code}")
        data = r.json()
    except Exception as exc:
        _log_fail(url, exc)
        return item[1] if item else None
    with _lock:
        _cache[key] = (now, data)
        if len(_cache) > 600:
            for k, _v in sorted(_cache.items(), key=lambda kv: kv[1][0])[:150]:
                _cache.pop(k, None)
    return data


_fail_log: dict = {}


def _log_fail(url: str, exc) -> None:
    host = url.split("/")[2] if "//" in url else url
    now = time.time()
    if now - _fail_log.get(host, 0) > 600:
        _fail_log[host] = now
        print(f"HBA-ESPN fail host={host} err={str(exc)[:120]}", flush=True)


def _roster_athlete_id(name: str, team_name: Optional[str]) -> Optional[str]:
    abbr = team_abbr(team_name)
    if not abbr:
        return None
    espn_code = {v: k for k, v in ESPN_TO_STD.items()}.get(abbr, abbr).lower()
    data = _get(f"{SITE}/teams/{espn_code}/roster", None, ttl=12 * 3600)
    target = _norm(name)
    for a in (data or {}).get("athletes") or []:
        if _norm(a.get("displayName") or a.get("fullName")) == target:
            return str(a.get("id"))
    return None


def find_athlete_id(name: str, team_name: Optional[str] = None) -> Optional[str]:
    """ESPN athlete id: team roster first (site API), then ESPN search."""
    try:
        rid = _roster_athlete_id(name, team_name)
    except Exception:
        rid = None
    if rid:
        return rid
    return _search_athlete_id(name)


def _search_athlete_id(name: str) -> Optional[str]:
    """ESPN athlete id for an NBA player name (exact normalized match preferred)."""
    target = _norm(name)
    if not target:
        return None
    data = _get(f"{WEB}/search/v2", {"query": name, "limit": 10, "type": "player"}, ttl=TTL_IDS)
    best = None
    for block in (data or {}).get("results") or []:
        for item in block.get("contents") or []:
            if item.get("defaultLeagueSlug") != "nba":
                continue
            m = re.search(r"~a:(\d+)", item.get("uid") or "")
            if not m:
                continue
            if _norm(item.get("displayName")) == target:
                return m.group(1)
            if best is None and target in _norm(item.get("displayName")):
                best = m.group(1)
    return best


def _et_date(iso: str) -> Optional[str]:
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        return dt.astimezone(ET).date().isoformat()
    except (TypeError, ValueError):
        return None


def _f(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def recent_games(athlete_id: str, force: bool = False) -> list[dict]:
    """Regular-season + playoff games (newest first) in BigBalls' raw gamelog shape."""
    if not athlete_id:
        return []
    data = _get(f"{WEB}/common/v3/sports/basketball/nba/athletes/{athlete_id}/gamelog", None,
                ttl=TTL_GAMELOG, force=force)
    if not data:
        return []
    names = data.get("names") or []
    idx = {n: i for i, n in enumerate(names)}
    events = data.get("events") or {}
    out = []
    for st in data.get("seasonTypes") or []:
        label = (st.get("displayName") or "").lower()
        if "preseason" in label or "all-star" in label:
            continue
        post = "postseason" in label or "playoff" in label
        for cat in st.get("categories") or []:
            for row in cat.get("events") or []:
                ev = events.get(str(row.get("eventId"))) or {}
                stats = row.get("stats") or []
                if not ev or not stats:
                    continue

                def g(key):
                    i = idx.get(key)
                    return stats[i] if i is not None and i < len(stats) else None

                fg3 = str(g("threePointFieldGoalsMade-threePointFieldGoalsAttempted") or "0-0").split("-")[0]
                opp = ev.get("opponent") or {}
                out.append({
                    "date": _et_date(ev.get("gameDate")),
                    "opponent": opp.get("displayName") or opp.get("abbreviation"),
                    "abbr": ESPN_TO_STD.get(opp.get("abbreviation"), opp.get("abbreviation")),
                    "pts": _f(g("points")),
                    "reb": _f(g("totalRebounds")),
                    "ast": _f(g("assists")),
                    "fg3m": _f(fg3),
                    "min_played": _f(g("minutes")),
                    "stl": _f(g("steals")),
                    "blk": _f(g("blocks")),
                    "turnovers": _f(g("turnovers")),
                    "postseason": post,
                    "is_home": ev.get("atVs") == "vs",
                    "source": "espn",
                    "espn_event": str(row.get("eventId")),
                })
    out = [r for r in out if r.get("date")]
    out.sort(key=lambda r: r["date"], reverse=True)
    return out


def _scoreboard(date_et: str):
    return _get(f"{SITE}/scoreboard", {"dates": date_et.replace("-", "")}, ttl=TTL_SCOREBOARD)


def next_event_for_team(team_name: str) -> Optional[dict]:
    """Today's or the next scheduled game (ET dates, up to 2 days ahead) for a team."""
    abbr = team_abbr(team_name)
    if not abbr:
        return None
    today = datetime.now(ET).date()
    for delta in (0, 1, 2):
        day = (today + timedelta(days=delta)).isoformat()
        sb = _scoreboard(day) or {}
        for ev in sb.get("events") or []:
            comp = (ev.get("competitions") or [{}])[0]
            state = ((ev.get("status") or {}).get("type") or {}).get("state")
            teams = comp.get("competitors") or []
            codes = {ESPN_TO_STD.get((t.get("team") or {}).get("abbreviation"), (t.get("team") or {}).get("abbreviation")) for t in teams}
            if abbr in codes and state == "pre":
                opp = [t for t in teams if ESPN_TO_STD.get((t.get("team") or {}).get("abbreviation"), (t.get("team") or {}).get("abbreviation")) != abbr]
                return {
                    "event_id": str(ev.get("id")),
                    "date": ev.get("date"),
                    "name": ev.get("name"),
                    "opponent": ((opp[0].get("team") or {}).get("displayName")) if opp else None,
                }
    return None


def market_lines(athlete_id: str, team_name: str) -> dict:
    """{'lines': {PTS: 33.5, ...}, 'event': {...}, 'source': 'DraftKings'} or {}."""
    if not athlete_id or not team_name:
        return {}
    ev = next_event_for_team(team_name)
    if not ev:
        return {}
    eid = ev["event_id"]
    data = _get(f"{CORE}/events/{eid}/competitions/{eid}/odds/100/propBets", {"limit": 1000}, ttl=TTL_PROPS)
    if not data:
        return {}
    lines: dict = {}
    needle = f"/athletes/{athlete_id}?"
    for item in data.get("items") or []:
        ref = ((item.get("athlete") or {}).get("$ref") or "")
        if needle not in ref:
            continue
        key = PROP_TYPES.get(((item.get("type") or {}).get("name") or "").strip().lower())
        if not key or key in lines:
            continue
        target = ((item.get("current") or {}).get("target") or {}).get("value")
        if target is None:
            target = ((item.get("odds") or {}).get("total") or {}).get("value")
        try:
            val = float(target)
        except (TypeError, ValueError):
            continue
        if val > 0:
            lines[key] = val
    if not lines:
        return {}
    return {"lines": lines, "event": ev, "source": "DraftKings"}
