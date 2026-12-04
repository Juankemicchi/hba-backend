import json
import math
import os
import time
from pathlib import Path

import pandas as pd
import requests

try:
    import nba_espn
except Exception:  # pragma: no cover - optional freshness source
    nba_espn = None

API_KEY = os.getenv("BIGBALLS_API_KEY", "")
BASE_URL = "https://api.bigballsdata.com/v1"
CACHE_FILE = Path(os.getenv("NBA_CACHE_FILE", "/tmp/hba_nba_cache.json"))
CACHE_TTL_STABLE = 12 * 60 * 60
CACHE_TTL_LIVE = 30 * 60
FORCE_MIN_GAP = 5 * 60  # 'Actualizar' bypasses the cache at most once per player per 5 min
_last_force = {}

_memory_cache = {}

NBA_MARKETS = [
    ("PTS", "Puntos", 20.5),
    ("REB", "Rebotes", 6.5),
    ("AST", "Asistencias", 5.5),
    ("PRA", "PRA", 32.5),
    ("PR", "PR", 26.5),
    ("PA", "PA", 25.5),
    ("RA", "RA", 11.5),
    ("FG3M", "Triples", 2.5),
    ("STL", "Robos", 1.5),
    ("BLK", "Tapones", 0.5),
    ("TO", "Pérdidas", 2.5),
    ("MIN", "Minutos", 32.5),
    ("DD", "Double-Double", 0.5),
    ("TD", "Triple-Double", 0.5),
]
NBA_LABELS = {k: label for k, label, _ in NBA_MARKETS}
DEFAULT_LINES = {k: default for k, _label, default in NBA_MARKETS}

CURRENT_NBA_TEAMS = {
    "Atlanta Hawks", "Boston Celtics", "Brooklyn Nets", "Charlotte Hornets",
    "Chicago Bulls", "Cleveland Cavaliers", "Dallas Mavericks", "Denver Nuggets",
    "Detroit Pistons", "Golden State Warriors", "Houston Rockets", "Indiana Pacers",
    "LA Clippers", "Los Angeles Clippers", "Los Angeles Lakers", "Memphis Grizzlies",
    "Miami Heat", "Milwaukee Bucks", "Minnesota Timberwolves", "New Orleans Pelicans",
    "New York Knicks", "Oklahoma City Thunder", "Orlando Magic", "Philadelphia 76ers",
    "Phoenix Suns", "Portland Trail Blazers", "Sacramento Kings", "San Antonio Spurs",
    "Toronto Raptors", "Utah Jazz", "Washington Wizards",
}

POPULAR_TEAM_NAMES = [
    "Los Angeles Lakers",
    "Boston Celtics",
    "Golden State Warriors",
    "New York Knicks",
    "Dallas Mavericks",
    "Miami Heat",
    "Denver Nuggets",
    "Milwaukee Bucks",
    "Oklahoma City Thunder",
    "Minnesota Timberwolves",
    "Philadelphia 76ers",
    "San Antonio Spurs",
]


def _headers():
    return {"Authorization": f"Bearer {os.getenv('BIGBALLS_API_KEY', API_KEY)}"}


def _cache_key(path, params):
    items = "&".join(f"{k}={params[k]}" for k in sorted(params or {}))
    return f"{path}?{items}"


def _read_file_cache():
    try:
        if CACHE_FILE.exists():
            return json.loads(CACHE_FILE.read_text())
    except Exception:
        pass
    return {}


STALE_KEEP = 24 * 60 * 60  # expired entries stay usable as a fallback when the source fails


def _write_file_cache(store):
    try:
        now = time.time()
        store = {k: v for k, v in store.items() if now - v.get("ts", 0) < max(v.get("ttl", CACHE_TTL_STABLE), STALE_KEEP)}
        CACHE_FILE.write_text(json.dumps(store))
    except Exception:
        pass


def _cache_get(key, allow_stale=False):
    now = time.time()
    item = _memory_cache.get(key)
    if item and (allow_stale or now - item.get("ts", 0) < item.get("ttl", 0)):
        return item.get("data")
    store = _read_file_cache()
    item = store.get(key)
    if item and (allow_stale or now - item.get("ts", 0) < item.get("ttl", 0)):
        _memory_cache[key] = item
        return item.get("data")
    return None


