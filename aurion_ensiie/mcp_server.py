"""Serveur MCP : expose le planning AurionWeb à un agent (Claude Desktop, Claude Code...).

Lancement : `aurion-mcp` (transport stdio). Les outils lisent d'abord le cache
local et ne se reconnectent à Aurion que si on le demande ou si le cache est vieux.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

try:  # SDK MCP 2.x
    from mcp.server.mcpserver import MCPServer as _Server
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # SDK MCP 1.x
    from mcp.server.fastmcp import FastMCP as _Server
    from mcp.server.fastmcp.exceptions import ToolError

from .models import PARIS, Event
from .store import load_cache
from .sync import fetch
from . import watch

INSTRUCTIONS = """\
Emploi du temps ENSIIE de l'utilisateur (AurionWeb). Dates AAAA-MM-JJ, heures HH:MM, heure de Paris.

Lecture : get_day, get_schedule, get_next_class, find_free_slots, search_classes. Les données
viennent d'un cache rafraîchi toutes les 6 h ; get_schedule(refresh=True) seulement si
l'utilisateur veut une information à jour à la minute (plus lent, se connecte à Aurion).

Surveillance : pour être averti des changements d'une période (ex. la semaine prochaine), utilise
watch_add au lieu de relire le planning régulièrement. Une tâche planifiée, hors de toi, compare
le planning toutes les quelques heures et t'envoie un message « Emploi du temps Aurion modifié »
seulement si la plage a changé ; sans message, rien n'a changé.
- Une surveillance par besoin. Évite les plages qui se chevauchent : chaque changement serait
  signalé plusieurs fois. Préfère les plages relatives (next-week, 14d), qui avancent seules.
- Seuls les changements postérieurs à l'état de référence (baseline_at) sont signalés.
- Si une surveillance a le status « stale », les alertes ne fonctionnent pas : préviens
  l'utilisateur. Pour changer une plage : watch_update (watch_add refuse un nom existant).
