"""Cache local du planning + export iCalendar."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

from .models import PARIS, Event

# Avant de lire AURION_DATA_DIR : sinon la valeur mise dans .env est ignorée.
load_dotenv()
DATA_DIR = Path(os.environ.get("AURION_DATA_DIR", Path.home() / ".aurion-ensiie"))
CACHE_FILE = DATA_DIR / "planning.json"


def save_cache(events: list[Event], window_start: datetime, window_end: datetime) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "fetched_at": datetime.now(PARIS).isoformat(),
        "window": [window_start.isoformat(), window_end.isoformat()],
        "events": [e.to_dict() for e in sorted(events, key=lambda e: e.start)],
    }
    tmp = CACHE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CACHE_FILE)


def load_cache() -> tuple[list[Event], datetime | None]:
    if not CACHE_FILE.exists():
        return [], None
    payload = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    events = [Event.from_dict(d) for d in payload.get("events", [])]
    fetched = payload.get("fetched_at")
    return events, datetime.fromisoformat(fetched) if fetched else None


def cache_window() -> tuple[datetime, datetime] | None:
    """Période couverte par le cache (bornes de la dernière synchronisation)."""
    if not CACHE_FILE.exists():
        return None
    window = json.loads(CACHE_FILE.read_text(encoding="utf-8")).get("window")
    return (datetime.fromisoformat(window[0]), datetime.fromisoformat(window[1])) if window else None


def _ics_escape(s: str) -> str:
    return (
        s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
    )


def _fold(line: str) -> str:
    """Repli des lignes à 75 octets (RFC 5545)."""
    out, cur = [], b""
    for ch in line:
        b = ch.encode()
        if len(cur) + len(b) > 75:
            out.append(cur.decode())
            cur = b" " + b
        else:
            cur += b
    out.append(cur.decode())
    return "\r\n".join(out)


def to_ics(events: list[Event], calname: str = "ENSIIE - Aurion") -> str:
    def utc(dt: datetime) -> str:
        return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    now = utc(datetime.now(timezone.utc))
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//aurion-ensiie//FR",
        "CALSCALE:GREGORIAN",
        f"X-WR-CALNAME:{_ics_escape(calname)}",
        "X-WR-TIMEZONE:Europe/Paris",
    ]
    for e in sorted(events, key=lambda e: e.start):
        summary = e.subject or e.title
        if e.kind:
            summary = f"{summary} ({e.kind})"
        desc = [e.title]
        if e.teacher:
            desc.insert(0, f"Intervenant : {e.teacher}")
        lines += [
            "BEGIN:VEVENT",
            f"UID:{e.uid}",
            f"DTSTAMP:{now}",
            f"DTSTART:{utc(e.start)}",
            f"DTEND:{utc(e.end)}",
            f"SUMMARY:{_ics_escape(summary)}",
        ]
        if e.room:
            lines.append(f"LOCATION:{_ics_escape(e.room)}")
        lines += [f"DESCRIPTION:{_ics_escape(chr(10).join(desc))}", "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(l) for l in lines) + "\r\n"


def default_window(weeks_back: int = 1, weeks_ahead: int = 8) -> tuple[datetime, datetime]:
    today = datetime.now(PARIS).replace(hour=0, minute=0, second=0, microsecond=0)
    monday = today - timedelta(days=today.weekday())
    return monday - timedelta(weeks=weeks_back), monday + timedelta(weeks=weeks_ahead)
