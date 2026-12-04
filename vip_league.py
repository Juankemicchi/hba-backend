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
CHAT_CYCLE_CAP = 450         # uncached API-Football calls one chat request may spend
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
    single = re.search(r"cuota[^0-9]{0,12}(\d{1,2}(?:\.\d+)?)(?![\d.]*\s*partidos)", t) or re.search(r"(?<![\d.])(\d{1,2}\.\d+)\s*(?:de cuota|cuota)", t)
    if single:
        v = float(single.group(1))
        if 1.2 <= v <= 30:
            return (round(max(1.01, v * 0.93), 2), round(v * 1.07, 2))
    return None


def legs_specified(text: Optional[str]) -> Optional[int]:
    t = _norm(text)
    m = re.search(r"(\d)\s*(?:partidos|selecciones|patas|eventos|picks|legs)", t)
    if m:
        return max(2, min(int(m.group(1)), 4))
    if "triple" in t or "tres partidos" in t:
        return 3
    if "doble" in t or "ambos" in t or "dos partidos" in t:
        return 2
    return None


SAFE_RE = re.compile(r"segur|baja cuota|bajas cuotas|cuotas bajas|cuota baja|poco riesgo|bajo riesgo|conservador|ganar seguro|firme")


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


def _cached_fixture_picks(fx: dict) -> Optional[tuple[list[dict], list[dict]]]:
    """(relaxed options, safe legs) already computed for this fixture (45-min in-memory cache)."""
    fid = fx.get("fixture_id")
    if not fid:
        return None
    with vp._fixture_picks_lock:
        item_r = vp._fixture_picks_cache.get(f"fxr|{vp._today()}|{fid}")
        item_s = vp._fixture_picks_cache.get(f"fxs|{vp._today()}|{fid}")
        ok = lambda it: it and time.time() - it.get("ts", 0) < vp.SLATE_TTL
        if ok(item_r) and ok(item_s):
            return copy.deepcopy(item_r.get("data") or []), copy.deepcopy(item_s.get("data") or [])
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


def _compute_worker(fx: dict) -> tuple[list[dict], list[dict]]:
    fm.set_request_mode("user_picks")
    try:
        relaxed = vp.picks_for_football_fixture_relaxed(fx)
        safe = vp.safe_candidates_for_fixture(fx)  # reuses the same cached team samples and odds
        return relaxed, safe
    finally:
        fm.set_request_mode("background")


TIER_RANK = {"Máxima": 0, "Tendencia sólida": 1, "Media": 2, "Opción con riesgo": 3}


