"""Chat VIP: league-level analysis (v13).

Resolves league names/aliases in natural Spanish, finds the upcoming fixtures for
today / tomorrow / a given day (America/Bogota), reuses the engine's per-fixture
analyses (frozen daily card -> in-memory cache -> compute under a call budget) and
builds single picks or a 2-3 leg combinada inside a requested odds range.
Every figure comes from the same value filters as the daily card (real bookmaker
odds, 3+ books, edge check). It never invents odds.
"""

from __future__ import annotations

import copy
import itertools
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Optional

import football_module as fm
import vip_picks as vp

BOGOTA = vp.BOGOTA
MAX_ANALYZED = 8             # fixtures analyzed per chat request
CHAT_CYCLE_CAP = 280         # uncached API-Football calls one chat request may spend
COMPUTE_MIN_REMAINING = 1500  # below this the chat only reads caches / the published card
WAIT_SECONDS = 70            # wait for fresh analyses; the rest finish in background and get cached
LOOKAHEAD_DAYS = 7
WORKERS = 3

# league id -> (display name, aliases). Aliases are matched on accent-free lowercase text.
LEAGUES: dict[int, tuple[str, list[str]]] = {
    262: ("Liga MX", ["liga mx", "ligamx", "liga mexicana", "futbol mexicano", "liguilla", "liga de mexico", "mexico liga"]),
    239: ("Liga BetPlay", ["liga betplay", "betplay", "liga colombiana", "futbol colombiano", "dimayor", "liga de colombia", "liga colombia", "categoria primera a", "primera a colombia"]),
    39: ("Premier League", ["premier league", "premier", "epl", "liga inglesa", "futbol ingles"]),
    140: ("LaLiga", ["la liga", "laliga", "liga espanola", "liga de espana", "futbol espanol", "primera division de espana"]),
    135: ("Serie A", ["serie a italia", "serie a", "calcio", "liga italiana", "futbol italiano"]),
    78: ("Bundesliga", ["bundesliga", "liga alemana", "futbol aleman"]),
    61: ("Ligue 1", ["ligue 1", "ligue1", "liga francesa", "futbol frances"]),
    128: ("Liga Profesional Argentina", ["liga profesional argentina", "liga argentina", "liga profesional", "primera argentina", "futbol argentino"]),
    71: ("Brasileirão", ["brasileirao", "serie a brasil", "serie a de brasil", "campeonato brasileno", "liga brasilena", "futbol brasileno", "brasileiro", "liga de brasil"]),
    2: ("Champions League", ["champions league", "uefa champions", "liga de campeones", "champions"]),
    3: ("Europa League", ["europa league", "liga europa", "uefa europa"]),
    848: ("Conference League", ["conference league", "conference"]),
    13: ("Copa Libertadores", ["copa libertadores", "libertadores"]),
    11: ("Copa Sudamericana", ["copa sudamericana", "sudamericana"]),
    16: ("Concacaf Champions Cup", ["concacaf champions", "champions de concacaf", "concachampions"]),
    253: ("MLS", ["mls", "major league soccer", "liga de estados unidos"]),
    307: ("Saudi Pro League", ["saudi pro league", "liga saudi", "liga saudita", "saudi", "saudita", "liga arabe", "roshn", "arabia saudita", "arabia"]),
    88: ("Eredivisie", ["eredivisie", "liga holandesa", "futbol holandes"]),
    94: ("Primeira Liga", ["primeira liga", "liga portuguesa", "liga portugal", "futbol portugues"]),
    40: ("Championship", ["championship", "segunda de inglaterra", "segunda division inglesa"]),
    144: ("Pro League Bélgica", ["pro league belga", "liga belga", "jupiler", "belgian pro league"]),
    203: ("Süper Lig", ["super lig", "liga turca", "futbol turco"]),
    98: ("J1 League", ["j1 league", "j league", "j-league", "liga japonesa"]),
    292: ("K League 1", ["k league", "k-league", "liga coreana"]),
    179: ("Premiership Escocia", ["scottish premiership", "premiership escocesa", "liga escocesa"]),
    143: ("Copa del Rey", ["copa del rey"]),
    45: ("FA Cup", ["fa cup"]),
    48: ("Carabao Cup", ["carabao", "efl cup", "copa de la liga inglesa"]),
    137: ("Coppa Italia", ["coppa italia", "copa italia"]),
    81: ("DFB Pokal", ["dfb pokal", "copa de alemania"]),
    66: ("Coupe de France", ["coupe de france", "copa de francia"]),
    73: ("Copa do Brasil", ["copa do brasil", "copa de brasil"]),
    72: ("Serie B Brasil", ["serie b brasil", "serie b de brasil"]),
    242: ("Liga Pro Ecuador", ["liga pro ecuador", "liga ecuatoriana", "serie a ecuador", "ligapro"]),
    265: ("Primera División Chile", ["liga chilena", "primera chile", "primera division chilena", "futbol chileno"]),
    281: ("Liga 1 Perú", ["liga 1 peru", "liga peruana", "futbol peruano"]),
    268: ("Primera División Uruguay", ["liga uruguaya", "primera uruguaya", "futbol uruguayo"]),
    250: ("Primera División Paraguay", ["liga paraguaya", "futbol paraguayo"]),
    9: ("Copa América", ["copa america"]),
    1: ("Mundial", ["mundial", "world cup", "copa del mundo"]),
    4: ("Eurocopa", ["eurocopa"]),
    34: ("Eliminatorias CONMEBOL", ["eliminatorias", "eliminatoria sudamericana"]),
}
NBA_ALIASES = ["nba", "baloncesto", "basket"]

