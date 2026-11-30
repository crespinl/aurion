"""Lecture du planning AurionWeb de l'ENSIIE (CLI, export ICS, serveur MCP)."""

from .client import AurionClient, AurionError
from .models import Event

__all__ = ["AurionClient", "AurionError", "Event"]