def _cache_set(key, data, ttl):
    item = {"ts": time.time(), "ttl": ttl, "data": data}
    _memory_cache[key] = item
    store = _read_file_cache()
    store[key] = item
    _write_file_cache(store)


class UpstreamError(Exception):
    """The NBA stats source (BigBalls) is unavailable: rate limit, outage or timeout."""

    def __init__(self, reason: str, status: int = 0):
        super().__init__(reason)
        self.reason = reason
        self.status = status


UPSTREAM_MSG = "No se pudo conectar con la fuente de datos, intenta de nuevo en unos minutos."

# v19b: BigBalls' free plan is ~1,000 requests/day. Count our calls, keep a share for people
# (background slate/grading may use at most BG_DAILY_CAP) and, after a 429, stop calling for
# a while and serve cached/ESPN data instead of failing every request.
BG_DAILY_CAP = int(os.getenv("NBA_BG_DAILY_CAP", "450"))
_budget = {"day": None, "n": 0, "bg": 0, "blocked_until": 0.0, "last_429": None}
_mode = __import__("threading").local()


def set_mode(name: str):
    _mode.value = name or "user"


def get_mode() -> str:
    return getattr(_mode, "value", None) or "user"


class background:  # context manager: calls made inside count against the background share
    def __enter__(self):
        self._prev = get_mode()
        set_mode("background")

    def __exit__(self, *exc):
        set_mode(self._prev)


def usage_snapshot() -> dict:
    return {"day": _budget["day"], "calls": _budget["n"], "background_calls": _budget["bg"],
            "bg_cap": BG_DAILY_CAP, "blocked_for_s": max(0, int(_budget["blocked_until"] - time.time())),
            "last_429": _budget["last_429"]}


def _count_call():
    day = time.strftime("%Y-%m-%d", time.gmtime())
    if _budget["day"] != day:
        _budget.update({"day": day, "n": 0, "bg": 0})
    _budget["n"] += 1
    if get_mode() == "background":
        _budget["bg"] += 1
    if _budget["n"] % 50 == 0:
        print(f"HBA-NBA-USAGE calls_today={_budget['n']} background={_budget['bg']}", flush=True)


def api_get(path: str, params=None, ttl: int = CACHE_TTL_STABLE, force: bool = False):
    key_val = os.getenv("BIGBALLS_API_KEY", API_KEY)
    if not key_val:
        raise UpstreamError("sin credenciales de la fuente NBA")
    clean = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
    key = _cache_key(path, clean)
    cached = None if force else _cache_get(key)
    if cached is not None:
        return cached

    def fail(reason, status=0):
        stale = _cache_get(key, allow_stale=True)
        if stale is not None:
            print(f"HBA-NBA stale-served path={path} reason={reason}", flush=True)
            return stale
        raise UpstreamError(reason, status)

    if time.time() < _budget["blocked_until"]:
        return fail("rate-limit cooldown", 429)
    if get_mode() == "background" and _budget["bg"] >= BG_DAILY_CAP:
        return fail("background budget used", 429)
    _count_call()
    try:
        response = requests.get(
            f"{BASE_URL}{path}",
            headers={"Authorization": f"Bearer {key_val}"},
            params=clean,
            timeout=20,
        )
    except requests.RequestException as exc:
        print(f"HBA-NBA upstream-exception path={path} {type(exc).__name__}: {str(exc)[:200]}", flush=True)
        return fail(f"{type(exc).__name__}")
    if response.status_code == 429:
        hdr = {k: v for k, v in response.headers.items() if k.lower().startswith(("retry-after", "x-ratelimit", "ratelimit"))}
        wait = 600
        daily = "daily quota" in (response.text or "").lower()
        try:
            # a spent DAILY quota can be waited out until its reset (Retry-After); other 429s: <= 1h
            wait = min(max(int(float(response.headers.get("Retry-After", wait))), 60), 6 * 3600 if daily else 3600)
        except (TypeError, ValueError):
            pass
        _budget["blocked_until"] = time.time() + wait
        _budget["last_429"] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        print(f"HBA-NBA 429 path={path} calls_today={_budget['n']} bg={_budget['bg']} headers={hdr} body={response.text[:200]!r} cooldown={wait}s", flush=True)
        return fail("rate limit", 429)
    if response.status_code != 200:
        print(f"HBA-NBA upstream-status path={path} status={response.status_code} body={response.text[:200]!r}", flush=True)
        if response.status_code in (401, 403) or response.status_code >= 500:
            return fail(f"http {response.status_code}", response.status_code)
        raise ValueError(f"Error en la API NBA: {response.status_code}")
    data = response.json()
    _cache_set(key, data, ttl)
    return data