_WEEKDAYS = {"lunes": 0, "martes": 1, "miercoles": 2, "jueves": 3, "viernes": 4, "sabado": 5, "domingo": 6}
_WEEKDAY_ES = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]


def _norm(text: Optional[str]) -> str:
    s = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", s.lower()).strip()


def _alias_index() -> list[tuple[str, object]]:
    out: list[tuple[str, object]] = []
    for lid, (_name, aliases) in LEAGUES.items():
        for a in aliases:
            out.append((a, lid))
    for a in NBA_ALIASES:
        out.append((a, "nba"))
    out.sort(key=lambda t: -len(t[0]))  # longest alias first ("champions league" before "champions")
    return out


_ALIASES = _alias_index()


def resolve_leagues(text: Optional[str]) -> list:
    """Return league ids (ints) and/or "nba" mentioned in the text, in order of appearance."""
    t = " " + re.sub(r"[^a-z0-9+\- ]+", " ", _norm(text)) + " "
    found: list[tuple[int, object]] = []
    seen = set()
    for alias, lid in _ALIASES:
        pat = " " + alias + " "
        pos = t.find(pat)
        if pos < 0:
            continue
        if lid not in seen:
            seen.add(lid)
            found.append((pos, lid))
        # mask EVERY occurrence so shorter aliases ("la liga", "champions") never re-match inside it
        while pos >= 0:
            t = t[:pos] + " " * len(pat) + t[pos + len(pat):]
            pos = t.find(pat)
    found.sort(key=lambda x: x[0])
    return [lid for _p, lid in found]


def league_name(lid) -> str:
    if lid == "nba":
        return "NBA"
    return LEAGUES.get(int(lid), (f"Liga {lid}", []))[0]


# ---------------------------------------------------------------- parsing helpers

def parse_odds_range(text: Optional[str]) -> Optional[tuple[float, float]]:
    """'1,4-1,6' / '1.4 a 1.6' / 'entre 1,4 y 1,6' / 'cuota 1,5' -> (lo, hi). None if absent."""
    if text is None:
        return None
    t = _norm(text)
    t = re.sub(r"(?<=\d),(?=\d)", ".", t)
    pair = re.search(
        r"(?<![\d.])(\d{1,2}(?:\.\d+)?)\s*(?:-|–|—|a|y|e|hasta|to)\s*(\d{1,2}(?:\.\d+)?)(?![\d.])", t)
    if pair:
        a, b = float(pair.group(1)), float(pair.group(2))
        decimals = "." in pair.group(1) or "." in pair.group(2)
        if decimals and 1.01 <= min(a, b) and max(a, b) <= 30:
            return (min(a, b), max(a, b))
    single = re.search(r"cuota[^0-9]{0,12}(\d{1,2}\.\d+)", t) or re.search(r"(?<![\d.])(\d{1,2}\.\d+)\s*(?:de cuota|cuota)", t)
    if single:
        v = float(single.group(1))
        if 1.01 <= v <= 30:
            return (round(max(1.01, v - 0.1), 2), round(v + 0.1, 2))
    return None


