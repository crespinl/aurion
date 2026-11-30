"""Ligne de commande : `aurion sync`, `aurion today`, `aurion week`, `aurion ics`..."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta
from itertools import groupby
from pathlib import Path

from .models import PARIS
from .store import CACHE_FILE, DATA_DIR, load_cache, to_ics
from .sync import fetch
from . import watch

JOURS = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"]


def _print_days(events, start, end) -> None:
    sel = [e for e in events if start <= e.start < end]
    if not sel:
        print("Aucun cours sur cette période.")
        return
    for day, evs in groupby(sel, key=lambda e: e.start.date()):
        print(f"\n{JOURS[day.weekday()]} {day:%d/%m}")
        for e in evs:
            line = f"  {e.start:%H:%M}-{e.end:%H:%M}  {e.subject or e.title}"
            if e.kind:
                line += f" [{e.kind}]"
            if e.room:
                line += f"  @ {e.room}"
            print(line)


def _cached_or_fail():
    events, fetched = load_cache()
    if fetched is None:
        sys.exit("Pas encore de cache. Lance d'abord : aurion sync")
    age = datetime.now(PARIS) - fetched
    if age > timedelta(hours=12):
        print(f"(cache vieux de {age.days}j {age.seconds // 3600}h, pense à `aurion sync`)")
    return events


def _watch(a) -> None:
    if a.wcmd == "add":
        try:
            w = watch.add_watch(a.name, a.range)
        except watch.WatchExists as exc:
            sys.exit(f"Erreur : {exc} (`aurion watch update`)")
        except ValueError as exc:
            sys.exit(f"Erreur : {exc}")
        ref = (f"référence : {w['count']} créneaux du cache" if w["baseline_at"]
               else "référence prise au prochain `aurion watch check`")
        print(f"Surveillance « {w['name']} » : {w['start']} -> {w['end']} ({ref})")
    elif a.wcmd == "update":
        try:
            w = watch.update_watch(a.name, a.range)
        except KeyError:
            sys.exit(f"Aucune surveillance « {a.name} »")
        except ValueError as exc:
            sys.exit(f"Erreur : {exc}")
        print(f"Surveillance « {w['name']} » : {w['start']} -> {w['end']}")
    elif a.wcmd == "rm":
        if not watch.remove_watch(a.name):
            sys.exit(f"Aucune surveillance « {a.name} »")
    elif a.wcmd == "list":
        ws = watch.list_watches()
        healthy, problem = watch.scheduler_health()
        if not healthy:
            print(f"! {problem}")
        if not ws:
            print("Aucune surveillance.")
        for w in ws:
            print(f"{w['name']:<16} {w['range']:<24} {w['start']} -> {w['end']}  "
                  f"{w['status']:<8} vérifiée : {w['last_check'] or 'jamais'}")
    elif a.wcmd == "check":
        notify = watch.webhook_notifier(a.notify, os.environ.get("AURION_NOTIFY_TOKEN", ""),
                                        a.agent_id) if a.notify else None
        try:
            reports = watch.run_check(notify)
        except (Exception, SystemExit) as exc:  # Aurion, webhook, identifiants : état inchangé
            sys.exit(f"Erreur : {exc}")
        # Rien sur la sortie standard sans changement : cron n'envoie alors pas de mail.
        if reports:
            print(json.dumps(reports, ensure_ascii=False, indent=2) if a.json
                  else watch.format_reports(reports))


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="aurion", description="Planning AurionWeb ENSIIE")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("sync", help="se connecter et mettre à jour le cache local")
    s.add_argument("--debug", action="store_true",
                   help=f"sauvegarder les pages HTML dans {DATA_DIR / 'debug'}")
    s.add_argument("--weeks", type=int, default=8, help="semaines à venir (défaut 8)")

    sub.add_parser("today", help="cours du jour")
    sub.add_parser("tomorrow", help="cours de demain")
    w = sub.add_parser("week", help="cours de la semaine")
    w.add_argument("--next", action="store_true", help="semaine prochaine")
    sub.add_parser("next", help="prochain cours")

    i = sub.add_parser("ics", help="exporter le cache en .ics")
    i.add_argument("-o", "--output", default="planning-ensiie.ics")

    w = sub.add_parser("watch", help="surveiller une plage et signaler ses changements")
    wsub = w.add_subparsers(dest="wcmd", required=True)
    wa = wsub.add_parser("add", help="créer une surveillance")
    wa.add_argument("name")
    wa.add_argument("range", help=watch.RANGE_HELP)
    wu = wsub.add_parser("update", help="changer la plage d'une surveillance")
    wu.add_argument("name")
    wu.add_argument("range", help=watch.RANGE_HELP)
    wr = wsub.add_parser("rm", help="supprimer une surveillance")
    wr.add_argument("name")
    wsub.add_parser("list", help="lister les surveillances")
    wc = wsub.add_parser("check", help="synchroniser et signaler les changements (pour cron)")
    wc.add_argument("--json", action="store_true", help="sortie JSON")
    wc.add_argument("--notify", metavar="URL", default=os.environ.get("AURION_NOTIFY_URL"),
                    help="webhook à prévenir (défaut : AURION_NOTIFY_URL)")
    wc.add_argument("--agent-id", default=os.environ.get("AURION_NOTIFY_AGENT", ""),
                    help="agent OpenClaw ciblé (défaut : AURION_NOTIFY_AGENT)")

    a = p.parse_args(argv)
    if a.cmd == "watch":
        _watch(a)
        return
    now = datetime.now(PARIS)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)

    if a.cmd == "sync":
        monday = midnight - timedelta(days=midnight.weekday())
        evs = fetch(monday - timedelta(weeks=1), monday + timedelta(weeks=a.weeks), debug=a.debug)
        print(f"{len(evs)} créneaux récupérés, cache : {CACHE_FILE}")
        if a.debug:
            print(f"Pages de débogage : {DATA_DIR / 'debug'}")
        return

    events = _cached_or_fail()

    if a.cmd == "today":
        _print_days(events, midnight, midnight + timedelta(days=1))
    elif a.cmd == "tomorrow":
        d = midnight + timedelta(days=1)
        _print_days(events, d, d + timedelta(days=1))
    elif a.cmd == "week":
        monday = midnight - timedelta(days=midnight.weekday())
        if a.next:
            monday += timedelta(weeks=1)
        _print_days(events, monday, monday + timedelta(days=7))
    elif a.cmd == "next":
        nxt = next((e for e in events if e.end > now), None)
        print(nxt.short() if nxt else "Aucun cours à venir dans le cache.")
    elif a.cmd == "ics":
        Path(a.output).write_text(to_ics(events), encoding="utf-8", newline="")
        print(f"Export : {a.output} ({len(events)} créneaux)")


if __name__ == "__main__":
    main()