def _num(value, default=0):
    if value is None or value == "":
        return default
    if isinstance(value, str) and ":" in value:
        try:
            parts = value.split(":")
            return round(int(parts[0]) + int(parts[1]) / 60, 1)
        except (TypeError, ValueError, IndexError):
            return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def snap_half(value, default=0.5):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    snapped = max(0.5, round(number - 0.5) + 0.5)
    return snapped


def _map_player(item):
    if not item or not isinstance(item, dict):
        return None
    team_obj = item.get("team") or item.get("current_team") or {}
    if not isinstance(team_obj, dict):
        team_obj = {}
    native = item.get("nba_id") or item.get("league_player_id") or item.get("person_id") or item.get("external_id")
    photo = item.get("headshot_url") or item.get("photo") or item.get("image_url")
    # Only use the official NBA CDN when the source exposes a numeric NBA person id.
    if not photo and native is not None:
        try:
            person_id = int(str(native).strip())
            if person_id > 0:
                photo = f"https://cdn.nba.com/headshots/nba/latest/1040x760/{person_id}.png"
        except (TypeError, ValueError):
            photo = None
    return {
        "id": item.get("id"),
        "name": item.get("name") or item.get("display_name") or item.get("full_name"),
        "position": item.get("position"),
        "number": item.get("jersey_number") or item.get("shirt_number"),
        "photo": photo,
        "team_id": item.get("team_id") or item.get("current_team_id") or team_obj.get("id"),
        "team_name": item.get("team_name") or team_obj.get("name"),
        "nationality": item.get("nationality"),
        "age": item.get("age"),
    }


def _map_team(item):
    if not item:
        return None
    return {
        "id": item.get("id"),
        "name": item.get("name"),
        "short_name": item.get("short_name"),
        "logo": item.get("logo_url") or item.get("logo"),
        "league": item.get("league"),
        "popular": (item.get("name") or "") in POPULAR_TEAM_NAMES,
    }


def _opponent(game):
    opp = game.get("opponent") or game.get("opp") or game.get("opponent_name")
    if isinstance(opp, dict):
        opp = opp.get("name") or opp.get("short_name") or opp.get("abbr")
    return opp or game.get("abbr") or "Rival"


def _map_game(game):
    date = game.get("date") or game.get("game_date") or game.get("GAME_DATE")
    pts = _num(game.get("pts") if game.get("pts") is not None else game.get("points") or game.get("PTS"))
    reb = _num(game.get("reb") if game.get("reb") is not None else game.get("rebounds") or game.get("REB"))
    ast = _num(game.get("ast") if game.get("ast") is not None else game.get("assists") or game.get("AST"))
    fg3 = _num(game.get("fg3m") if game.get("fg3m") is not None else game.get("three_pointers_made") or game.get("FG3M"))
    mins = _num(game.get("min_played") if game.get("min_played") is not None else game.get("minutes") or game.get("min") or game.get("MIN"))
    stl = _num(game.get("stl") if game.get("stl") is not None else game.get("steals") or game.get("STL"))
    blk = _num(game.get("blk") if game.get("blk") is not None else game.get("blocks") or game.get("BLK"))
    tov = _num(game.get("turnovers") if game.get("turnovers") is not None else game.get("tov") or game.get("TO"))
    row = {
        "GAME_DATE": date,
        "date": date,
        "opponent": _opponent(game),
        "abbr": game.get("abbr"),
        "PTS": pts,
        "REB": reb,
        "AST": ast,
        "FG3M": fg3,
        "MIN": mins,
        "STL": stl,
        "BLK": blk,
        "TO": tov,
        "PRA": pts + reb + ast,
        "PR": pts + reb,
        "PA": pts + ast,
        "RA": reb + ast,
        "DD": int((int(pts >= 10) + int(reb >= 10) + int(ast >= 10)) >= 2),
        "TD": int((int(pts >= 10) + int(reb >= 10) + int(ast >= 10)) >= 3),
        "postseason": game.get("postseason"),
        "is_home": _game_is_home(game),
    }
    return row


