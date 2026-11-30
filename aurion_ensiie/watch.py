"""Surveillance de plages du planning : signale les changements sans appel d'IA.

Une surveillance mémorise l'état d'une plage de dates. `run_check()` récupère
le planning, compare, et ne signale quelque chose que si la plage a changé.
Prévu pour tourner via cron et prévenir un agent (OpenClaw...) par webhook.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from datetime import date, datetime, time, timedelta
from typing import Callable

import requests

from .models import PARIS, Event
from .store import DATA_DIR, cache_window, default_window, load_cache
from .sync import fetch

WATCH_FILE = DATA_DIR / "watches.json"
SCHEDULER_FILE = DATA_DIR / "watch_runs.json"
MAX_DAYS = 90  # chaque semaine surveillée coûte une requête à Aurion
# Au-delà, la tâche cron ne tourne sans doute pas (ou échoue). Couvre la nuit
# avec la fréquence conseillée (toutes les 2 h de 7 h à 21 h).
STALE_AFTER = timedelta(hours=12)

# Champs comparés. Le titre brut contient déjà matière, type, salle, intervenant
# et commentaire ; comparer les champs découpés ferait remonter de faux
# changements à chaque retouche de l'heuristique de `models.py`.
TRACKED = ("start", "end", "title")

class WatchExists(ValueError):
    """Nom déjà utilisé : add_watch ne remplace jamais une surveillance."""


RANGE_HELP = "this-week, next-week, Nd (N jours à partir d'aujourd'hui) ou AAAA-MM-JJ:AAAA-MM-JJ"


def resolve_range(spec: str, today: date | None = None) -> tuple[date, date]:
    """Plage (bornes incluses) désignée par `spec`, recalculée à chaque vérification."""
    today = today or datetime.now(PARIS).date()
    monday = today - timedelta(days=today.weekday())
    start = end = None
    if spec == "this-week":
        start, end = monday, monday + timedelta(days=6)
    elif spec == "next-week":
        start, end = monday + timedelta(weeks=1), monday + timedelta(days=13)
    elif m := re.fullmatch(r"(\d+)d", spec):
        if int(m.group(1)) >= 1:
            start, end = today, today + timedelta(days=int(m.group(1)) - 1)
    elif m := re.fullmatch(r"(\d{4}-\d{2}-\d{2}):(\d{4}-\d{2}-\d{2})", spec):
        try:
            start, end = date.fromisoformat(m.group(1)), date.fromisoformat(m.group(2))
        except ValueError:
            pass
    if start is None or end is None or start > end:
        raise ValueError(f"plage invalide {spec!r} : attendu {RANGE_HELP}")
    if (end - start).days >= MAX_DAYS:
        raise ValueError(f"plage trop longue ({(end - start).days + 1} jours, max {MAX_DAYS})")
    return start, end


def _bounds(start: date, end: date) -> tuple[datetime, datetime]:
    lo = datetime.combine(start, time.min, tzinfo=PARIS)
    return lo, datetime.combine(end, time.min, tzinfo=PARIS) + timedelta(days=1)


def _snapshot(events: list[Event], start: date, end: date) -> dict[str, dict]:
    lo, hi = _bounds(start, end)
    return {e.uid: e.to_dict() for e in events if lo <= e.start < hi}


def load_watches() -> dict[str, dict]:
    if not WATCH_FILE.exists():
        return {}
    return json.loads(WATCH_FILE.read_text(encoding="utf-8"))


def _save(watches: dict[str, dict]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = WATCH_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(watches, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(WATCH_FILE)


def load_scheduler() -> dict:
    """Passages de `aurion watch check`, toutes surveillances confondues : permet de
    savoir tout de suite si la tâche planifiée existe et fonctionne."""
    if not SCHEDULER_FILE.exists():
        return {"last_attempt": None, "last_success": None, "last_error": None}
    return json.loads(SCHEDULER_FILE.read_text(encoding="utf-8"))


def _record_run(error: str | None) -> None:
    state = load_scheduler()
    now = datetime.now(PARIS).isoformat()
    state["last_attempt"] = now
    if error is None:
        state.update(last_success=now, last_error=None)
    else:
        state["last_error"] = error
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SCHEDULER_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def cron_line() -> str:
    """Ligne crontab à installer. Chemins absolus et dossier de données explicite :
    cron n'a ni le PATH du venv ni l'environnement du serveur MCP, et un autre
    AURION_DATA_DIR ne verrait pas les surveillances créées ici."""
    exe = Path(sys.executable).with_name("aurion")
    exe = str(exe) if exe.exists() else "aurion"
    return f"0 7-21/2 * * * AURION_DATA_DIR={DATA_DIR.resolve()} {exe} watch check"


RESUME = "Les surveillances existantes seront vérifiées dès que ce sera réglé, inutile de les recréer."


def scheduler_health() -> tuple[bool, str]:
    """(la tâche planifiée fonctionne ?, explication et remède si non)."""
    s = load_scheduler()
    if s["last_attempt"] is None:
        return False, ("La tâche planifiée `aurion watch check` n'a jamais tourné : elle n'est "
                       "probablement pas installée, aucune alerte ne sera envoyée. Pour l'installer, "
                       f"ajouter cette ligne avec `crontab -e` sur la machine du serveur : `{cron_line()}`. "
                       + RESUME)
    if s["last_error"]:
        return False, (f"Le dernier passage de `aurion watch check` ({s['last_attempt']}) a échoué : "
                       f"{s['last_error']}. Les changements ne sont pas signalés tant que cette "
                       "erreur n'est pas corrigée (identifiants dans .env, Aurion, webhook "
                       "AURION_NOTIFY_*). " + RESUME)
    age = datetime.now(PARIS) - datetime.fromisoformat(s["last_success"])
    if age > STALE_AFTER:
        return False, (f"Aucun passage de `aurion watch check` depuis {int(age.total_seconds() // 3600)} h : "
                       "la tâche planifiée ne tourne plus, les changements ne sont pas signalés. "
                       f"Vérifier avec `crontab -l` que cette ligne est présente : `{cron_line()}`. "
                       + RESUME)
    return True, ""


def _summary(name: str, w: dict, health: tuple[bool, str] | None = None) -> dict:
    start, end = resolve_range(w["range"])
    snap = w["snapshot"]
    healthy, problem = health or scheduler_health()
    if not healthy:
        status, warning = "stale", problem
    elif w.get("last_check") is None:
        status, warning = "pending", ("La tâche planifiée fonctionne ; cette surveillance sera "
                                      "vérifiée à son prochain passage (d'ici quelques heures).")
    else:
        status, warning = "ok", ""
    out = {
        "name": name,
        "range": w["range"],
        "start": start.isoformat(),
        "end": end.isoformat(),
        "status": status,
        "last_check": w.get("last_check"),
        "baseline_at": w["checked_at"] if snap is not None else None,
        "count": len(snap) if snap is not None else None,
    }
    if warning:
        out["warning"] = warning
    return out


def add_watch(name: str, spec: str) -> dict:
    """Crée une surveillance. Lève ValueError si l'entrée est invalide ou le nom pris."""
    if not re.fullmatch(r"[\w.-]{1,40}", name):
        raise ValueError("nom invalide : lettres, chiffres, « . », « - » ou « _ » (40 max)")
    start, end = resolve_range(spec)
    if name in (existing := load_watches()):
        raise WatchExists(f"une surveillance « {name} » existe déjà (plage {existing[name]['range']}) : "
                         "choisis un autre nom, ou modifie sa plage")
    # checked_at : date de l'état de référence ; last_check : dernier passage
    # réussi de `run_check` (sert à détecter une tâche cron absente).
    w = {"range": spec, "created_at": datetime.now(PARIS).isoformat(), "last_check": None,
         "checked_at": None, "window": None, "snapshot": None}

    # Référence initiale tirée du cache s'il couvre la plage : c'est ce que
    # l'agent a pu voir. Sinon elle sera prise, sans alerte, au prochain check.
    events, fetched = load_cache()
    win = cache_window()
    lo, hi = _bounds(start, end)
    if fetched and win and win[0] <= lo and hi <= win[1]:
        w.update(checked_at=fetched.isoformat(), window=[start.isoformat(), end.isoformat()],
                 snapshot=_snapshot(events, start, end))

    watches = load_watches()
    watches[name] = w
    _save(watches)
    return _summary(name, w)