def parse_legs(text: Optional[str], default: int = 2) -> int:
    t = _norm(text)
    m = re.search(r"(\d)\s*(?:partidos|selecciones|patas|eventos|picks|legs)", t)
    if m:
        return max(2, min(int(m.group(1)), 3))
    if "triple" in t or "tres partidos" in t:
        return 3
    if "doble" in t or "ambos" in t or "dos partidos" in t:
        return 2
    return default


def resolve_days(text: Optional[str], now: Optional[datetime] = None) -> tuple[list[str], str]:
    """-> (list of Bogotá ISO dates, label). Default: today."""
    now = now or datetime.now(BOGOTA)
    today = now.date()
    t = _norm(text)
    iso = re.search(r"(20\d{2})-(\d{2})-(\d{2})", t)
    if iso:
        try:
            d = datetime(int(iso.group(1)), int(iso.group(2)), int(iso.group(3))).date()
            return [d.isoformat()], d.isoformat()
        except ValueError:
            pass
    if "pasado manana" in t:
        d = today + timedelta(days=2)
        return [d.isoformat()], "pasado mañana"
    if re.search(r"\bmanana\b", t) and "en la manana" not in t and "por la manana" not in t:
        d = today + timedelta(days=1)
        return [d.isoformat()], "mañana"
    if "fin de semana" in t or "finde" in t:
        days = [today + timedelta(days=i) for i in range(0, 8)]
        wk = [d for d in days if d.weekday() in (5, 6)][:2]
        if today.weekday() in (5, 6):
            wk = [d for d in days if d.weekday() in (5, 6) and d <= today + timedelta(days=1)]
        return [d.isoformat() for d in wk], "fin de semana"
    if "esta semana" in t or "proximos dias" in t or "proximas fechas" in t or "proxima jornada" in t:
        return [(today + timedelta(days=i)).isoformat() for i in range(0, 4)], "próximos días"
    for name, wd in _WEEKDAYS.items():
        if re.search(rf"\b{name}\b", t):
            delta = (wd - today.weekday()) % 7
            d = today + timedelta(days=delta)
            return [d.isoformat()], name
    return [today.isoformat()], "hoy"


# ---------------------------------------------------------------- fixtures + picks

def _fx_label(fx: dict) -> dict:
    dt = vp._parse_kickoff(fx.get("kickoff") or fx.get("date"))
    return {
        "match": f"{fx.get('home')} vs {fx.get('away')}",
        "kickoff": dt.strftime("%Y-%m-%d %H:%M") if dt else None,
        "league": fx.get("league"),
        "status": fx.get("status"),
    }


def _fx_state(fx: dict) -> str:
    status = (fx.get("status") or "").upper()
    if status in vp._FINISHED_STATUS:
        return "terminado"
    if status and status not in {"NS", "TBD"}:
        return "en_juego"
    dt = vp._parse_kickoff(fx.get("kickoff") or fx.get("date"))
    if dt is None:
        return "sin_hora"
    if dt <= datetime.now(BOGOTA) + timedelta(minutes=vp.PICK_LEAD_MINUTES):
        return "ya_empezo" if dt <= datetime.now(BOGOTA) else "por_empezar"
    return "por_jugar"


def _cached_fixture_picks(fx: dict) -> Optional[list[dict]]:
    fid = fx.get("fixture_id")
    if not fid:
        return None
    with vp._fixture_picks_lock:
        item = vp._fixture_picks_cache.get(f"fx|{vp._today()}|{fid}")
        if item and time.time() - item.get("ts", 0) < vp.SLATE_TTL:
            return copy.deepcopy(item.get("data") or [])
    return None