def _game_is_home(game):
    for key in ("is_home", "at_home", "home"):
        val = game.get(key)
        if isinstance(val, bool):
            return val
    loc = str(game.get("location") or game.get("ha") or game.get("home_away") or "").strip().lower()
    if loc in {"home", "h"}:
        return True
    if loc in {"away", "a", "road"}:
        return False
    return None


def search_players(query: str, limit: int = 8):
    q = (query or "").strip()
    if len(q) < 2:
        return []
    data = api_get("/players", {"sport": "basketball", "league": "nba", "name": q, "limit": 25}, ttl=CACHE_TTL_STABLE)
    players = [_map_player(item) for item in data.get("data") or [] if item]
    players = [p for p in players if p and p.get("id")]
    ql = q.lower()
    words = [w for w in ql.replace(".", " ").split() if w]

    def rank(item):
        name = (item.get("name") or "").lower()
        nw = name.replace(".", " ").split()
        if name == ql:
            return (0, len(name))
        if words and all(w in nw or w in name for w in words) and nw[:len(words)] == words:
            return (1, len(name))
        if words and all(w in name for w in words):
            return (2, -len(name))
        if any(name.startswith(w) for w in words):
            return (3, len(name))
        if ql in name:
            return (4, len(name))
        return (9, 99)

    players.sort(key=rank)
    return players[:limit]


def search_teams(query: str, limit: int = 8):
    q = (query or "").strip().lower()
    teams = list_nba_teams()
    if len(q) < 2:
        return []
    scored = []
    for team in teams:
        name = (team.get("name") or "").lower()
        short = (team.get("short_name") or "").lower()
        if name == q or short == q:
            score = 0
        elif name.startswith(q) or short.startswith(q):
            score = 1
        elif q in name or q in short:
            score = 2
        else:
            continue
        scored.append((score, len(name), team))
    scored.sort()
    return [t for _s, _n, t in scored[:limit]]


def search_nba(query: str, limit: int = 8):
    try:
        return {"teams": search_teams(query, limit), "players": search_players(query, limit)}
    except UpstreamError as exc:
        found = nba_espn.search(query, limit) if nba_espn else {"teams": [], "players": []}
        if found.get("teams") or found.get("players"):
            print(f"HBA-NBA fallback=espn search q={query!r} reason={exc.reason}", flush=True)
            return found
        # nothing from ESPN either: if ESPN is reachable this is a real "no results"
        if nba_espn and nba_espn.list_teams():
            return found
        raise


def list_nba_teams():
    try:
        return _list_nba_teams_bb()
    except UpstreamError as exc:
        teams = nba_espn.list_teams() if nba_espn else []
        if not teams:
            raise
        print(f"HBA-NBA fallback=espn teams reason={exc.reason}", flush=True)
        return teams


def _list_nba_teams_bb():
    rows = []
    offset = 0
    while offset < 400:
        data = api_get("/teams", {"sport": "basketball", "league": "nba", "limit": 50, "offset": offset}, ttl=CACHE_TTL_STABLE)
        batch = data.get("data") or []
        if not batch:
            break
        rows.extend(batch)
        total = ((data.get("pagination") or {}).get("total")) or 0
        offset += len(batch)
        if total and offset >= total:
            break
        if len(batch) < 50:
            break
    seen = {}
    for item in rows:
        team = _map_team(item)
        name = (team or {}).get("name") or ""
        if team and team.get("id") and name in CURRENT_NBA_TEAMS and name not in seen:
            seen[name] = team
    teams = list(seen.values())
    teams.sort(key=lambda t: (not t.get("popular"), t.get("name") or ""))
    return teams