def update_watch(name: str, spec: str) -> dict:
    """Change la plage d'une surveillance existante. Lève KeyError ou ValueError.

    La référence est conservée sur la partie commune à l'ancienne et à la
    nouvelle plage (un changement survenu entre-temps y sera donc signalé) ;
    les jours ajoutés la prennent dans le cache, comme `add_watch`, ou à défaut
    au prochain passage.
    """
    start, end = resolve_range(spec)
    watches = load_watches()
    if name not in watches:
        raise KeyError(name)
    w = watches[name]
    w["range"] = spec

    # Partie commune à l'ancienne référence et à la nouvelle plage (peut être vide).
    lo = hi = None
    if w["snapshot"] is not None:
        old_start, old_end = (date.fromisoformat(d) for d in w["window"])
        lo, hi = max(start, old_start), min(end, old_end)
        if lo > hi:
            lo = hi = None

    def kept(e: dict) -> bool:
        return lo is not None and lo <= datetime.fromisoformat(e["start"]).date() <= hi

    snap = {u: e for u, e in (w["snapshot"] or {}).items() if kept(e)}
    detail = {"kept": None, "others": None}
    if lo is not None:
        detail["kept"] = {"start": lo.isoformat(), "end": hi.isoformat(), "at": w["checked_at"]}
    if (lo, hi) != (start, end):  # il reste des jours sans référence
        events, fetched = load_cache()
        win = cache_window()
        b_lo, b_hi = _bounds(start, end)
        if fetched and win and win[0] <= b_lo and b_hi <= win[1]:
            snap.update({u: e for u, e in _snapshot(events, start, end).items() if not kept(e)})
            detail["others"] = {"source": "cache", "at": fetched.isoformat()}
            lo, hi = start, end
            if detail["kept"] is None:
                w["checked_at"] = fetched.isoformat()
        else:
            detail["others"] = {"source": "next_check", "at": None}

    if lo is None:
        w.update(window=None, snapshot=None, checked_at=None)
    else:
        w.update(window=[lo.isoformat(), hi.isoformat()], snapshot=snap)
    _save(watches)
    return {**_summary(name, w), "baseline_detail": detail}