def _frozen_by_fixture() -> dict:
    """Picks of today's published (fixed) card, grouped by fixture id."""
    out: dict = {}
    try:
        slate = vp._slate_from_history("football", None)
    except Exception:
        slate = None
    for p in (slate or {}).get("picks") or []:
        fid = p.get("fixture_id")
        if fid is None:
            continue
        out.setdefault(int(fid), []).append(p)
    return out


def _compute_worker(fx: dict) -> list[dict]:
    fm.set_request_mode("user_picks")
    try:
        return vp._picks_for_football_fixture(fx)
    finally:
        fm.set_request_mode("background")


def _compact_pick(p: dict, in_card: bool = False) -> dict:
    line = p.get("line")
    sel = p.get("selection")
    sel_txt = f"{sel} {line}".strip() if line is not None else str(sel or "")
    reason = p.get("reason") if in_card and p.get("reason") else None
    if not reason:
        try:
            reason = vp._statistical_reason(p)
        except Exception:
            reason = ""
    hit, games = p.get("hit_rate"), p.get("games")
    hits = p.get("hits")
    if hits is None and hit is not None and games:
        try:
            hits = int(round(float(hit) * int(games) / 100.0))
        except (TypeError, ValueError):
            hits = None
    return {
        "match": p.get("match"),
        "kickoff": p.get("kickoff"),
        "league": p.get("league"),
        "fixture_id": p.get("fixture_id"),
        "market": p.get("market_label"),
        "selection": sel_txt,
        "entity": p.get("entity"),
        "odd": p.get("avg_odd") if p.get("avg_odd") is not None else p.get("odd"),
        "bookmakers": p.get("bookmakers"),
        "confidence": p.get("confidence"),
        "maxima_confianza": bool(p.get("maxima_confianza")),
        "hit_rate": hit,
        "hits_games": f"{hits}/{games}" if hits is not None and games else None,
        "model_prob": p.get("model_prob"),
        "fair_prob_market": p.get("fair_prob"),
        "edge_pp": p.get("edge"),
        "risk": p.get("risk"),
        "in_daily_card": in_card,
        "reason": (reason or "")[:320],
    }


def _odd(p: dict) -> Optional[float]:
    try:
        v = float(p.get("odd"))
        return v if v > 1 else None
    except (TypeError, ValueError):
        return None


def _pick_quality(p: dict) -> float:
    try:
        return float(p.get("edge_pp") or 0) * float(p.get("confidence") or 0) + float(p.get("model_prob") or 0) * 0.01
    except (TypeError, ValueError):
        return 0.0


def build_combos(picks: list[dict], legs: int, lo: Optional[float], hi: Optional[float]) -> dict:
    """2-3 leg combinadas from different matches. Returns per-selection and total-odds views."""
    pool = [p for p in picks if _odd(p) and p.get("fixture_id") is not None]
    pool.sort(key=_pick_quality, reverse=True)
    pool = pool[:12]
    combos = []
    for group in itertools.combinations(pool, legs):
        if len({g["fixture_id"] for g in group}) < legs:
            continue
        total = 1.0
        joint = 1.0
        for g in group:
            total *= _odd(g)
            try:
                joint *= float(g.get("model_prob") or 0) / 100.0
            except (TypeError, ValueError):
                joint = 0.0
        combos.append({
            "legs": [
                {"match": g["match"], "pick": f"{g['market']} · {g['selection']}"
                 + (f" ({g['entity']})" if g.get("entity") and g.get("entity") not in g["match"] else ""),
                 "odd": round(_odd(g), 2), "bookmakers": g.get("bookmakers"),
                 "confidence": g.get("confidence"), "hit_rate": g.get("hit_rate"),
                 "kickoff": g.get("kickoff")}
                for g in group
            ],
            "combined_odd": round(total, 2),
            "joint_model_prob_pct": round(joint * 100.0, 1),
            "min_confidence": min(int(g.get("confidence") or 0) for g in group),
            "_q": sum(_pick_quality(g) for g in group),
        })
    out: dict = {"legs": legs}
    if lo is None or hi is None:
        combos.sort(key=lambda c: (-c["_q"]))
        out["best_combos"] = [{k: v for k, v in c.items() if k != "_q"} for c in combos[:3]]
        return out
    per_leg = [c for c in combos if all(lo <= l["odd"] <= hi for l in c["legs"])]
    per_leg.sort(key=lambda c: -c["_q"])
    by_total = [c for c in combos if lo <= c["combined_odd"] <= hi]
    by_total.sort(key=lambda c: -c["_q"])
    strip = lambda cs: [{k: v for k, v in c.items() if k != "_q"} for c in cs[:3]]
    out["range"] = [lo, hi]
    out["fixtures_with_picks"] = len({p["fixture_id"] for p in pool})
    out["single_picks_in_range"] = [
        {"match": p["match"], "pick": f"{p['market']} · {p['selection']}", "odd": round(_odd(p), 2),
         "confidence": p.get("confidence"), "hit_rate": p.get("hit_rate")}
        for p in pool if lo <= _odd(p) <= hi
    ][:6]
    out["combos_each_leg_in_range"] = strip(per_leg)
    out["combos_total_odd_in_range"] = strip(by_total)
    if not by_total and combos:
        near = sorted(combos, key=lambda c: min(abs(c["combined_odd"] - lo), abs(c["combined_odd"] - hi)))
        out["closest_by_total"] = strip(near)
    return out