def get_nba_roster(team_id: str):
    if not team_id:
        return {"team": None, "players": []}
    if str(team_id).startswith("espn:") and nba_espn:
        return nba_espn.roster(str(team_id))
    try:
        return _get_nba_roster_bb(team_id)
    except UpstreamError as exc:
        if get_mode() == "background":
            raise
        name = None
        try:
            for item in list_nba_teams():
                if str(item.get("id")) == str(team_id):
                    name = item.get("name")
                    break
        except Exception:
            name = None
        data = nba_espn.roster(name) if (nba_espn and name) else {"players": []}
        if not data.get("players"):
            raise
        print(f"HBA-NBA fallback=espn roster team={name} reason={exc.reason}", flush=True)
        return data


def _get_nba_roster_bb(team_id: str):
    team = None
    for item in list_nba_teams():
        if str(item.get("id")) == str(team_id):
            team = item
            break
    if not team:
        try:
            data = api_get(f"/teams/{team_id}", {"sport": "basketball"}, ttl=CACHE_TTL_STABLE)
            raw = data.get("data") or data
            if isinstance(raw, dict) and raw.get("id"):
                team = _map_team(raw)
            elif isinstance(raw, dict) and raw.get("name"):
                team = _map_team(raw)
        except ValueError:
            team = {"id": team_id, "name": None, "logo": None}
    data = api_get("/players", {"sport": "basketball", "teamId": team_id, "limit": 200}, ttl=CACHE_TTL_STABLE)
    players = [_map_player(item) for item in data.get("data") or [] if item]
    players = [p for p in players if p and p.get("id")]
    players.sort(key=lambda p: ((p.get("number") or "99").zfill(3), p.get("name") or ""))
    return {"team": team, "players": players}


def get_player_id(player_name: str):
    found = search_players(player_name, limit=1)
    if not found:
        # Fallback to the original list call in case ranking filtered everyone out.
        data = api_get("/players", {"sport": "basketball", "league": "nba", "name": player_name, "limit": 5}, ttl=CACHE_TTL_STABLE)
        rows = data.get("data") or []
        if not rows:
            return None, None, None
        player = _map_player(rows[0])
        return player["id"], player.get("name", player_name), player
    player = found[0]
    return player["id"], player.get("name", player_name), player


def _fetch_player(player_id: str):
    if not player_id:
        return None
    try:
        data = api_get(f"/players/{player_id}", {"sport": "basketball"}, ttl=CACHE_TTL_STABLE)
    except ValueError:
        return None
    raw = data.get("data") or data
    if isinstance(raw, dict) and (raw.get("id") or raw.get("name") or raw.get("full_name")):
        mapped = _map_player(raw)
        if mapped and mapped.get("id"):
            return mapped
        # Some envelopes nest the player.
        for key in ("player", "players"):
            inner = raw.get(key)
            if isinstance(inner, dict):
                return _map_player(inner)
            if isinstance(inner, list) and inner:
                return _map_player(inner[0] if not isinstance(inner[0], dict) or "name" in inner[0] or "id" in inner[0] else inner[0])
    return None


def _merge_recent(rows, full_name, force=False, team_name=None):
    """v19: BigBalls can lag a few days. Add any newer game from ESPN's public log, and fill
    the home/away flag of BigBalls games from the same log (BigBalls rows carry none).

    BigBalls rows win on the same date (they match the official box scores)."""
    if nba_espn is None or not full_name:
        return rows
    try:
        aid = nba_espn.find_athlete_id(full_name, team_name)
        extra = nba_espn.recent_games(aid, force=force) if aid else []
    except Exception:
        extra = []
    if not extra:
        return rows
    home_by_date = {g["date"]: g.get("is_home") for g in extra if g.get("date")}
    for r in rows:
        d = str(r.get("date") or r.get("GAME_DATE") or "")[:10]
        if r.get("is_home") is None and home_by_date.get(d) is not None:
            r["is_home"] = home_by_date[d]
    have = {str(r.get("date") or r.get("GAME_DATE") or "")[:10] for r in rows}
    newest = max(have) if have else ""
    added = [_map_game(g) for g in extra if g.get("date") and g["date"] not in have and g["date"] > newest]
    for row in added:
        row["source"] = "espn"
    return rows + added