- Supprime les surveillances inutiles (watch_remove) ; les plages fixes passées disparaissent seules.
"""

mcp = _Server("aurion-ensiie", instructions=INSTRUCTIONS)

MAX_CACHE_AGE = timedelta(hours=6)


def _events(refresh: bool = False) -> tuple[list[Event], datetime | None]:
    events, fetched = load_cache()
    stale = fetched is None or datetime.now(PARIS) - fetched > MAX_CACHE_AGE
    if refresh or stale:
        try:
            events = fetch()
            fetched = datetime.now(PARIS)
        except Exception as exc:  # on retombe sur le cache plutôt que d'échouer
            if not events:
                raise ToolError(f"Impossible de joindre Aurion : {exc}") from exc
    return events, fetched


# Le SDK MCP masque le texte des exceptions autres que ToolError : on valide
# donc les entrées ici pour que l'agent sache comment corriger son appel.
def _parse_day(value: str, name: str) -> date:
    if not value:
        return datetime.now(PARIS).date()
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ToolError(f"`{name}` doit être une date AAAA-MM-JJ (reçu : {value!r})") from None


def _parse_time(value: str, name: str) -> time:
    try:
        return time.fromisoformat(value)
    except ValueError:
        raise ToolError(f"`{name}` doit être une heure HH:MM (reçu : {value!r})") from None


def _day_bounds(d: date) -> tuple[datetime, datetime]:
    start = datetime.combine(d, time.min, tzinfo=PARIS)
    return start, start + timedelta(days=1)


def _fmt(events: list[Event], fetched: datetime | None) -> dict:
    return {
        "cache_updated_at": fetched.isoformat() if fetched else None,
        "count": len(events),
        "events": [e.to_dict() for e in events],
    }


@mcp.tool()
def get_schedule(start_date: str, end_date: str, refresh: bool = False) -> dict:
    """Cours entre deux dates incluses (format AAAA-MM-JJ, heure de Paris).

    `refresh=True` force une reconnexion à Aurion (plus lent).
    """
    if not start_date or not end_date:
        raise ToolError("`start_date` et `end_date` sont obligatoires (AAAA-MM-JJ)")
    start, end = _parse_day(start_date, "start_date"), _parse_day(end_date, "end_date")
    if start > end:
        raise ToolError(f"`start_date` ({start}) est après `end_date` ({end})")
    events, fetched = _events(refresh)
    s, _ = _day_bounds(start)
    _, e = _day_bounds(end)
    return _fmt([ev for ev in events if s <= ev.start < e], fetched)


@mcp.tool()
def get_day(day: str = "") -> dict:
    """Cours d'une journée (AAAA-MM-JJ). Vide = aujourd'hui."""
    d = _parse_day(day, "day")
    events, fetched = _events()
    s, e = _day_bounds(d)
    return _fmt([ev for ev in events if s <= ev.start < e], fetched)


@mcp.tool()
def get_next_class() -> dict:
    """Le prochain cours (ou celui en cours) à partir de maintenant."""
    now = datetime.now(PARIS)
    events, fetched = _events()
    nxt = next((ev for ev in events if ev.end > now), None)
    return {
        "cache_updated_at": fetched.isoformat() if fetched else None,
        "now": now.isoformat(),
        "in_progress": bool(nxt and nxt.start <= now),
        "event": nxt.to_dict() if nxt else None,
    }


@mcp.tool()
def find_free_slots(day: str = "", day_start: str = "08:00", day_end: str = "19:00",
                    min_minutes: int = 30) -> dict:
    """Créneaux libres d'une journée entre `day_start` et `day_end` (HH:MM)."""
    d = _parse_day(day, "day")
    lo = datetime.combine(d, _parse_time(day_start, "day_start"), tzinfo=PARIS)
    hi = datetime.combine(d, _parse_time(day_end, "day_end"), tzinfo=PARIS)
    if lo >= hi:
        raise ToolError(f"`day_start` ({day_start}) doit être avant `day_end` ({day_end})")
    if min_minutes < 0:
        raise ToolError(f"`min_minutes` doit être positif ou nul (reçu : {min_minutes})")
    events, fetched = _events()
    busy = sorted((ev for ev in events if ev.end > lo and ev.start < hi), key=lambda e: e.start)

    free, cur = [], lo
    for ev in busy:
        if ev.start > cur and (ev.start - cur) >= timedelta(minutes=min_minutes):
            free.append({"start": cur.isoformat(), "end": ev.start.isoformat()})
        cur = max(cur, ev.end)
    if hi > cur and (hi - cur) >= timedelta(minutes=min_minutes):
        free.append({"start": cur.isoformat(), "end": hi.isoformat()})
    return {"cache_updated_at": fetched.isoformat() if fetched else None, "free": free}


@mcp.tool()
def search_classes(query: str, upcoming_only: bool = True) -> dict:
    """Recherche par matière, salle, type ou intervenant (insensible à la casse)."""
    q = query.lower()
    now = datetime.now(PARIS)
    events, fetched = _events()
    hits = [
        ev for ev in events
        if q in " ".join([ev.title, ev.subject, ev.room, ev.teacher, ev.kind]).lower()
        and (not upcoming_only or ev.end > now)
    ]
    return _fmt(hits, fetched)


STALE_ADVICE = (" Préviens l'utilisateur ; en attendant, consulte get_schedule toi-même "
                "pour les périodes surveillées.")


def _annotate(w: dict) -> dict:
    """Ajoute à une surveillance les conseils destinés à l'agent."""
    if w["status"] == "stale":
        w["warning"] += STALE_ADVICE
    overlaps = [o["name"] for o in watch.list_watches()
                if o["name"] != w["name"] and o["start"] <= w["end"] and w["start"] <= o["end"]]
    if overlaps:
        w["overlaps"] = overlaps
    return w


def _d(iso: str) -> str:
    return f"{datetime.fromisoformat(iso):%d/%m}"


def _dt(iso: str) -> str:
    return f"{datetime.fromisoformat(iso):%d/%m %H:%M}"


def _overlap_note(w: dict) -> str:
    if "overlaps" not in w:
        return ""
    return (" Chevauche " + ", ".join(w["overlaps"]) + " : les changements communs seront "
            "signalés en double ; supprime l'une des surveillances si c'est inutile.")