def _next_matchdays(ids: list[int], start: datetime) -> list[dict]:
    dates = [(start.date() + timedelta(days=i)).isoformat() for i in range(1, LOOKAHEAD_DAYS + 1)]
    try:
        fixtures = vp._upcoming_only(vp._collect_football_fixtures(None, dates, ids=ids))
    except Exception:
        fixtures = []
    by_day: dict = {}
    for fx in sorted(fixtures, key=lambda f: vp._parse_kickoff(f.get("kickoff") or f.get("date")) or datetime.max.replace(tzinfo=BOGOTA)):
        d = vp._bogota_date(fx.get("kickoff") or fx.get("date"))
        if d:
            by_day.setdefault(d, []).append(_fx_label(fx))
    out = []
    for d in sorted(by_day)[:4]:
        dd = datetime.fromisoformat(d).date()
        out.append({"date": d, "weekday": _WEEKDAY_ES[dd.weekday()], "matches": by_day[d][:8]})
    return out


def _dynamic_league_ids(query: str, dates: list[str]) -> list[int]:
    """Fallback: league names present in the day's fixture lists that contain the query."""
    q = _norm(query)
    if len(q) < 4:
        return []
    first = datetime.fromisoformat(min(dates)).date()
    last = datetime.fromisoformat(max(dates)).date() + timedelta(days=1)
    ids, cur = [], first
    while cur <= last:
        for fx in vp._all_fixtures_on_utc_date(cur.isoformat()):
            name = _norm(fx.get("league"))
            if name and (q in name or name in q) and fx.get("league_id") not in ids:
                ids.append(fx.get("league_id"))
        cur += timedelta(days=1)
    return ids[:3]


def _nba_part(dates: list[str], day_label: str) -> dict:
    games = []
    try:
        for g in vp._nba_games_on_bogota_days(dates):
            games.append({"match": f"{g.get('home')} vs {g.get('away')}", "kickoff": vp._kickoff_label(g.get("kickoff")), "status": g.get("status")})
    except Exception:
        games = []
    card = []
    try:
        slate = vp._slate_from_history("nba", None)
        for p in (slate or {}).get("picks") or []:
            card.append({"match": p.get("match"), "pick": f"{p.get('market_label')} {p.get('selection')} {p.get('line') if p.get('line') is not None else ''}".strip(),
                         "entity": p.get("entity"), "confidence": p.get("confidence"), "odd": p.get("avg_odd"),
                         "reason": (p.get("reason") or "")[:240]})
    except Exception:
        pass
    return {
        "league": "NBA", "day": day_label, "found_matches": bool(games), "matches": games[:12],
        "daily_card_nba_picks": card if dates and dates[0] == vp._today() else [],
        "note": "Las líneas de jugadores NBA no tienen cuota de casas verificada, así que no se arman combinadas por cuota. "
                "Para un jugador concreto usa analyze_nba_player.",
    }