def _finish_games(rows, last_n):
    if not rows:
        return pd.DataFrame()
    for row in rows:
        row["opp_abbr"] = (nba_espn.team_abbr(row.get("opponent")) if nba_espn else None) or row.get("abbr")
    df = pd.DataFrame(rows)
    df["GAME_DATE"] = pd.to_datetime(df["GAME_DATE"], errors="coerce")
    df = df.sort_values("GAME_DATE", ascending=False)
    return df.head(int(last_n))


def _espn_player_games(espn_id, last_n, name=None, force=False):
    """Whole player card from ESPN (used when BigBalls is unavailable or the id is ESPN's)."""
    aid = str(espn_id).split(":", 1)[-1]
    if not aid.isdigit():
        aid = nba_espn.find_athlete_id(name or "") if (nba_espn and name) else None
    if not aid:
        if name and nba_espn.list_teams():
            raise ValueError(f"Jugador '{name}' no encontrado")  # ESPN is up and has no such player
        raise UpstreamError("jugador no encontrado en la fuente alterna")
    profile = nba_espn.athlete_profile(aid) or {"id": f"espn:{aid}", "name": name}
    games = nba_espn.recent_games(aid, force=force)
    rows = [_map_game(g) for g in games]
    for row in rows:
        row["source"] = "espn"
    return _finish_games(rows, last_n), profile.get("name") or name, profile


def get_player_games(player_name: str, last_n: int = 15, player_id: str = None, fresh: bool = False, force: bool = False):
    if player_id and str(player_id).startswith("espn:"):
        if nba_espn is None:
            raise UpstreamError("fuente alterna no disponible")
        return _espn_player_games(player_id, last_n, player_name, force=force)
    try:
        return _bb_player_games(player_name, last_n, player_id, fresh, force)
    except UpstreamError as exc:
        # v19b: BigBalls down/limited -> same card from ESPN instead of an error.
        if nba_espn is None or not (player_name or player_id) or get_mode() == "background":
            raise
        name = player_name
        if not name:
            raise
        try:
            out = _espn_player_games(None, last_n, name, force=force)
        except UpstreamError:
            raise exc  # (ValueError "no encontrado" propagates as a normal 400)
        print(f"HBA-NBA fallback=espn player={name!r} reason={exc.reason}", flush=True)
        return out


def _bb_player_games(player_name, last_n, player_id, fresh, force):
    profile = None
    full_name = player_name
    if player_id:
        profile = _fetch_player(player_id)
        if (not profile or not profile.get("team_name")) and player_name:
            # v19: /players/{id} often has no team; the search result for the same id does.
            try:
                for cand in search_players(player_name, limit=8):
                    if str(cand.get("id")) == str(player_id):
                        profile = {**(profile or {}), **{k: v for k, v in cand.items() if v not in (None, "")}}
                        break
            except UpstreamError:
                raise
            except Exception:
                pass
        full_name = (profile or {}).get("name") or player_name
    if not player_id:
        player_id, full_name, profile = get_player_id(player_name)
    if not player_id:
        raise ValueError(f"Jugador '{player_name}' no encontrado")

    if force:
        now = time.time()
        if now - _last_force.get(str(player_id), 0) < FORCE_MIN_GAP:
            force = False
        else:
            _last_force[str(player_id)] = now
    data = api_get(f"/players/{player_id}/gamelog", {"limit": max(int(last_n), 1)}, ttl=CACHE_TTL_LIVE, force=force)
    rows_raw = data.get("data") if isinstance(data, dict) else data
    if isinstance(rows_raw, dict):
        rows_raw = rows_raw.get("data") or rows_raw.get("games") or rows_raw.get("log") or []
    rows = [_map_game(game) for game in (rows_raw or [])]
    if fresh:
        rows = _merge_recent(rows, full_name or player_name, force=force, team_name=(profile or {}).get("team_name"))
    return _finish_games(rows, last_n), full_name, profile


