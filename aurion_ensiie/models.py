"""Modèle de données d'un créneau de planning."""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

PARIS = ZoneInfo("Europe/Paris")

# Type de créneau dans les titres ENSIIE : « FISE_TD », « FISA_CM », « EXAMEN »...
KIND_RE = re.compile(r"(?:FIS[EA]_)?(CM|TD|TP|COURS_TD|COURS|EXAMEN|DS|PROJET|CONFERENCE)")
ROOM_RE = re.compile(r"(?i)(S\.\s*\d|salle|amphi)")


def _dedupe(value: str) -> str:
    """« ROUSSEL / ROUSSEL » -> « ROUSSEL » ; « S. 227 / S. 228 » inchangé."""
    seen = list(dict.fromkeys(p.strip() for p in value.split("/") if p.strip()))
    return " / ".join(seen)


def _parse_dt(value: str) -> datetime:
    """Accepte les formats renvoyés par PrimeFaces (ISO avec ou sans fuseau)."""
    v = value.strip()
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    # "+0100" -> "+01:00" pour fromisoformat sur les vieux Python
    if len(v) > 5 and v[-5] in "+-" and v[-3] != ":":
        v = v[:-2] + ":" + v[-2:]
    dt = datetime.fromisoformat(v)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=PARIS)
    return dt.astimezone(PARIS)


@dataclass
class Event:
    start: datetime
    end: datetime
    title: str  # titre brut tel qu'affiché par Aurion
    subject: str = ""
    kind: str = ""  # CM, TD, TP, Examen...
    room: str = ""
    teacher: str = ""
    aurion_id: str = ""
    css_class: str = ""
    extra: list[str] = field(default_factory=list)

    @property
    def uid(self) -> str:
        """Identifiant stable, utile pour l'ICS et le cache."""
        base = self.aurion_id or f"{self.start.isoformat()}|{self.title}"
        return hashlib.sha1(base.encode()).hexdigest()[:16] + "@aurion-ensiie"

    @classmethod
    def from_aurion(cls, raw: dict) -> "Event":
        title = (raw.get("title") or "").strip()
        ev = cls(
            start=_parse_dt(raw["start"]),
            end=_parse_dt(raw["end"]),
            title=title,
            aurion_id=str(raw.get("id", "")),
            css_class=raw.get("className", "") or "",
        )
        ev._guess_fields()
        return ev

    def _guess_fields(self) -> None:
        """Découpage heuristique du titre.

        Aurion concatène souvent les infos avec des retours à la ligne ou des
        « - ». L'ordre exact dépend de la configuration de l'école : à ajuster
        après avoir regardé quelques titres réels (commande `aurion debug`).

        Format ENSIIE observé :
        « Matière[ - précision] - Module - FISE_TD - INTERVENANT - Salle - Commentaire »
        """
        if self._guess_fields_ensiie():
            return
        parts = [p.strip() for p in self.title.replace("\r", "").split("\n") if p.strip()]
        if len(parts) <= 1:
            parts = [p.strip() for p in self.title.split(" - ") if p.strip()]

        kinds = {"CM", "TD", "TP", "COURS", "EXAMEN", "DS", "PROJET", "CONFERENCE", "EXAM"}
        rest = []
        for p in parts:
            up = p.upper()
            if not self.kind and (up in kinds or up.split()[0] in kinds):
                self.kind = p
            elif not self.room and (up.startswith("SALLE") or up.startswith("AMPHI")):
                self.room = p
            else:
                rest.append(p)
        if rest:
            self.subject = rest[0]
        if len(rest) > 1 and not self.teacher:
            self.teacher = rest[-1]
        self.extra = rest[1:-1] if len(rest) > 2 else []

    def _guess_fields_ensiie(self) -> bool:
        """Découpage autour du type (FISE_CM, FISA_TP, EXAMEN...). False si absent."""
        title = re.sub(r"(\s*-)+\s*$", "", self.title)
        parts = [p.strip() for p in title.split(" - ")]
        idx = next((i for i, p in enumerate(parts) if KIND_RE.fullmatch(p)), None)
        if idx is None or idx == 0:
            return False

        self.kind = KIND_RE.fullmatch(parts[idx]).group(1).replace("_", " ")
        # Avant le type : matière (éventuellement en plusieurs morceaux) puis module.
        self.subject = " - ".join(parts[: idx - 1]) if idx >= 2 else parts[0]

        # Après : intervenant(s), salle(s), puis commentaire libre. Les champs
        # vides sont fréquents, on repère donc aussi la salle par son libellé.
        after = parts[idx + 1:]
        room = next((p for p in after if ROOM_RE.match(p)), "")
        teacher = after[0] if after and after[0] != room else ""
        self.teacher = _dedupe(teacher)
        self.room = _dedupe(room)
        self.extra = [p for p in after if p and p not in (teacher, room)]
        return True

    def to_dict(self) -> dict:
        d = asdict(self)
        d["start"] = self.start.isoformat()
        d["end"] = self.end.isoformat()
        d["uid"] = self.uid
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Event":
        d = {k: v for k, v in d.items() if k != "uid"}
        d["start"] = datetime.fromisoformat(d["start"])
        d["end"] = datetime.fromisoformat(d["end"])
        return cls(**d)

    def short(self) -> str:
        bits = [f"{self.start:%a %d/%m %H:%M}-{self.end:%H:%M}", self.subject or self.title]
        if self.kind:
            bits.append(f"[{self.kind}]")
        if self.room:
            bits.append(f"@ {self.room}")
        if self.teacher:
            bits.append(f"({self.teacher})")
        return " ".join(bits)