def remove_watch(name: str) -> bool:
    watches = load_watches()
    if watches.pop(name, None) is None:
        return False
    _save(watches)
    return True


def list_watches() -> list[dict]:
    health = scheduler_health()
    return [_summary(name, w, health) for name, w in load_watches().items()]


def _diff(old: dict[str, dict], new: dict[str, dict], start: date, end: date) -> dict:
    """Différences entre deux états, limitées aux créneaux qui tombent dans [start, end].

    On part des uid présents dans la plage d'un côté ou de l'autre : un cours
    déplacé hors de la plage apparaît ainsi comme modifié, pas comme supprimé.
    """
    lo, hi = _bounds(start, end)

    def inside(e: dict) -> bool:
        return lo <= datetime.fromisoformat(e["start"]) < hi

    uids = {u for u, e in old.items() if inside(e)} | {u for u, e in new.items() if inside(e)}
    added, removed, modified = [], [], []
    for u in uids:
        o, n = old.get(u), new.get(u)
        if o is None:
            added.append(n)
        elif n is None:
            removed.append(o)
        elif any(o[k] != n[k] for k in TRACKED):
            modified.append({"before": o, "after": n})
    added.sort(key=lambda e: e["start"])
    removed.sort(key=lambda e: e["start"])
    modified.sort(key=lambda m: m["after"]["start"])
    return {"added": added, "removed": removed, "modified": modified}


def run_check(notify: Callable[[list[dict]], None] | None = None) -> list[dict]:
    """Vérifie toutes les surveillances et renvoie celles dont la plage a changé.

    `notify` reçoit les changements avant l'enregistrement du nouvel état : s'il
    lève une exception, rien n'est enregistré et le changement sera de nouveau
    signalé à la prochaine vérification. Chaque passage (réussi ou non) est
    consigné pour `scheduler_health()`.
    """
    try:
        reports = _run_check(notify)
    except (Exception, SystemExit) as exc:  # SystemExit : identifiants absents (sync.py)
        _record_run(f"{type(exc).__name__}: {exc}")
        raise
    _record_run(None)
    return reports


def _run_check(notify: Callable[[list[dict]], None] | None) -> list[dict]:
    watches = load_watches()
    today = datetime.now(PARIS).date()
    ranges, expired = {}, []
    for name, w in watches.items():
        start, end = resolve_range(w["range"], today)
        if end < today:  # plage fixe entièrement passée
            expired.append(name)
        else:
            ranges[name] = (start, end)
    if not ranges:
        if expired:
            _merge_and_save({}, expired)
        return []

    # Une seule synchronisation, qui couvre aussi la fenêtre habituelle du cache
    # (sinon on réduirait le cache utilisé par la CLI et le serveur MCP).
    lo, hi = default_window()
    lo = min(lo, _bounds(min(s for s, _ in ranges.values()), today)[0])
    hi = max(hi, _bounds(today, max(e for _, e in ranges.values()))[1])
    events = fetch(lo, hi)
    if not events and any(watches[n]["snapshot"] for n in ranges):
        raise RuntimeError("Aurion n'a renvoyé aucun créneau : vérification ignorée")

    now = datetime.now(PARIS).isoformat()
    reports, updated = [], {}
    for name, (start, end) in ranges.items():
        w = dict(watches[name])
        new = _snapshot(events, start, end)
        if w["snapshot"] is not None:
            # On ne compare que la partie commune à l'ancienne et à la nouvelle
            # plage : un jour qui entre dans une plage glissante n'est pas un changement.
            old_start, old_end = (date.fromisoformat(d) for d in w["window"])
            common = (max(start, old_start), min(end, old_end))
            if common[0] <= common[1]:
                diff = _diff(w["snapshot"], new, *common)
                if any(diff.values()):
                    reports.append({"watch": name, "range": w["range"], "start": start.isoformat(),
                                    "end": end.isoformat(), **diff})
        w.update(checked_at=now, last_check=now, window=[start.isoformat(), end.isoformat()],
                 snapshot=new)
        updated[name] = w

    if reports and notify:
        notify(reports)
    _merge_and_save(updated, expired)
    return reports


