"""Récupération du planning et mise à jour du cache (partagé CLI / MCP)."""

from __future__ import annotations

import os
from datetime import datetime, timedelta

from dotenv import load_dotenv

from .client import AurionClient
from .models import Event
from .store import DATA_DIR, default_window, save_cache


def make_client(debug: bool = False) -> AurionClient:
    load_dotenv()
    user = os.environ.get("AURION_USER")
    pwd = os.environ.get("AURION_PASSWORD")
    if not user or not pwd:
        raise SystemExit(
            "Identifiants manquants : renseigne AURION_USER et AURION_PASSWORD "
            "dans le fichier .env (voir .env.example)."
        )
    return AurionClient(user, pwd, debug_dir=DATA_DIR / "debug" if debug else None)


def fetch(start: datetime | None = None, end: datetime | None = None,
          debug: bool = False) -> list[Event]:
    """Se connecte, récupère le planning semaine par semaine et met le cache à jour.

    On découpe par semaine : c'est ce que fait l'interface Aurion, et certaines
    instances limitent la plage renvoyée en une seule requête.
    """
    if start is None or end is None:
        start, end = default_window()
    client = make_client(debug)
    client.login()
    client.open_planning()

    events: dict[str, Event] = {}
    cur = start
    while cur < end:
        nxt = min(cur + timedelta(days=7), end)
        for e in client.get_events(cur, nxt):
            events[e.uid] = e
        cur = nxt

    result = sorted(events.values(), key=lambda e: e.start)
    save_cache(result, start, end)
    return result