def _league_analysis(league: Optional[str] = None, day: Optional[str] = None, odds_range: Optional[str] = None,
                    legs: Optional[int] = None, text: Optional[str] = None) -> dict:
    """Tool entry point. `text` is the user's message verbatim (used as fallback for every field)."""
    now = datetime.now(BOGOTA)
    blob = " ".join(x for x in (league, text) if x)
    leagues = resolve_leagues(blob)
    dates, day_label = resolve_days(day if day else text, now)
    if day and text and _norm(day) in {"", "hoy", "today"}:
        d2, l2 = resolve_days(text, now)
        if l2 != "hoy":
            dates, day_label = d2, l2
    rng = parse_odds_range(odds_range) or parse_odds_range(text)
    n_legs = int(legs) if legs else parse_legs(text or league, 2)
    n_legs = max(2, min(n_legs, 3))

    if "nba" in leagues and len([l for l in leagues if l != "nba"]) == 0:
        return _nba_part(dates, day_label)
    ids = [l for l in leagues if l != "nba"]
    all_leagues = False
    if not ids and league and _norm(league) not in {"todas", "todas las ligas", "all", "cualquiera", "general"}:
        ids = _dynamic_league_ids(league, dates)
    if not ids and (not league or _norm(league) in {"todas", "todas las ligas", "all", "cualquiera", "general"}):
        # No competition named (e.g. "una combinada de cuota 1.4-1.6"): every league HBA scans.
        ids = list(vp.ALL_LEAGUE_IDS) + [i for i in vp.EXTRA_SCAN_IDS if i not in vp.ALL_LEAGUE_IDS]
        all_leagues = True
    if not ids:
        return {
            "error": "league_not_found",
            "message": "No reconocí esa competición. Pide una de las que cubre HBA.",
            "supported": [league_name(i) for i in LEAGUES] + ["NBA"],
        }
    names = ["todas las ligas que cubre HBA"] if all_leagues else [league_name(i) for i in ids]

    def collect(day_list):
        return vp._collect_football_fixtures(None, day_list, ids=list(ids))

    fixtures = collect(dates)
    extended_note = None
    upcoming = [f for f in fixtures if _fx_state(f) in {"por_jugar"}]
    if not upcoming and day_label == "hoy":
        tomorrow = (now.date() + timedelta(days=1)).isoformat()
        more = collect([tomorrow])
        if any(_fx_state(f) == "por_jugar" for f in more):
            extended_note = "Hoy ya no quedan partidos por jugar en esa competición; incluí los de mañana."
            fixtures = fixtures + more
            dates = dates + [tomorrow]
            upcoming = [f for f in more if _fx_state(f) == "por_jugar"]
    fixtures.sort(key=lambda f: vp._parse_kickoff(f.get("kickoff") or f.get("date")) or datetime.max.replace(tzinfo=BOGOTA))
    listing = []
    for f in fixtures:
        row = _fx_label(f)
        row["state"] = _fx_state(f)
        listing.append(row)

    base = {
        "league": " + ".join(names), "day": day_label, "dates": dates,
        "timezone": "America/Bogota", "now": now.strftime("%Y-%m-%d %H:%M"),
        "matches": listing[:16], "found_matches": bool(fixtures),
    }
    if extended_note:
        base["note"] = extended_note
    if not upcoming:
        base["found_upcoming"] = False
        base["next_matchdays"] = _next_matchdays(list(ids), now)
        base["message_hint"] = (
            "No hay partidos por jugar de esa competición en el día pedido. Dilo claro y sugiere next_matchdays "
            "(próximas fechas con partidos) si las hay."
        )
        return base
    base["found_upcoming"] = True

    # ---- analysis: published card first, then cache, then compute under a call budget
    if all_leagues:
        upcoming = sorted(upcoming, key=vp._fixture_priority)
    total_upcoming = len(upcoming)
    frozen = _frozen_by_fixture()
    in_card = [f for f in upcoming if f.get("fixture_id") is not None and int(f["fixture_id"]) in frozen]
    others = [f for f in upcoming if f not in in_card][:MAX_ANALYZED]
    upcoming = sorted(in_card + others, key=lambda f: vp._parse_kickoff(f.get("kickoff") or f.get("date")) or datetime.max.replace(tzinfo=BOGOTA))
    remaining = fm.quota_remaining()
    can_compute = remaining is None or remaining >= COMPUTE_MIN_REMAINING
    statuses: dict = {}
    candidates: list[dict] = []
    card_picks: list[dict] = []
    to_compute: list[dict] = []
    for fx in upcoming:
        fid = fx.get("fixture_id")
        if fid is not None and int(fid) in frozen:
            card_picks.extend(frozen[int(fid)])
            statuses[fid] = "en_tarjeta_del_dia"
            continue
        cached = _cached_fixture_picks(fx)
        if cached is not None:
            candidates.extend(cached)
            statuses[fid] = "analizado" if cached else "sin_picks_con_valor"
        elif can_compute:
            to_compute.append(fx)
        else:
            statuses[fid] = "sin_analisis_cuota_diaria_baja"

    if to_compute:
        cycle = f"chat-league-{int(time.time())}"
        fm.begin_call_cycle(cycle, cap=CHAT_CYCLE_CAP)
        skips_before = fm.skip_counter()
        pool = ThreadPoolExecutor(max_workers=WORKERS)
        futures = {pool.submit(_compute_worker, fx): fx for fx in to_compute}
        deadline = time.time() + WAIT_SECONDS
        for fut, fx in futures.items():
            fid = fx.get("fixture_id")
            try:
                res = fut.result(timeout=max(0.1, deadline - time.time()))
            except Exception:
                statuses[fid] = "pendiente_analisis_en_curso"
                continue
            if res:
                candidates.extend(res)
                statuses[fid] = "analizado"
            elif fm.skip_counter() > skips_before:
                statuses[fid] = "incompleto_limite_de_consultas"
            else:
                try:
                    has_odds = bool(vp.get_fixture_odds(fid))
                except Exception:
                    has_odds = False
                statuses[fid] = "sin_picks_con_valor" if has_odds else "sin_cuotas_publicadas"

        def _finish():
            pool.shutdown(wait=True)
            fm.end_call_cycle(cycle)
        threading.Thread(target=_finish, daemon=True).start()

    ranked = vp._rank_top(candidates, limit=14) if candidates else []
    vp._cap_cards_confidence(ranked)
    vp._apply_maxima_confianza(ranked)
    picks = [_compact_pick(p) for p in ranked] + [_compact_pick(p, in_card=True) for p in card_picks]
    picks.sort(key=_pick_quality, reverse=True)

    per_match = []
    for fx in upcoming:
        row = _fx_label(fx)
        row["analysis"] = statuses.get(fx.get("fixture_id"), "no_analizado")
        per_match.append(row)
    base["analysis_by_match"] = per_match
    base["picks"] = picks[:10]
    if len(upcoming) < total_upcoming:
        base["note_partial"] = f"Se analizaron {len(upcoming)} de {total_upcoming} partidos por jugar (los más tempranos / de ligas principales)."

    if rng:
        base["requested_odds_range"] = list(rng)
    base["combos"] = build_combos(picks, n_legs, rng[0] if rng else None, rng[1] if rng else None)
    base["rules"] = (
        "Los picks pasan los mismos filtros de la tarjeta diaria: cuota real promedio de 3+ casas, "
        "cuota mínima 1.40, ventaja (edge) de al menos 4 puntos sobre la probabilidad de la casa y muestra suficiente. "
        "La probabilidad conjunta de una combinada asume partidos independientes."
    )
    if not picks:
        base["no_picks_reason"] = (
            "Ningún mercado de estos partidos pasa los filtros de valor de HBA (o todavía no hay cuotas). "
            "Es mejor no forzar una apuesta."
        )
    return base


def league_analysis(league: Optional[str] = None, day: Optional[str] = None, odds_range: Optional[str] = None,
                    legs: Optional[int] = None, text: Optional[str] = None) -> dict:
    # An on-demand user request: uses the daily quota down to the cache-only floor, never the warmup budget.
    fm.set_request_mode("user_picks")
    try:
        return _league_analysis(league, day, odds_range, legs, text)
    finally:
        fm.set_request_mode("background")
