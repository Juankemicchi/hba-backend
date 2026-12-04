"""v14 match analysis card for Chat VIP (RADAR-style preview built only from real HBA data).

Sections are computed from the same 15-game team samples the engine uses, bookmaker odds
(no-vig) and the engine's own pick options. A section whose data is missing is omitted
(never estimated or invented). xG and referee data are not available, so they are not shown.
"""

from __future__ import annotations

import time
import unicodedata
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import football_module as fm
import vip_league
import vip_picks as vp

BOGOTA = ZoneInfo("America/Bogota")
_cache: dict = {}
CACHE_TTL = 45 * 60
MIN_SAMPLE = 5


def _norm(s: Optional[str]) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    for junk in (" fc", "fc ", " cf", "cf ", "club ", " club", "deportivo ", "atletico ", "c.f.", "f.c."):
        s = s.replace(junk, " ")
    return " ".join(s.replace(".", " ").replace("-", " ").split())


def _name_score(query: str, name: str) -> float:
    q, n = _norm(query), _norm(name)
    if not q or not n:
        return 0.0
    if q == n:
        return 3.0
    if q in n or n in q:
        return 2.0
    qt, nt = set(q.split()), set(n.split())
    inter = {t for t in qt & nt if len(t) >= 4}
    return 1.0 if inter else 0.0


def find_fixture(home: str, away: Optional[str] = None, days_ahead: int = 3) -> Optional[dict]:
    now = datetime.now(BOGOTA)
    best, best_score = None, 0.0
    for i in range(0, days_ahead + 2):
        usd = (now.date() + timedelta(days=i)).isoformat()
        for fx in vp._all_fixtures_on_utc_date(usd):
            status = (fx.get("status") or "").upper()
            if status in vp._FINISHED_STATUS:
                continue
            dt = vp._parse_kickoff(fx.get("kickoff") or fx.get("date"))
            if dt and dt < now - timedelta(hours=2):
                continue
            h, a = fx.get("home") or "", fx.get("away") or ""
            if away:
                sc = max(_name_score(home, h) + _name_score(away, a), _name_score(home, a) + _name_score(away, h))
                if min(max(_name_score(home, h), _name_score(home, a)), max(_name_score(away, h), _name_score(away, a))) == 0:
                    continue
            else:
                sc = max(_name_score(home, h), _name_score(home, a))
            if sc <= 0:
                continue
            # prefer priority leagues and sooner kickoffs
            pri = 0.3 if fx.get("league_id") in set(vp.ALL_LEAGUE_IDS) else 0.0
            sc = sc + pri - 0.01 * i
            if sc > best_score:
                best, best_score = fx, sc
        if best is not None and best_score >= (4.0 if away else 2.0):
            break
    return best


def _vals(rows: list, key: str) -> list[float]:
    out = []
    for r in rows:
        v = r.get(key)
        if v is None:
            continue
        try:
            out.append(float(v))
        except (TypeError, ValueError):
            pass
    return out


def _avg(v: list[float]) -> Optional[float]:
    return round(sum(v) / len(v), 2) if len(v) >= MIN_SAMPLE else None


def _pct(v: list[float], pred) -> Optional[dict]:
    if len(v) < MIN_SAMPLE:
        return None
    hits = sum(1 for x in v if pred(x))
    return {"pct": round(100.0 * hits / len(v)), "hits": hits, "games": len(v)}


def _team_block(a: Optional[dict]) -> Optional[dict]:
    if not a:
        return None
    rows = [r for r in (a.get("matches") or []) if isinstance(r, dict)]
    if not rows:
        return None
    stat_rows = [r for r in rows if r.get("has_stats") or r.get("corners_for") is not None]
    gt = _vals(rows, "goals_total")
    return {
        "games": len(rows),
        "form": (a.get("form") or "".join(r.get("result") or "" for r in rows))[:5],
        "record": a.get("record"),
        "goals_for": _avg(_vals(rows, "goals_for")),
        "goals_against": _avg(_vals(rows, "goals_against")),
        "goals_total": _avg(gt),
        "over25": _pct(gt, lambda x: x >= 3),
        "over35": _pct(gt, lambda x: x >= 4),
        "btts": _pct(_vals(rows, "btts"), lambda x: x >= 1),
        "clean_sheet": _pct(_vals(rows, "goals_against"), lambda x: x == 0),
        "failed_to_score": _pct(_vals(rows, "goals_for"), lambda x: x == 0),
        "shots": _avg(_vals(stat_rows, "shots")),
        "shots_on_target": _avg(_vals(stat_rows, "shots_on_target")),
        "corners_for": _avg(_vals(stat_rows, "corners_for")),
        "corners_against": _avg(_vals(stat_rows, "corners_against")),
        "corners_total": _avg(_vals(stat_rows, "corners_total")),
        "corners_over85": _pct(_vals(stat_rows, "corners_total"), lambda x: x >= 9),
        "cards": _avg(_vals(stat_rows, "cards")),
        "cards_total": _avg(_vals(stat_rows, "cards_total")),
        "cards_over45": _pct(_vals(stat_rows, "cards_total"), lambda x: x >= 5),
        "stats_games": len(stat_rows),
        "_rows": rows,
    }