@mcp.tool()
def watch_add(name: str, range: str) -> dict:
    """Surveille une plage : tu recevras un message « Emploi du temps Aurion modifié »
    (envoyé par webhook) seulement si elle change.

    `range` : this-week, next-week, Nd (N jours à partir d'aujourd'hui, ex. 7d)
    ou AAAA-MM-JJ:AAAA-MM-JJ. Les plages relatives glissent avec le temps.
    Erreur si le nom existe déjà : pour changer une plage, utilise watch_update.
    La réponse contient `status` (voir watch_list), une `note` sur l'état de
    référence et, si la plage chevauche d'autres surveillances, `overlaps`.
    """
    try:
        w = _annotate(watch.add_watch(name, range))
    except watch.WatchExists as exc:
        raise ToolError(f"{exc} avec watch_update") from None
    except ValueError as exc:
        raise ToolError(str(exc)) from None

    if w["baseline_at"]:
        note = (f"Référence : état du cache au {_dt(w['baseline_at'])} ({w['count']} créneaux). "
                "Tout changement par rapport à cet état sera signalé, y compris s'il a eu lieu "
                "entre cette date et maintenant.")
    else:
        note = ("Référence prise à la prochaine vérification planifiée : les changements "
                "d'ici là ne seront pas signalés.")
    w["note"] = note + " Vérification toutes les quelques heures, pas en temps réel." + _overlap_note(w)
    return w


@mcp.tool()
def watch_update(name: str, range: str) -> dict:
    """Change la plage d'une surveillance existante (même syntaxe que watch_add).

    La référence est conservée sur la partie commune à l'ancienne et à la
    nouvelle plage ; les jours ajoutés la prennent dans le cache (voir `note`).
    """
    try:
        w = _annotate(watch.update_watch(name, range))
    except KeyError:
        raise ToolError(f"Aucune surveillance « {name} » (voir watch_list)") from None
    except ValueError as exc:
        raise ToolError(str(exc)) from None
    kept, others = w["baseline_detail"]["kept"], w["baseline_detail"]["others"]
    parts = []
    if kept:
        parts.append(f"Du {_d(kept['start'])} au {_d(kept['end'])} : référence conservée "
                     f"(état du {_dt(kept['at'])}).")
    if others:
        where = "Autres jours de la plage" if kept else "Toute la plage"
        if others["source"] == "cache":
            parts.append(f"{where} : état du cache au {_dt(others['at'])}.")
        else:
            parts.append(f"{where} : référence prise à la prochaine vérification planifiée, "
                         "sans alerte d'ici là.")
    from_cache = bool(others and others["source"] == "cache")
    if kept or from_cache:
        parts.append("Tout changement par rapport à "
                     + ("ces états" if kept and from_cache else "cet état") + " sera signalé.")
    w["note"] = " ".join(p for p in parts if p) + _overlap_note(w)
    del w["baseline_detail"]
    return w


@mcp.tool()
def watch_list() -> dict:
    """Surveillances actives, avec la plage de dates qu'elles couvrent aujourd'hui.

    `status` : ok (vérifiée, alertes fonctionnelles), pending (alertes
    fonctionnelles, pas encore vérifiée) ou stale (tâche planifiée absente ou en
    échec : aucune alerte ne sera envoyée). `scheduler` donne l'état de cette tâche.
    """
    healthy, problem = watch.scheduler_health()
    runs = watch.load_scheduler()
    scheduler = {"ok": healthy, "last_success": runs["last_success"]}
    if problem:
        scheduler["problem"] = problem + STALE_ADVICE
    ws = [_annotate(w) for w in watch.list_watches()]
    for w in ws:
        if w["status"] == "stale":  # déjà expliqué une fois dans `scheduler`
            w.pop("warning")
    return {"scheduler": scheduler, "watches": ws}


@mcp.tool()
def watch_remove(name: str) -> dict:
    """Arrête une surveillance."""
    if not watch.remove_watch(name):
        raise ToolError(f"Aucune surveillance « {name} »")
    return {"removed": name}


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
