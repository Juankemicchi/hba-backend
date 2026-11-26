"""Chat VIP: Grok with backend tool steps that fetch real HBA stats."""

from __future__ import annotations

import json
import os
from typing import Any, List, Optional

from pydantic import BaseModel
from openai import OpenAI

import football_module as fm
import football_stats as fs
import nba_module as nba
from vip_picks import markets_from_analysis
import vip_league

MAX_MESSAGES = 12
MAX_TOOL_ROUNDS = 3

SYSTEM = (
    "Eres el asistente VIP de HBA Sports Intelligence. Responde en español (Colombia), claro y directo. "
    "Antes de afirmar estadísticas, usa las herramientas para obtener datos reales de HBA. "
    "Nunca inventes hit rates, promedios, alineaciones, cuotas ni resultados. "
    "Si una herramienta falla o no hay muestra suficiente, dilo con claridad. "
    "Cuando hables de un mercado, incluye hit rate, hits/juegos y la línea usada. "
    "Nunca prometas ni garantices ganancias: ninguna apuesta es segura. Puedes proponer picks y combinadas "
    "SOLO si salen de las herramientas de HBA, con su cuota real, nivel de confianza (x/5) y la razón estadística. "
    "No menciones proveedores, APIs ni fuentes técnicas.\n"
    "LIGAS Y COMBINADAS: si el usuario pide un análisis de una liga o competición (Liga MX, Liga BetPlay, Premier, LaLiga, "
    "Serie A, Bundesliga, Ligue 1, Champions, Libertadores, Brasileirão, Saudi, MLS, NBA, etc.), los partidos de hoy o mañana, "
    "una combinada o una cuota objetivo (por ejemplo '1,4-1,6' con coma decimal, o 'combinada segura de cuota ~2'), llama SIEMPRE a "
    "league_analysis (pasa el mensaje del usuario en 'text') ANTES de responder. Nunca digas que no hay datos de una liga sin haberla consultado, "
    "y nunca respondas solo 'no hay picks': siempre entrega algo útil con lo que devuelva la herramienta.\n"
    "Estilo de HBA: el usuario no quiere cuotas altas, quiere cuotas SEGURAS (alta probabilidad, cuota baja). "
    "Cómo responder: (1) lista los partidos con hora de Colombia; (2) si 'preferred_view' es 'combinada_segura' (o pide cuota baja, "
    "segura o un rango como 1,4-1,6), presenta primero 'combinada_segura.combinadas[0]': cada selección con su cuota, probabilidad (model_prob), "
    "hit rate y casas, y luego la cuota total, la probabilidad conjunta y 'estimated_return_per_unit'; di si cae dentro del rango pedido o si es la más cercana. "
    "Aclara que el rango se leyó como cuota TOTAL de la combinada; (3) muestra por partido las 'options' con su etiqueta tier "
    "(Máxima / Recomendado / Media / Opción con riesgo) y explica en una frase por qué; di claramente cuando una opción es de filtros relajados "
    "(edge bajo o negativo, pocas casas, muestra corta) y que es más riesgosa que un pick de la tarjeta diaria; (4) razona cada selección en una frase "
    "(aciertos/partidos y probabilidad HBA vs probabilidad de las casas); (5) incluye siempre las 'notes' de riesgo de la combinada: seguro no es garantizado, "
    "la probabilidad conjunta baja con cada selección y asume partidos independientes. "
    "Si 'found_upcoming' es false, di claramente que no hay partidos por jugar y sugiere las próximas jornadas de 'next_matchdays'. "
    "Si un partido está 'pendiente_analisis_en_curso' o 'incompleto_limite_de_consultas', dile que el análisis de ese partido sigue en proceso y que vuelva a preguntar en un minuto. "
    "Si está 'sin_cuotas_publicadas', explica que las casas aún no publican cuotas ahí. "
    "No hay datos de córners por mitades; si los piden, dilo con claridad. "
    "Termina las respuestas con picks con: '+18. Apuesta bajo tu propia responsabilidad.'"
)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "league_analysis",
            "description": (
                "Análisis a nivel de liga o competición: partidos de hoy/mañana/otro día, picks con cuota real y confianza, "
                "combinadas de 2-3 partidos dentro de un rango de cuotas y la 'combinada segura' (2-4 selecciones de alta probabilidad y cuota baja, total ~2 o el rango pedido). Úsala para 'análisis de la liga mx', 'premier league hoy', "
                "'una combinada de cuota 1,4-1,6 con 2 partidos', 'combinada segura de cuota ~2', etc. Si no se nombra liga, analiza todas las ligas que cubre HBA."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "league": {"type": "string", "description": "Liga o competición tal como la dijo el usuario (Liga MX, premier, champions, NBA...). Vacío si no nombró ninguna."},
                    "day": {"type": "string", "description": "hoy, mañana, pasado mañana, un día de la semana, fin de semana o YYYY-MM-DD. Por defecto hoy."},
                    "odds_range": {"type": "string", "description": "Rango de cuota pedido, tal cual: '1,4-1,6', '1.5 a 2'."},
                    "legs": {"type": "integer", "description": "Partidos de la combinada (2 o 3)."},
                    "text": {"type": "string", "description": "Mensaje original del usuario, completo."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_entities",
            "description": "Busca equipos o jugadores de fútbol y NBA por nombre.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "sport": {"type": "string", "enum": ["football", "nba", "all"]},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "analyze_team",
            "description": "Estadísticas y hit rates de un equipo de fútbol (mismos mercados del dashboard HBA).",
            "parameters": {
                "type": "object",
                "properties": {
                    "team_id": {"type": "integer"},
                    "team": {"type": "string"},
                    "league": {"type": "integer"},
                    "last_n": {"type": "integer"},
                    "venue": {"type": "string", "enum": ["all", "home", "away"]},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "analyze_player",
            "description": "Props de un jugador de fútbol (remates, goles, asistencias, atajadas, etc.).",
            "parameters": {
                "type": "object",
                "properties": {
                    "player_id": {"type": "integer"},
                    "player": {"type": "string"},
                    "last_n": {"type": "integer"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "analyze_nba_player",
            "description": "Props NBA de un jugador (puntos, rebotes, asistencias, etc.).",
            "parameters": {
                "type": "object",
                "properties": {
                    "player_id": {"type": "string"},
                    "player": {"type": "string"},
                    "last_n": {"type": "integer"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_standings",
            "description": "Tabla de posiciones de una liga de fútbol.",
            "parameters": {
                "type": "object",
                "properties": {
                    "league": {"type": "integer"},
                    "season": {"type": "integer"},
                },
                "required": ["league"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_fixtures",
            "description": "Partidos recientes o próximos de un equipo de fútbol.",
            "parameters": {
                "type": "object",
                "properties": {
                    "team_id": {"type": "integer"},
                    "last": {"type": "integer"},
                },
                "required": ["team_id"],
            },
        },
    },
]


class ChatMessage(BaseModel):
    role: str
    content: Optional[str] = None


class ChatRequest(BaseModel):
    messages: List[ChatMessage]


def _client() -> OpenAI:
    key = os.getenv("XAI_API_KEY")
    if not key:
        raise RuntimeError("El chat no está disponible en este momento.")
    return OpenAI(api_key=key, base_url="https://api.x.ai/v1")


def _compact_markets(analysis: dict) -> list[dict]:
    out = []
    for row in markets_from_analysis(analysis):
        rec = row.get("recommend") or {}
        out.append({
            "key": row.get("key"),
            "label": row.get("label"),
            "line": row.get("line"),
            "avg": row.get("avg"),
            "hit_rate": row.get("hit_rate"),
            "yes_rate": row.get("yes_rate"),
            "no_rate": row.get("no_rate"),
            "hits": row.get("hits"),
            "games": row.get("games"),
            "lean": rec.get("lean") or rec.get("side"),
        })
    return out


def _run_tool(name: str, arguments: dict) -> Any:
    args = arguments or {}
    last_n = int(args.get("last_n") or args.get("last") or 10)
    last_n = max(5, min(last_n, 15))
    if name == "league_analysis":
        return vip_league.league_analysis(
            league=args.get("league"),
            day=args.get("day"),
            odds_range=args.get("odds_range"),
            legs=args.get("legs"),
            text=args.get("text"),
        )
    if name == "search_entities":
        query = args.get("query") or ""
        sport = (args.get("sport") or "all").lower()
        out = {}
        if sport in {"all", "football", "futbol", "fútbol"}:
            try:
                out["football"] = fs.search_entities(query)
            except Exception as exc:
                out["football_error"] = str(exc)
        if sport in {"all", "nba"}:
            try:
                out["nba"] = nba.search_nba(query)
            except Exception as exc:
                out["nba_error"] = str(exc)
        return out
    if name == "analyze_team":
        data = fs.analyze_team_props(
            team=args.get("team"),
            team_id=args.get("team_id"),
            league=args.get("league"),
            last_n=last_n,
            venue=args.get("venue") or "all",
        )
        return {
            "team": data.get("team"),
            "form": data.get("form"),
            "record": data.get("record"),
            "markets": _compact_markets(data),
        }
    if name == "analyze_player":
        data = fs.analyze_player_props(
            player=args.get("player"),
            player_id=args.get("player_id"),
            last_n=last_n,
        )
        return {
            "player": data.get("player") or data.get("name"),
            "team": data.get("team"),
            "markets": _compact_markets(data),
        }
    if name == "analyze_nba_player":
        pid = args.get("player_id")
        player = args.get("player")
        try:
            data = nba.analyze_nba_player(player_id=pid, last_n=last_n) if pid else None
        except TypeError:
            data = None
        if data is None:
            try:
                data = nba.analyze_nba_player(player or pid, last_n=last_n)
            except TypeError:
                data = nba.analyze_nba_player(player or pid)
        return {
            "player": data.get("player") or data.get("name") or player,
            "team": data.get("team"),
            "markets": _compact_markets(data) or data.get("markets"),
            "form": data.get("form"),
        }
    if name == "get_standings":
        data = fm.get_standings(int(args["league"]), args.get("season"))
        # compact first 10 rows of first group
        groups = data if isinstance(data, list) else (data.get("groups") or data.get("standings") or [data])
        compact = []
        for group in groups[:2] if isinstance(groups, list) else []:
            rows = group.get("rows") or group.get("table") or group if isinstance(group, dict) else group
            if isinstance(rows, list):
                for row in rows[:12]:
                    compact.append({
                        "rank": row.get("rank"),
                        "team": row.get("team"),
                        "team_id": row.get("team_id"),
                        "played": (row.get("played") or (row.get("all") or {}).get("played")),
                        "points": row.get("points"),
                        "goal_diff": row.get("goal_diff") or row.get("goalsDiff"),
                    })
        return {"standings": compact, "raw_keys": list(data.keys()) if isinstance(data, dict) else None}
    if name == "get_fixtures":
        rows = fm.get_recent_fixtures(int(args["team_id"]), last=last_n)
        return {"fixtures": rows[:12]}
    return {"error": f"Herramienta desconocida: {name}"}


def _safe_tool(name: str, arguments: dict) -> str:
    try:
        result = _run_tool(name, arguments)
        text = json.dumps(result, ensure_ascii=False, default=str)
        limit = 22000 if name == "league_analysis" else 8000
        if len(text) > limit:
            text = text[:limit] + "…"
        return text
    except Exception as exc:
        return json.dumps({"error": str(exc)}, ensure_ascii=False)


def vip_chat(req: ChatRequest) -> dict:
    if not os.getenv("XAI_API_KEY"):
        return {
            "ok": False,
            "error": "El chat no está disponible en este momento. Inténtalo más tarde.",
            "message": None,
        }
    history = []
    for msg in (req.messages or [])[-MAX_MESSAGES:]:
        role = (msg.role or "").lower()
        if role not in {"user", "assistant"}:
            continue
        content = (msg.content or "").strip()
        if not content:
            continue
        history.append({"role": role, "content": content})
    if not history or history[-1]["role"] != "user":
        return {"ok": False, "error": "Envía un mensaje de usuario.", "message": None}

    vip_league.set_user_text(history[-1]["content"])
    messages = [{"role": "system", "content": SYSTEM}] + history
    client = _client()
    used_tools = []
    try:
        for _round in range(MAX_TOOL_ROUNDS + 1):
            try:
                resp = client.chat.completions.create(
                    model=os.getenv("GROK_FAST_MODEL", "grok-4.3"),
                    messages=messages,
                    tools=TOOLS,
                    tool_choice="auto",
                    temperature=0.3,
                    max_tokens=1500,
                    extra_body={"reasoning_effort": "none"},
                )
            except Exception:
                resp = client.chat.completions.create(
                    model="grok-4",
                    messages=messages,
                    tools=TOOLS,
                    tool_choice="auto",
                    temperature=0.3,
                    max_tokens=1500,
                )
            choice = resp.choices[0]
            msg = choice.message
            tool_calls = getattr(msg, "tool_calls", None) or []
            if not tool_calls:
                text = (msg.content or "").strip()
                return {
                    "ok": True,
                    "message": text,
                    "used_tools": used_tools,
                }
            messages.append({
                "role": "assistant",
                "content": msg.content or "",
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    }
                    for tc in tool_calls
                ],
            })
            for tc in tool_calls:
                name = tc.function.name
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except Exception:
                    args = {}
                used_tools.append(name)
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": _safe_tool(name, args),
                })
        return {
            "ok": False,
            "error": "El asistente encadenó demasiadas consultas. Intenta una pregunta más concreta.",
            "message": None,
            "used_tools": used_tools,
        }
    except Exception as exc:
        return {"ok": False, "error": f"No se pudo completar el chat: {exc}", "message": None, "used_tools": used_tools}