def _streaks(name: str, t: dict) -> list[str]:
    rows = t.get("_rows") or []
    out = []
    last5 = rows[:5]
    if len(last5) == 5:
        w = sum(1 for r in last5 if r.get("result") == "W")
        l = sum(1 for r in last5 if r.get("result") == "L")
        if w >= 4:
            out.append(f"{name} ganó {w} de sus últimos 5")
        if l == 0:
            out.append(f"{name} lleva 5 partidos sin perder")
        if l >= 4:
            out.append(f"{name} perdió {l} de sus últimos 5")
    # current run of BTTS / over 2.5
    for key, pred, label in (("btts", lambda r: (r.get("btts") or 0) >= 1, "ambos anotan"),
                             ("goals_total", lambda r: (r.get("goals_total") or 0) >= 3, "más de 2.5 goles")):
        run = 0
        for r in rows:
            if r.get(key) is None or not pred(r):
                break
            run += 1
        if run >= 3:
            out.append(f"{name}: {run} partidos seguidos con {label}")
    gf0 = 0
    for r in rows:
        if r.get("goals_for") is None or r["goals_for"] > 0:
            break
        gf0 += 1
    if gf0 >= 2:
        out.append(f"{name} no anota hace {gf0} partidos")
    return out[:3]


def _no_vig_1x2(odds: dict) -> Optional[dict]:
    table = (odds or {}).get(vp.ODDS_MATCH_WINNER) or {}
    h, d, a = table.get(("Home", None)), table.get(("Draw", None)), table.get(("Away", None))
    if not (h and d and a):
        return None
    books = min(int(h.get("n") or 0), int(d.get("n") or 0), int(a.get("n") or 0))
    inv = [1 / float(x["avg"]) for x in (h, d, a)]
    s = sum(inv)
    if s <= 0:
        return None
    p = [round(100 * x / s, 1) for x in inv]
    return {"home": p[0], "draw": p[1], "away": p[2],
            "odds": {"home": h["avg"], "draw": d["avg"], "away": a["avg"]}, "bookmakers": books,
            "source": "probabilidad implícita sin margen (promedio de casas)"}


def _combined(h: dict, a: dict, key: str) -> Optional[dict]:
    x, y = h.get(key), a.get(key)
    if not x or not y:
        return None
    games = x["games"] + y["games"]
    hits = x["hits"] + y["hits"]
    return {"pct": round(100.0 * hits / games), "hits": hits, "games": games,
            "home_pct": x["pct"], "away_pct": y["pct"]}


def _clean(d):
    if isinstance(d, dict):
        return {k: _clean(v) for k, v in d.items() if v is not None and not str(k).startswith("_")}
    if isinstance(d, list):
        return [_clean(v) for v in d]
    return d


