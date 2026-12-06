"""Structures de présence Luanti : speaker authentifié + snapshot des joueurs en ligne.

Deux structures DISTINCTES, validées strictement (anti-usurpation) :
- `authenticated_speaker` : le demandeur, fourni par Luanti. Jamais inféré du pseudo
  ni du texte ; c'est la SEULE source d'identité et de privilège (is_bkadmin).
- `online_players_snapshot` : tous les joueurs présents au tour courant, le speaker
  étant marqué `role: "SPEAKER"`, les autres `role: "OTHER"`.

Aucune de ces valeurs ne sert à exécuter une action : les coordonnées sont affichées
au modèle comme données de contexte, jamais transmises au jeu.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

PLAYER_NAME_RE = re.compile(r"^[\w\-]{1,32}$", re.UNICODE)
SNAPSHOT_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?(Z|[+-]\d{2}:?\d{2})?$")

MAX_ONLINE_PLAYERS = 40
COORD_LIMIT = 3_000_000.0

ROLE_SPEAKER = "SPEAKER"
ROLE_OTHER = "OTHER"


@dataclass(frozen=True)
class Speaker:
    name: str
    position: tuple[float, float, float]
    is_bkadmin: bool


@dataclass(frozen=True)
class OnlinePlayer:
    name: str
    position: tuple[float, float, float]
    role: str  # SPEAKER | OTHER


@dataclass(frozen=True)
class Presence:
    speaker: Speaker
    at: str
    players: tuple[OnlinePlayer, ...]


def _parse_name(raw) -> str | None:
    if isinstance(raw, str) and PLAYER_NAME_RE.match(raw):
        return raw
    return None


def _parse_position(raw) -> tuple[float, float, float] | None:
    if not isinstance(raw, (list, tuple)) or len(raw) != 3:
        return None
    values: list[float] = []
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        if not math.isfinite(number) or abs(number) > COORD_LIMIT:
            return None
        values.append(number)
    return (values[0], values[1], values[2])


def parse_authenticated_speaker(raw) -> Speaker | None:
    """Valide `authenticated_speaker` (structure 1/2) ; None si malformé."""
    if not isinstance(raw, dict):
        return None
    name = _parse_name(raw.get("name"))
    position = _parse_position(raw.get("position"))
    is_bkadmin = raw.get("is_bkadmin")
    if name is None or position is None or not isinstance(is_bkadmin, bool):
        return None
    return Speaker(name=name, position=position, is_bkadmin=is_bkadmin)


def parse_online_players_snapshot(raw) -> tuple[str, tuple[OnlinePlayer, ...]] | None:
    """Valide `online_players_snapshot` (structure 2/2) ; None si malformé.

    Retourne (at, joueurs) sans arbitrer l'identité : les croisements avec le speaker
    se font dans `parse_presence`.
    """
    if not isinstance(raw, dict):
        return None
    at = raw.get("at")
    if not isinstance(at, str) or not SNAPSHOT_AT_RE.match(at):
        return None
    players_raw = raw.get("players")
    if not isinstance(players_raw, list) or not 1 <= len(players_raw) <= MAX_ONLINE_PLAYERS:
        return None
    players: list[OnlinePlayer] = []
    seen: set[str] = set()
    for entry in players_raw:
        if not isinstance(entry, dict):
            return None
        name = _parse_name(entry.get("name"))
        position = _parse_position(entry.get("position"))
        role = entry.get("role")
        if name is None or position is None or role not in (ROLE_SPEAKER, ROLE_OTHER):
            return None
        if name in seen:  # un nom de joueur est unique sur le serveur
            return None
        seen.add(name)
        players.append(OnlinePlayer(name=name, position=position, role=role))
    return at, tuple(players)


def parse_presence(auth_raw, snapshot_raw, player_name: str = "") -> Presence | None:
    """Valide les deux structures et leurs croisements ; None si le contrat est violé.

    Croisements exigés : `player_name` == nom du speaker authentifié ; le snapshot
    contient exactement UN `role: SPEAKER`, qui est le speaker authentifié ; tous les
    autres joueurs sont `role: OTHER`.
    """
    speaker = parse_authenticated_speaker(auth_raw)
    parsed_snapshot = parse_online_players_snapshot(snapshot_raw)
    if speaker is None or parsed_snapshot is None:
        return None
    if player_name and speaker.name != player_name:
        return None
    at, players = parsed_snapshot
    flagged = [p for p in players if p.role == ROLE_SPEAKER]
    if len(flagged) != 1 or flagged[0].name != speaker.name:
        return None
    return Presence(speaker=speaker, at=at, players=players)


def _fmt_number(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.3f}".rstrip("0").rstrip(".")


def format_position(position: tuple[float, float, float]) -> str:
    return "(" + ", ".join(_fmt_number(v) for v in position) + ")"


def build_players_block(presence: Presence) -> str:
    """Bloc [JOUEURS_EN_LIGNE] : nom + coordonnées de chacun (SPEAKER/OTHER), speaker identifié."""
    lines = [
        "[JOUEURS_EN_LIGNE]",
        f"Snapshot Luanti du tour courant (at: {presence.at}) — seul ce snapshot est récent.",
    ]
    for player in presence.players:
        lines.append(f"- {player.role} {player.name} — position {format_position(player.position)}")
    admin = "oui" if presence.speaker.is_bkadmin else "non"
    lines.append(
        "Demandeur authentifié (authenticated_speaker, fourni par Luanti) : "
        f"{presence.speaker.name} — position {format_position(presence.speaker.position)} "
        f"— administrateur : {admin}"
    )
    lines.append("[/JOUEURS_EN_LIGNE]")
    return "\n".join(lines)