def _apply_prop(df, prop: str):
    df = df.copy()
    if prop in ("PRA", "PR", "PA", "RA", "DD", "TD"):
        # Computed in _map_game; keep a safety net if older rows are missing them.
        if prop == "PRA":
            df["PRA"] = df["PTS"] + df["REB"] + df["AST"]
        elif prop == "PR":
            df["PR"] = df["PTS"] + df["REB"]
        elif prop == "PA":
            df["PA"] = df["PTS"] + df["AST"]
        elif prop == "RA":
            df["RA"] = df["REB"] + df["AST"]
        elif prop == "DD":
            df["DD"] = ((df["PTS"] >= 10).astype(int) + (df["REB"] >= 10).astype(int) + (df["AST"] >= 10).astype(int) >= 2).astype(int)
        elif prop == "TD":
            df["TD"] = ((df["PTS"] >= 10).astype(int) + (df["REB"] >= 10).astype(int) + (df["AST"] >= 10).astype(int) >= 3).astype(int)
        return df, prop
    if prop not in df.columns:
        raise ValueError(f"Prop '{prop}' no disponible")
    return df, prop


def analyze_prop(player_name: str, prop: str = "PTS", line: float = 20.5, last_n: int = 15, player_id: str = None):
    line = snap_half(line, 20.5)
    df, full_name, _profile = get_player_games(player_name, last_n, player_id=player_id)
    if df.empty:
        raise ValueError(f"No se encontraron partidos para {player_name}")
    df, value_col = _apply_prop(df, prop)
    df["Over"] = df[value_col] > line
    stats = {
        "player": full_name,
        "avg": round(float(df[value_col].mean()), 1),
        "hit_rate": round(float(df["Over"].mean()) * 100, 1),
        "games": int(len(df)),
        "prop": prop,
        "line": line,
        "value_col": value_col,
    }
    return df, stats


def _summarize(rows, key, line):
    line = snap_half(line, DEFAULT_LINES.get(key, 0.5))
    values = []
    for row in rows:
        if key not in row or row[key] is None:
            continue
        val = _num(row[key])
        values.append({
            "date": str(row.get("date") or row.get("GAME_DATE") or "")[:10],
            "opponent": row.get("opponent") or "Rival",
            "opp_abbr": row.get("opp_abbr") or row.get("abbr"),
            "is_home": row.get("is_home"),
            "value": val,
            "line": line,
            "over": val > line,
        })
    games = len(values)
    if not games:
        return {
            "avg": None, "hit_rate": None, "hits": 0, "games": 0,
            "line": line, "key": key, "label": NBA_LABELS.get(key, key), "values": [],
        }
    hits = sum(1 for item in values if item["over"])
    return {
        "avg": round(sum(item["value"] for item in values) / games, 2),
        "hit_rate": round(hits * 100 / games, 1),
        "hits": hits,
        "games": games,
        "line": line,
        "key": key,
        "label": NBA_LABELS.get(key, key),
        "values": values,
    }


def _recommend(market):
    if not market or not market.get("games"):
        return {"lean": "NEUTRAL", "confidence": 1, "market": None, "line": None, "label": None}
    hit = market["hit_rate"]
    games = market["games"]
    avg = market["avg"]
    line = market["line"]
    if hit >= 65 and avg is not None and avg > line:
        lean = "OVER"
    elif hit <= 35 and avg is not None and avg < line:
        lean = "UNDER"
    else:
        lean = "NEUTRAL"
    # v19: symmetric strength, an UNDER as clear as an OVER gets the same stars.
    strength = max(hit, 100 - hit)
    # v19b: "Sin tendencia clara" (and tiny samples) is 1 star; strength grows with the
    # distance from 50%: 65%+ -> 4, 75%+ over 8+ games -> 5.
    if games < 5:
        conf = 1
    elif lean == "NEUTRAL":
        conf = 1  # no clear trend: 1 star, however close to a 65% threshold
    elif strength >= 75 and games >= 8:
        conf = 5
    elif strength >= 65:
        conf = 4
    else:
        conf = 3
    return {
        "lean": lean,
        "confidence": conf,
        "market": market.get("key"),
        "label": market.get("label"),
        "line": line,
        "hit_rate": hit,
        "avg": avg,
    }