def match_card(home: str, away: Optional[str] = None) -> dict:
    fx = find_fixture(home or "", away)
    if not fx:
        return {"error": "fixture_not_found",
                "message": "No encontré ese partido entre los próximos 3 días. Revisa los nombres de los equipos."}
    fid = fx.get("fixture_id")
    ck = f"{vp._today()}|{fid}"
    hit = _cache.get(ck)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]
    lid = fx.get("league_id")
    fm.set_request_mode("user_picks")
    try:
        ha = vp._analyze_football_team(fx.get("home_id"), lid) if fx.get("home_id") else None
        aa = vp._analyze_football_team(fx.get("away_id"), lid) if fx.get("away_id") else None
        odds = vp.get_fixture_odds(fid) if fid else {}
        try:
            relaxed, safe = vip_league._cached_fixture_picks(fx) or vip_league._compute_worker(fx)
        except Exception:
            relaxed, safe = [], []
    finally:
        fm.set_request_mode("background")
    th, ta = _team_block(ha), _team_block(aa)
    if not th or not ta:
        return {"error": "sample_incomplete",
                "message": "Todavía no tengo la muestra completa de los dos equipos (límite de consultas o liga sin estadísticas). Intenta de nuevo en unos minutos.",
                "match": f"{fx.get('home')} vs {fx.get('away')}"}
    hn, an = fx.get("home"), fx.get("away")
    dt = vp._parse_kickoff(fx.get("kickoff") or fx.get("date"))
    card = {
        "type": "match",
        "fixture_id": fid,
        "match": f"{hn} vs {an}",
        "home": {"name": hn, "logo": fx.get("home_logo")},
        "away": {"name": an, "logo": fx.get("away_logo")},
        "league": fx.get("league"),
        "kickoff": dt.strftime("%Y-%m-%d %H:%M") if dt else None,
        "sample_note": f"Últimos {th['games']} y {ta['games']} partidos (todas las sedes).",
        "sections": {},
    }
    sec = card["sections"]
    sec["context"] = {"home_form": th["form"], "away_form": ta["form"],
                      "home_record": th.get("record"), "away_record": ta.get("record")}
    if th["shots"] is not None and ta["shots"] is not None:
        sec["shots"] = {"home": {"shots": th["shots"], "on_target": th["shots_on_target"]},
                        "away": {"shots": ta["shots"], "on_target": ta["shots_on_target"]}}
    if th["goals_for"] is not None and ta["goals_for"] is not None:
        sec["goals"] = {"home": {"for": th["goals_for"], "against": th["goals_against"], "total": th["goals_total"],
                                 "clean_sheet": th["clean_sheet"], "failed_to_score": th["failed_to_score"]},
                        "away": {"for": ta["goals_for"], "against": ta["goals_against"], "total": ta["goals_total"],
                                 "clean_sheet": ta["clean_sheet"], "failed_to_score": ta["failed_to_score"]}}
    probs = {"over25": _combined(th, ta, "over25"), "over35": _combined(th, ta, "over35"),
             "btts": _combined(th, ta, "btts")}
    probs = {k: v for k, v in probs.items() if v}
    if probs:
        probs["note"] = "Frecuencia en la muestra de ambos equipos (no es probabilidad de casa)."
        sec["probabilities"] = probs
    if th["corners_for"] is not None and ta["corners_for"] is not None:
        sec["corners"] = {"home": {"for": th["corners_for"], "against": th["corners_against"], "total": th["corners_total"]},
                          "away": {"for": ta["corners_for"], "against": ta["corners_against"], "total": ta["corners_total"]},
                          "over85": _combined(th, ta, "corners_over85")}
    if th["cards"] is not None and ta["cards"] is not None:
        sec["discipline"] = {"home_cards": th["cards"], "away_cards": ta["cards"],
                             "cards_total_avg": round(((th["cards_total"] or 0) + (ta["cards_total"] or 0)) / 2, 2)
                             if th["cards_total"] is not None and ta["cards_total"] is not None else None,
                             "over45": _combined(th, ta, "cards_over45"),
                             "note": "Sin datos de árbitro."}
    streaks = _streaks(hn, th) + _streaks(an, ta)
    if streaks:
        sec["streaks"] = streaks
    x12 = _no_vig_1x2(odds)
    if x12 and x12["bookmakers"] >= 2:
        sec["1x2"] = x12
    frozen = vip_league._frozen_by_fixture().get(int(fid), []) if fid else []
    opts = vip_league._fixture_options(relaxed or [], frozen, limit=4) if (relaxed or frozen) else []
    legs = vip_league.safe_fixture_legs(safe or [], limit=3) if safe else []
    if opts or legs:
        sec["picks"] = {
            "options": [{k: o.get(k) for k in ("market", "selection", "entity", "tier", "odd", "bookmakers",
                                                "model_prob", "hit_rate", "hits_games", "in_daily_card", "flags", "reason")}
                        for o in opts],
            "safe_legs": [{k: s.get(k) for k in ("pick", "odd", "bookmakers", "model_prob", "hit_rate", "hits_games", "flags")}
                          for s in legs],
        }
    card = _clean(card)
    _cache[ck] = (time.time(), card)
    if len(_cache) > 300:
        for k in list(_cache)[:100]:
            _cache.pop(k, None)
    return card