def _f(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _card_filters_pass(c: dict) -> bool:
    """Would this candidate be allowed on the fixed daily card? (Same rules, read-only.)"""
    if not c.get("odds_verified"):
        return False
    market = (c.get("market") or "").lower()
    edge, hit, conf = _f(c.get("edge")), _f(c.get("hit_rate")), int(_f(c.get("confidence")))
    odd, books, games = _f(c.get("avg_odd")), int(_f(c.get("bookmakers"))), int(_f(c.get("games")))
    if books < vp.MIN_BOOKS_CARD or odd < vp.MIN_ODD or games < vp.MIN_GAMES:
        return False
    if edge < vp.MIN_EDGE or edge > vp.MAX_EDGE or hit < vp.MIN_HIT:
        return False
    opp = c.get("opp_support")
    if opp is not None:
        thr = 45.0 if market == "1x2" else (vp.MATCH_SIDE_MIN if (market == "btts" or c.get("entity_side") == "match") else vp.MIN_OPP_SUPPORT)
        if _f(opp) < thr:
            return False
    if c.get("under_goals_high_odd") and (
            _f(c.get("model_prob")) < vp.UNDER_GOALS_HIGH_ODD_MIN_MODEL or conf < vp.UNDER_GOALS_HIGH_ODD_MIN_CONF
            or edge < vp.UNDER_GOALS_HIGH_ODD_MIN_EDGE):
        return False
    probe = dict(c)
    if market in vp.CARDS_MARKETS and vp._maxima_block(c) is not None:
        probe["confidence"] = min(conf, vp.CONF_MEDIA)
    return vp._v12_football_block(probe) is None


def classify(c: dict) -> tuple[str, list[str]]:
    """-> (tier, flags). Máxima only with every Máxima rule; Tendencia sólida = card filters; else relaxed."""
    flags: list[str] = []
    edge = _f(c.get("edge"))
    books = int(_f(c.get("bookmakers")))
    conf = int(_f(c.get("confidence")))
    if edge < 0:
        flags.append("edge_negativo")
    elif edge < vp.MIN_EDGE:
        flags.append("edge_bajo")
    if edge > vp.MAX_EDGE:
        flags.append("edge_sospechosamente_alto")
    if books < vp.MIN_BOOKS_CARD:
        flags.append(f"solo_{books}_casa" + ("s" if books != 1 else ""))
    if _f(c.get("games")) < 12:
        flags.append("muestra_corta")
    if c.get("venue_split") is False:
        flags.append("sin_split_local_visitante")
    if _f(c.get("avg_odd")) < vp.MIN_ODD:
        flags.append("cuota_baja")
    if _f(c.get("hit_rate")) < vp.MIN_HIT:
        flags.append("hit_rate_bajo")
    if c.get("under_goals_high_odd"):
        flags.append("under_goles_cuota_alta")
    try:
        mx = vp._maxima_block(c) is None
    except Exception:
        mx = False
    if mx:
        return "Máxima", []
    if _card_filters_pass(c):
        return "Tendencia sólida", flags
    if conf >= vp.CONF_MEDIA and edge >= 0:
        return "Media", flags
    return "Opción con riesgo", flags


def _opt_reason(p: dict) -> str:
    line = p.get("line")
    sel = p.get("selection")
    what = f"{p.get('market_label')} {sel}" + (f" {line}" if line is not None else "")
    hits, games, hit = p.get("hits"), p.get("games"), p.get("hit_rate")
    txt = f"{p.get('entity')}: {what} se dio {hits}/{games} ({hit}%) en la muestra"
    if p.get("opp_support") is not None:
        txt += f"; el rival lo respalda en {round(_f(p['opp_support']))}%"
    txt += (f". Probabilidad HBA {p.get('model_prob')}% vs {p.get('fair_prob')}% de las casas sin margen "
            f"(edge {p.get('edge')} p.p.), cuota {p.get('avg_odd')} en {p.get('bookmakers')} casa(s).")
    return txt


def _option(p: dict, in_card: bool = False, tier: Optional[str] = None, flags: Optional[list] = None) -> dict:
    line = p.get("line")
    sel = p.get("selection")
    sel_txt = f"{sel} {line}".strip() if line is not None else str(sel or "")
    if tier is None:
        tier, flags = classify(p)
    hits, games, hit = p.get("hits"), p.get("games"), p.get("hit_rate")
    if hits is None and hit is not None and games:
        try:
            hits = int(round(float(hit) * int(games) / 100.0))
        except (TypeError, ValueError):
            hits = None
    odd = p.get("avg_odd") if p.get("avg_odd") is not None else p.get("odd")
    reason = (p.get("reason") if in_card and p.get("reason") else None) or _opt_reason({**p, "hits": hits, "avg_odd": odd})
    return {
        "match": p.get("match"),
        "kickoff": p.get("kickoff"),
        "league": p.get("league"),
        "fixture_id": p.get("fixture_id"),
        "market": p.get("market_label"),
        "selection": sel_txt,
        "entity": p.get("entity"),
        "tier": tier,
        "odd": odd,
        "bookmakers": p.get("bookmakers"),
        "confidence": p.get("confidence"),
        "model_prob": p.get("model_prob"),
        "fair_prob_market": p.get("fair_prob"),
        "edge_pp": p.get("edge"),
        "hit_rate": hit,
        "hits_games": f"{hits}/{games}" if hits is not None and games else None,
        "flags": flags or [],
        "in_daily_card": in_card,
        "reason": (reason or "")[:240],
    }


def _odd(p: dict) -> Optional[float]:
    try:
        v = float(p.get("odd"))
        return v if v > 1 else None
    except (TypeError, ValueError):
        return None


def _opt_quality(p: dict) -> float:
    return _f(p.get("edge_pp")) * _f(p.get("confidence")) + _f(p.get("model_prob")) * 0.05


def _fixture_options(cands: list[dict], card: list[dict], limit: int = 3) -> list[dict]:
    """Top options for ONE fixture: card picks first (official), then by tier and quality.
    Negative-edge options are shown only when nothing better exists, and are flagged."""
    opts: list[dict] = []
    seen = set()

    def key(p):
        return (p.get("market_label"), p.get("selection"), p.get("line"), p.get("entity"))

    for p in card:
        tier = "Máxima" if p.get("maxima_confianza") else "Tendencia sólida"
        opts.append(_option(p, in_card=True, tier=tier, flags=[]))
        seen.add(key(p))
    rest = []
    for c in cands:
        if key(c) in seen:
            continue
        seen.add(key(c))
        rest.append(_option(c))
    rest.sort(key=lambda o: (TIER_RANK.get(o["tier"], 9), -_opt_quality(o)))
    good = [o for o in rest if "edge_negativo" not in o["flags"]]
    neg = [o for o in rest if "edge_negativo" in o["flags"]]
    pool = good if (good or opts) else neg
    # variety: at most 2 options from the same market family per match
    out = list(opts)
    fam: dict = {}
    for o in out:
        fam[o["market"]] = fam.get(o["market"], 0) + 1
    for o in pool:
        if len(out) >= limit:
            break
        if fam.get(o["market"], 0) >= 1 and len(pool) > limit:
            continue
        fam[o["market"]] = fam.get(o["market"], 0) + 1
        out.append(o)
    if len(out) < limit:
        for o in pool:
            if len(out) >= limit:
                break
            if o not in out:
                out.append(o)
    return out[:limit]


def _leg(o: dict) -> dict:
    return {
        "match": o["match"], "pick": f"{o['market']} · {o['selection']}"
        + (f" ({o['entity']})" if o.get("entity") and o["entity"] not in (o.get("match") or "") else ""),
        "tier": o["tier"], "odd": round(_odd(o), 2), "bookmakers": o.get("bookmakers"),
        "confidence": o.get("confidence"), "model_prob": o.get("model_prob"),
        "hit_rate": o.get("hit_rate"), "kickoff": o.get("kickoff"), "flags": o.get("flags"),
    }


def _range_dist(v: float, lo: float, hi: float) -> float:
    return 0.0 if lo <= v <= hi else min(abs(v - lo), abs(v - hi))


def build_combos(options: list[dict], legs: int, lo: Optional[float], hi: Optional[float]) -> dict:
    """Best 2-3 leg combinadas from different matches. Always returns something when two or more
    matches have options: exact fits first, then the closest."""
    pool = [o for o in options if _odd(o) and o.get("fixture_id") is not None]
    pool.sort(key=lambda o: (TIER_RANK.get(o["tier"], 9), -_opt_quality(o)))
    pool = pool[:14]
    combos = []
    for group in itertools.combinations(pool, legs):
        if len({g["fixture_id"] for g in group}) < legs:
            continue
        total, joint = 1.0, 1.0
        for g in group:
            total *= _odd(g)
            joint *= _f(g.get("model_prob")) / 100.0
        worst = max(TIER_RANK.get(g["tier"], 9) for g in group)
        c = {
            "legs": [_leg(g) for g in group],
            "combined_odd": round(total, 2),
            "joint_model_prob_pct": round(joint * 100.0, 1),
            "weakest_tier": next(k for k, v in TIER_RANK.items() if v == worst),
            "_leg_dist": sum(_range_dist(_odd(g), lo, hi) for g in group) if lo is not None else 0.0,
            "_tot_dist": _range_dist(total, lo, hi) if lo is not None else 0.0,
            "_worst": worst, "_joint": joint,
        }
        risky = worst >= TIER_RANK["Media"] or joint < 0.45 or any("edge_negativo" in (g.get("flags") or []) for g in group)
        c["riskier_than_card_pick"] = bool(risky)
        combos.append(c)
    out: dict = {"legs": legs, "matches_with_options": len({o["fixture_id"] for o in pool})}
    if not combos:
        out["message"] = "Hay opciones en un solo partido; una combinada necesita al menos %d partidos distintos." % legs
        return out

    def clean(cs, label, note):
        res = []
        for c in cs[:2]:
            d = {k: v for k, v in c.items() if not k.startswith("_")}
            d["fit"] = label
            if note:
                d["note"] = note
            res.append(d)
        return res

    if lo is None:
        combos.sort(key=lambda c: (c["_worst"], -c["_joint"]))
        out["best"] = clean(combos, "sin rango pedido", None)
        return out
    out["requested_range"] = [lo, hi]
    exact = [c for c in combos if c["_leg_dist"] == 0.0]
    exact.sort(key=lambda c: (c["_worst"], -c["_joint"]))
    near_leg = sorted(combos, key=lambda c: (round(c["_leg_dist"], 2), c["_worst"], -c["_joint"]))
    by_total = sorted(combos, key=lambda c: (round(c["_tot_dist"], 2), c["_worst"], -c["_joint"]))
    if exact:
        out["by_selection_odds"] = clean(exact, "cada selección dentro del rango", "El total que paga es el producto de las cuotas.")
    else:
        out["by_selection_odds"] = clean(near_leg, "selecciones lo más cerca posible del rango", "Ninguna combinación tiene todas las selecciones dentro del rango exacto.")
    tot_exact = [c for c in by_total if c["_tot_dist"] == 0.0]
    out["by_total_odds"] = clean(
        tot_exact or by_total,
        "total dentro del rango" if tot_exact else "total más cercano al rango",
        None if tot_exact else "Con cuotas reales de selecciones por encima de 1.25, el total de 2 partidos casi siempre supera 1.6.",
    )
    return out


def _safe_leg_text(c: dict) -> str:
    market = (c.get("market_label") or "").strip()
    sel, line = c.get("selection"), c.get("line")
    if sel in ("Over", "Under") and line is not None:
        return f"{market}: {'Más de' if sel == 'Over' else 'Menos de'} {line}"
    return f"{market}: {sel}" if market else str(sel)


def _safe_leg(c: dict) -> dict:
    hits, games = c.get("hits"), c.get("games")
    return {
        "match": c.get("match"),
        "kickoff": c.get("kickoff"),
        "fixture_id": c.get("fixture_id"),
        "pick": _safe_leg_text(c) + (f" ({c.get('entity')})" if c.get("entity_side") in {"home", "away"} and c.get("market") not in {"double_chance", "dnb", "asian_handicap", "euro_handicap"} else ""),
        "family": c.get("market"),
        "odd": round(_f(c.get("avg_odd")), 2),
        "bookmakers": c.get("bookmakers"),
        "model_prob": round(_f(c.get("model_prob")), 1),
        "hit_rate": c.get("hit_rate"),
        "hits_games": f"{hits}/{games}" if hits is not None and games else None,
        "fair_prob_market": c.get("fair_prob"),
        "edge_pp": c.get("edge"),
        "confidence": c.get("confidence"),
        "refund_if_push": bool(c.get("push_refund")),
        "flags": (["edge_negativo"] if _f(c.get("edge")) < 0 else []) + (["pocas_casas"] if int(_f(c.get("bookmakers"))) < 3 else []),
    }


def safe_fixture_legs(cands: list[dict], limit: int = 3) -> list[dict]:
    """Best legs of ONE fixture: highest probability first, one per market family/entity, real odds only."""
    ranked = sorted(
        cands,
        key=lambda c: (-(1 if _f(c.get("avg_odd")) >= 1.12 else 0), -_f(c.get("model_prob")), -_f(c.get("edge"))),
    )
    out, seen = [], set()
    for c in ranked:
        k = (c.get("market"), c.get("entity"))
        if k in seen:
            continue
        seen.add(k)
        out.append(_safe_leg(c))
        if len(out) >= limit:
            break
    return out


def build_safe_combos(legs_by_fixture: dict, target: tuple[float, float], sizes: list[int]) -> dict:
    """Stack 2-4 safe legs (different matches) so the TOTAL lands in the target; most probable first."""
    fixtures = [fid for fid, legs in legs_by_fixture.items() if legs]
    tlo, thi = target
    mid = (tlo + thi) / 2.0
    combos = []
    for k in sizes:
        if k > len(fixtures):
            continue
        for subset in itertools.combinations(fixtures, k):
            for group in itertools.product(*[legs_by_fixture[f] for f in subset]):
                total, joint = 1.0, 1.0
                for g in group:
                    total *= g["odd"]
                    joint *= g["model_prob"] / 100.0
                combos.append((group, total, joint))
    out: dict = {"target_total": [tlo, thi], "fixtures_with_safe_legs": len(fixtures)}
    if not combos:
        out["message"] = "No hay suficientes partidos con selecciones seguras con cuota real para armar una combinada."
        return out

    def pack(item, fit):
        group, total, joint = item
        notes = ["Seguro no es garantizado: la probabilidad conjunta baja con cada selección que se suma y asume partidos independientes."]
        if any("edge_negativo" in g["flags"] for g in group):
            notes.append("Alguna selección tiene edge negativo: las casas la ven más probable de lo que la ve HBA, así que es 'segura' pero con poco valor.")
        if any("pocas_casas" in g["flags"] for g in group):
            notes.append("Alguna cuota sale de menos de 3 casas; verifícala antes de apostar.")
        if any(g["refund_if_push"] for g in group):
            notes.append("En las selecciones con devolución, si hay empate o línea exacta se anula esa selección y la cuota total baja.")
        return {
            "fit": fit,
            "legs": [{k2: v for k2, v in g.items() if k2 not in {"family", "fixture_id"}} for g in group],
            "combined_odd": round(total, 2),
            "joint_prob_pct": round(joint * 100.0, 1),
            "weakest_leg_prob_pct": min(g["model_prob"] for g in group),
            "market_implied_prob_pct": round(100.0 / total, 1),
            "estimated_return_per_unit": round(joint * total, 2),
            "notes": notes,
        }

    exact = [c for c in combos if tlo <= c[1] <= thi]
    exact.sort(key=lambda c: (-c[2], len(c[0])))
    if exact:
        chosen, fit = exact, "total dentro del rango pedido"
    else:
        chosen = sorted(combos, key=lambda c: (round(abs(c[1] - mid), 2), -c[2]))
        fit = "ninguna cae exacto en el rango; esta es la más cercana"
    seen_keys, picked = set(), []
    for c in chosen:
        key = tuple(sorted(g["pick"] for g in c[0]))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        picked.append(pack(c, fit))
        if len(picked) >= 2:
            break
    out["combinadas"] = picked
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


_CTX = threading.local()


def set_user_text(text: Optional[str]) -> None:
    """vip_chat stores the user's last message so the tool still sees it if the model omits `text`."""
    _CTX.text = text or ""


def _league_analysis(league: Optional[str] = None, day: Optional[str] = None, odds_range: Optional[str] = None,
                    legs: Optional[int] = None, text: Optional[str] = None) -> dict:
    """Tool entry point. `text` is the user's message verbatim (used as fallback for every field)."""
    now = datetime.now(BOGOTA)
    text = text or getattr(_CTX, "text", "") or None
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

    # ---- analysis: published card, then caches, then fresh compute under a call budget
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
    relaxed_by_fx: dict = {}
    safe_by_fx: dict = {}
    to_compute: list[dict] = []
    for fx in upcoming:
        fid = fx.get("fixture_id")
        cached = _cached_fixture_picks(fx)
        if cached is not None:
            relaxed_by_fx[fid], safe_by_fx[fid] = cached
            statuses[fid] = "analizado" if (cached[0] or cached[1]) else "sin_mercados_con_cuota_o_muestra"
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
                rel, saf = fut.result(timeout=max(0.1, deadline - time.time()))
            except Exception:
                statuses[fid] = "pendiente_analisis_en_curso"
                continue
            relaxed_by_fx[fid], safe_by_fx[fid] = rel, saf
            if rel or saf:
                statuses[fid] = "analizado"
            elif fm.skip_counter() > skips_before:
                statuses[fid] = "incompleto_limite_de_consultas"
            else:
                try:
                    has_odds = bool(vp.get_fixture_odds(fid)) or bool(vp.get_fixture_odds_extra(fid))
                except Exception:
                    has_odds = False
                statuses[fid] = "sin_mercados_con_cuota_o_muestra" if has_odds else "sin_cuotas_publicadas"

        def _finish():
            pool.shutdown(wait=True)
            fm.end_call_cycle(cycle)
        threading.Thread(target=_finish, daemon=True).start()

    per_match = []
    all_options: list[dict] = []
    legs_by_fx: dict = {}
    per_fx_limit = 3 if len(upcoming) <= 4 else 2
    for fx in upcoming:
        fid = fx.get("fixture_id")
        row = _fx_label(fx)
        row["analysis"] = statuses.get(fid, "no_analizado")
        card = frozen.get(int(fid), []) if fid is not None else []
        opts = _fixture_options(relaxed_by_fx.get(fid) or [], card, limit=per_fx_limit)
        row["options"] = opts
        all_options.extend(opts)
        legs_by_fx[fid] = safe_fixture_legs(safe_by_fx.get(fid) or [], limit=3)
        row["safe_legs"] = legs_by_fx[fid][: (2 if len(upcoming) <= 4 else 1)]
        per_match.append(row)
    base["analysis_by_match"] = per_match
    if len(upcoming) < total_upcoming:
        base["note_partial"] = f"Se analizaron {len(upcoming)} de {total_upcoming} partidos por jugar (los más tempranos / de ligas principales)."
    if rng:
        base["requested_odds_range"] = list(rng)

    # Safe combinada: the requested range is read as the TOTAL odd; default target about 2.0.
    explicit = max(2, min(int(legs), 4)) if legs else legs_specified(text or league)
    sizes = [explicit] if explicit else [2, 3, 4]
    target = rng if rng else (1.85, 2.25)
    base["combinada_segura"] = build_safe_combos(legs_by_fx, target, sizes)
    base["combinada_valor"] = build_combos(all_options, n_legs, rng[0] if rng else None, rng[1] if rng else None)
    base["preferred_view"] = "combinada_segura" if (rng or SAFE_RE.search(_norm(blob))) else "options"
    base["tiers_help"] = {
        "Máxima": "cumple todas las reglas de Máxima confianza de HBA",
        "Tendencia sólida": "cumple los filtros de la tarjeta diaria",
        "Media": "confianza 3 y edge no negativo, pero no cumple todos los filtros de la tarjeta",
        "Opción con riesgo": "filtros relajados: edge bajo/negativo, pocas casas o muestra corta; riesgo mayor que un pick de la tarjeta",
    }
    base["rules"] = (
        "Las opciones usan cuotas reales de casas. Fuera de la tarjeta diaria, el chat muestra también opciones con filtros "
        "relajados, siempre etiquetadas. Una combinada multiplica cuotas y probabilidades (asume partidos independientes): "
        "más selecciones = más riesgo, aunque cada una sea 'segura'. Nunca hay garantía de ganar."
    )
    if not any(r["options"] for r in per_match) and not any(legs_by_fx.values()):
        base["no_picks_reason"] = "Ningún partido tiene mercados con cuota real y muestra suficiente todavía."
    # Most important blocks first, so a long payload can never cut the combinadas off.
    order = ["league", "day", "now", "timezone", "found_matches", "found_upcoming", "note", "note_partial",
             "preferred_view", "requested_odds_range", "combinada_segura", "combinada_valor", "tiers_help", "rules",
             "no_picks_reason", "analysis_by_match", "matches", "dates"]
    ordered = {k: base[k] for k in order if k in base}
    ordered.update({k: v for k, v in base.items() if k not in ordered})
    return ordered


def league_analysis(league: Optional[str] = None, day: Optional[str] = None, odds_range: Optional[str] = None,
                    legs: Optional[int] = None, text: Optional[str] = None) -> dict:
    # An on-demand user request: uses the daily quota down to the cache-only floor, never the warmup budget.
    fm.set_request_mode("user_picks")
    try:
        return _league_analysis(league, day, odds_range, legs, text)
    finally:
        fm.set_request_mode("background")