BINARY_MARKETS = {"DD", "TD"}


def average_line(values):
    """Default line when there is no market line: the player's average for the window,
    on the nearest .5 (sportsbook style, no pushes). 33.3 -> 33.5, 1.9 -> 1.5."""
    nums = [float(v) for v in values if v is not None]
    if not nums:
        return None
    avg = sum(nums) / len(nums)
    return max(0.5, math.floor(avg) + 0.5)


def analyze_nba_player(player=None, player_id=None, last_n=10, lines=None, market=None, refresh=False):
    last_n = max(3, min(int(last_n or 10), 25))
    df, full_name, profile = get_player_games(player or "", last_n, player_id=player_id, fresh=True, force=bool(refresh))
    if df.empty:
        raise ValueError(f"No se encontraron partidos para {player or player_id}")
    rows = df.to_dict(orient="records")
    for row in rows:
        if hasattr(row.get("GAME_DATE"), "isoformat"):
            row["GAME_DATE"] = row["GAME_DATE"].isoformat()
            row["date"] = str(row.get("date") or row["GAME_DATE"])[:10]
        else:
            row["date"] = str(row.get("date") or row.get("GAME_DATE") or "")[:10]
        for k, v in list(row.items()):
            if isinstance(v, float) and math.isnan(v):
                row[k] = None

    team_name = (profile or {}).get("team_name")
    # v19: real market line (DraftKings via ESPN) when the player has a posted prop for
    # his next game; otherwise the player's own average for this window, never a fixed
    # line shared by every player.
    market_info = {}
    espn_id = None
    if nba_espn is not None:
        try:
            espn_id = nba_espn.find_athlete_id(full_name or player or "", team_name)
            if espn_id and team_name:
                market_info = nba_espn.market_lines(espn_id, team_name) or {}
        except Exception:
            market_info = {}
    market_lines = market_info.get("lines") or {}

    merged = {}
    line_source = {}
    for key, _label, default in NBA_MARKETS:
        if key in BINARY_MARKETS:
            merged[key] = 0.5
            line_source[key] = "fija"
            continue
        if key in market_lines:
            merged[key] = snap_half(market_lines[key], default)
            line_source[key] = "mercado"
            continue
        avg_line = average_line([r.get(key) for r in rows])
        merged[key] = avg_line if avg_line is not None else default
        line_source[key] = "promedio" if avg_line is not None else "fija"
    if isinstance(lines, dict):
        for key, value in lines.items():
            if key in merged or key in NBA_LABELS:
                merged[key] = snap_half(value, merged.get(key, 0.5))
                line_source[key] = "usuario"

    stats = {}
    for key, _label, default in NBA_MARKETS:
        stats[key] = _summarize(rows, key, merged.get(key, default))
        stats[key]["line_source"] = line_source.get(key)
        if key in market_lines:
            stats[key]["market_line"] = market_lines[key]

    primary = market if market in stats else "PTS"
    if stats.get(primary, {}).get("games") in (0, None):
        for key, _label, _default in NBA_MARKETS:
            if stats[key]["games"]:
                primary = key
                break

    team = None
    if profile and (profile.get("team_id") or profile.get("team_name")):
        team = {"id": profile.get("team_id"), "name": profile.get("team_name"), "logo": None}
        if profile.get("team_id"):
            for item in list_nba_teams():
                if str(item.get("id")) == str(profile.get("team_id")):
                    team = item
                    break

    rec = _recommend(stats.get(primary))
    player_info = profile or {"id": player_id, "name": full_name}
    player_info["name"] = full_name or player_info.get("name")
    if not player_info.get("photo") and espn_id:
        player_info["photo"] = f"https://a.espncdn.com/i/headshots/nba/players/full/{espn_id}.png"
    newest = rows[0].get("date") if rows else None
    return {
        "player": player_info,
        "team": team,
        "last_n": last_n,
        "matches": rows,
        "stats": stats,
        "primary": primary,
        "recommendation": rec,
        "lines": merged,
        "line_source": line_source,
        "market": ({"source": market_info.get("source"), "event": market_info.get("event")} if market_lines else None),
        "latest_game": newest,
        "played": len(rows),
    }