def _merge_and_save(updated: dict[str, dict], expired: list[str]) -> None:
    """Relit le fichier avant d'écrire : une surveillance ajoutée ou supprimée
    (via MCP) pendant la synchronisation n'est pas écrasée."""
    current = load_watches()
    for name, w in updated.items():
        if name in current and current[name]["range"] == w["range"]:
            current[name] = w
    for name in expired:
        current.pop(name, None)
    _save(current)


JOURS = ["lun", "mar", "mer", "jeu", "ven", "sam", "dim"]
FIELDS = (("subject", "matière"), ("kind", "type"), ("room", "salle"),
          ("teacher", "intervenant"), ("extra", "commentaire"))


def _when(d: dict) -> str:
    """Jour et horaire sans dépendre de la locale (`%a` donnerait « Mon »)."""
    s, e = datetime.fromisoformat(d["start"]), datetime.fromisoformat(d["end"])
    return f"{JOURS[s.weekday()]} {s:%d/%m %H:%M}-{e:%H:%M}"


def _short(d: dict) -> str:
    bits = [_when(d), d["subject"] or d["title"]]
    if d["kind"]:
        bits.append(f"[{d['kind']}]")
    if d["room"]:
        bits.append(f"@ {d['room']}")
    if d["teacher"]:
        bits.append(f"({d['teacher']})")
    return " ".join(bits)


def _changes(before: dict, after: dict) -> list[str]:
    out = []
    if _when(before) != _when(after):
        out.append(f"horaire : {_when(before)} -> {_when(after)}")
    for key, label in FIELDS:
        b, a = before[key], after[key]
        if b != a:
            b, a = (" / ".join(v) if isinstance(v, list) else v for v in (b, a))
            out.append(f"{label} : {b or '(vide)'} -> {a or '(vide)'}")
    # Titre modifié sans que le découpage ne le reflète : on montre le brut.
    return out or [f"titre : {before['title']} -> {after['title']}"]


def format_reports(reports: list[dict]) -> str:
    """Résumé texte compact, destiné à être lu par un agent."""
    lines = [
        "Emploi du temps Aurion modifié : message automatique des surveillances "
        "aurion-ensiie (outils watch_*), envoyé seulement en cas de changement.",
        "Légende : + ajouté, - supprimé, ~ modifié. État à jour : get_schedule.",
    ]
    for r in reports:
        s, e = date.fromisoformat(r["start"]), date.fromisoformat(r["end"])
        lines.append(f"\n[{r['watch']}] {r['range']} ({s:%d/%m}-{e:%d/%m})")
        lines += [f"+ {_short(ev)}" for ev in r["added"]]
        lines += [f"- {_short(ev)}" for ev in r["removed"]]
        for m in r["modified"]:
            lines.append(f"~ {_short(m['before'])}")
            lines += [f"    {c}" for c in _changes(m["before"], m["after"])]
    return "\n".join(lines)


def webhook_notifier(url: str, token: str = "", agent_id: str = "") -> Callable[[list[dict]], None]:
    """Envoie les changements à un webhook OpenClaw.

    `/hooks/agent` lance un tour d'agent isolé ; toute autre URL (`/hooks/wake`)
    reçoit un événement système dans la session principale, moins coûteux.
    """
    def notify(reports: list[dict]) -> None:
        text = format_reports(reports)
        if url.rstrip("/").endswith("/agent"):
            payload = {"message": text, "name": "Aurion"}
        else:
            payload = {"text": text, "mode": "now"}
        if agent_id:
            payload["agentId"] = agent_id
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        resp = requests.post(url, json=payload, headers=headers, timeout=15)
        resp.raise_for_status()

    return notify
