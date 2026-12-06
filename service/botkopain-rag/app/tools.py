"""Outils du bot : parsing strict des marqueurs, validation d'arguments, exécution.

Trois familles de marqueurs :
- exécutés CÔTÉ SERVICE (comme Bones) : `search_death_coordinates`, `search_loki`
  (ce dernier réservé aux admins — garde `authenticated_speaker.is_bkadmin`, jamais
  inféré du pseudo ni du texte) ;
- JAMAIS exécutés côté service : `create_area`, `request_remove_area` → transformés
  en champ `actions` de la réponse (uuid généré côté service, max 1) ; c'est le jeu
  qui exécute et qui annonce le résultat ;
- tout le reste est rejeté.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from . import loki, messages
from . import mailbox
from .config import Config

TOOL_NAME = "search_death_coordinates"
TOOL_SEARCH_LOKI = "search_loki"
TOOL_CREATE_AREA = "create_area"
TOOL_REQUEST_REMOVE_AREA = "request_remove_area"
TOOL_LEAVE_MESSAGE = "leave_message"

EXECUTED_TOOLS = {TOOL_NAME, TOOL_SEARCH_LOKI, TOOL_LEAVE_MESSAGE}
ACTION_TOOLS = {TOOL_CREATE_AREA, TOOL_REQUEST_REMOVE_AREA}
ALLOWED_TOOLS = EXECUTED_TOOLS | ACTION_TOOLS

# Tolérant aux coquilles du modèle observées en réel : TOOOL_CALL, TOOLCALL, tool call...
_TOOL_CALL_RE = re.compile(r"T?O{1,3}L[_\s]?CALL\s*:\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*)\)", re.IGNORECASE)

# Boîte à messages injectée au démarrage (app.main) — restera None si indisponible.
mailbox_store = None


def set_mailbox_store(store) -> None:
    """Injection de la MailboxStore (persistance des messages à livrer)."""
    global mailbox_store
    mailbox_store = store
_KV_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^,\s]+))")
_USERNAME_RE = re.compile(r"^[\w \-]{1,32}$", re.UNICODE)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}( \d{2}:\d{2})?$")

_MONTHS_FR = [
    "janvier", "février", "mars", "avril", "mai", "juin",
    "juillet", "août", "septembre", "octobre", "novembre", "décembre",
]
_DAYS_FR = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]


class ToolUnavailable(Exception):
    """Le service d'outils (Bones) ne répond pas."""


@dataclass
class ToolContext:
    """Contexte d'exécution : identité et privilège viennent UNIQUEMENT de Luanti."""

    player: str = ""
    is_bkadmin: bool = False
    is_public_session: bool = False
    limiter: object | None = None

    @property
    def allow_full_ips(self) -> bool:
        """IP complètes seulement en session privée ET bkadmin."""
        return self.is_bkadmin and not self.is_public_session


def parse_tool_call(text: str) -> dict | None:
    """Extrait un TOOL_CALL strict (le premier) ; None si absent, inconnu ou invalide."""
    if not text:
        return None
    match = _TOOL_CALL_RE.search(text)
    if not match:
        return None
    name = match.group(1)
    if name not in ALLOWED_TOOLS:
        return None
    args: dict[str, str] = {}
    for key, dq, sq, bare in _KV_RE.findall(match.group(2)):
        args[key] = dq or sq or bare
    return {"name": name, "args": args}


def validate_args(name: str, raw_args: dict, default_username: str) -> dict:
    """Assainit les arguments (aucun eval) : valeurs autorisées uniquement."""
    if name == TOOL_NAME:
        clean: dict = {}
        username = (raw_args.get("username") or "").strip()
        if username and _USERNAME_RE.match(username) and username.lower() not in ("botkopain", "kopain", "bk"):
            clean["username"] = username
        else:
            clean["username"] = default_username
        for date_key in ("start_date", "end_date", "date"):
            value = (raw_args.get(date_key) or "").strip()
            if value and _DATE_RE.match(value):
                clean[date_key] = value
        limit_raw = (raw_args.get("limit") or "").strip()
        if limit_raw.isdigit():
            clean["limit"] = max(1, min(10, int(limit_raw)))
        else:
            clean["limit"] = 3
        return clean
    if name == TOOL_SEARCH_LOKI:
        return {
            # player ABSENT = mode CONNEXIONS (« qui s'est connecté ») — jamais de
            # repli silencieux sur le demandeur, qui fausserait la réponse.
            "player": loki.validate_player(raw_args.get("player"), ""),
            "minutes": loki.validate_minutes(raw_args.get("minutes")),
            "filter": loki.validate_filter(raw_args.get("filter")),
        }
    if name == TOOL_LEAVE_MESSAGE:
        recipient = loki.validate_player(raw_args.get("player"), "")
        if not recipient or recipient == default_username:
            return {}  # destinataire exigé et distinct de l'expéditeur
        return {"player": recipient, "message": mailbox.sanitize_text(raw_args.get("message"))}
    if name == TOOL_REQUEST_REMOVE_AREA:
        area_raw = (raw_args.get("area_id") or "").strip()
        if area_raw.isdigit():
            return {"area_id": max(1, min(10_000_000, int(area_raw)))}
        return {}
    # create_area() n'argumente rien — et aucun autre champ (requester/owner/pos1/
    # pos2/recursive) n'est jamais retransmis.
    return {}


def build_action(tool_call: dict | None) -> dict | None:
    """Transforme un marqueur d'action en entrée `actions` — JAMAIS exécuté côté service.

    Sortie bornée : {id, type} ou {id, type, area_id} uniquement. Aucun champ
    requester/owner/pos1/pos2/recursive ne sort d'ici, quel que soit le marqueur.
    Au plus une action par réponse (le premier marqueur seul est transformé).
    """
    if not isinstance(tool_call, dict):
        return None
    name = tool_call.get("name")
    if name == TOOL_CREATE_AREA:
        return {"id": str(uuid.uuid4()), "type": "create_area"}
    if name == TOOL_REQUEST_REMOVE_AREA:
        clean = validate_args(name, tool_call.get("args") or {}, "")
        if "area_id" not in clean:
            return None
        return {"id": str(uuid.uuid4()), "type": "request_remove_area", "area_id": clean["area_id"]}
    return None


def current_time_text(tz_name: str = "Europe/Paris") -> str:
    """Date/heure courante en français (fournie en contexte, pas via un outil)."""
    try:
        now = datetime.now(ZoneInfo(tz_name))
    except Exception:  # noqa: BLE001 - repli sur l'heure locale
        now = datetime.now()
    text = (
        f"{_DAYS_FR[now.weekday()]} {now.day} {_MONTHS_FR[now.month - 1]} {now.year}, "
        f"{now.hour:02d}:{now.minute:02d} ({tz_name})"
    )
    return text


def current_date_iso(tz_name: str = "Europe/Paris") -> str:
    """Date courante (AAAA-MM-JJ) — horodatage de preuve des profils."""
    try:
        return datetime.now(ZoneInfo(tz_name)).date().isoformat()
    except Exception:  # noqa: BLE001 - repli sur la date locale
        return datetime.now().date().isoformat()


def _post_json(url: str, payload: dict, timeout: float) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - URL interne configurable
        return json.loads(response.read().decode("utf-8"))


async def exec_tool(name: str, args: dict, cfg: Config, default_username: str, ctx: ToolContext | None = None) -> str:
    """Exécute un outil APPROUVÉ ; renvoie un texte injectable dans le prompt.

    Les outils d'action (create_area, request_remove_area) ne sont jamais exécutés
    ici : ils passent par `build_action` et le champ `actions` de la réponse.
    """
    if name not in EXECUTED_TOOLS:
        return "Outil inconnu." if name not in ACTION_TOOLS else (
            "Action non exécutée par ce service : elle est transmise au jeu, "
            "qui annoncera le résultat."
        )
    if name == TOOL_SEARCH_LOKI:
        return await _exec_search_loki(args, cfg, ctx)
    if name == TOOL_LEAVE_MESSAGE:
        return await _exec_leave_message(args, cfg, ctx)
    if not cfg.bones_url:
        raise ToolUnavailable("service Bones non configuré")
    clean = validate_args(name, args, default_username)
    payload = {
        "username": clean["username"],
        "start_date": clean.get("start_date"),
        "end_date": clean.get("end_date"),
        "date": clean.get("date"),
        "limit": clean["limit"],
    }
    payload = {k: v for k, v in payload.items() if v is not None}
    try:
        response = await asyncio.to_thread(
            _post_json, f"{cfg.bones_url}/search_bones", payload, cfg.bones_timeout_s
        )
    except (urllib.error.URLError, OSError, ValueError, TimeoutError) as exc:
        raise ToolUnavailable(str(exc)) from exc
    if isinstance(response, dict):
        if response.get("error"):
            return f"Erreur du service de recherche : {response['error']}"
        if response.get("result"):
            return str(response["result"])
    return "Aucune coordonnée de mort trouvée."


async def _exec_search_loki(args: dict, cfg: Config, ctx: ToolContext | None) -> str:
    """search_loki : ouvert à TOUS les joueurs, portée privacy figée (jeu + hors
    CHAT + lignes nominatives). IP complètes seulement privé+admin ; rate-limit."""
    if ctx is not None and ctx.limiter is not None and not ctx.limiter.allow(ctx.player.lower()):
        return messages.LOKI_RATE_LIMITED
    speaker = ctx.player if ctx is not None else ""
    clean = validate_args(TOOL_SEARCH_LOKI, args, speaker)
    try:
        return await asyncio.to_thread(
            loki.search_loki_text,
            cfg,
            clean["player"],
            clean["minutes"],
            clean["filter"],
            bool(ctx is not None and ctx.allow_full_ips),
        )
    except Exception as exc:  # noqa: BLE001 - Loki injoignable : message jouable, pas de crash
        logging.getLogger("botkopain-rag").warning("search_loki indisponible : %s", exc)
        return messages.LOKI_UNAVAILABLE


async def _exec_leave_message(args: dict, cfg: Config, ctx: ToolContext | None) -> str:
    """leave_message : « dis à X que… » — livré à X en privé quand il se connecte."""
    sender = ctx.player if ctx is not None else "joueur"
    clean = validate_args(TOOL_LEAVE_MESSAGE, args, sender)
    if not clean:
        return "Indique le destinataire du message (un autre joueur) et son contenu."
    if mailbox_store is None:
        return "La boîte à messages est indisponible pour le moment."
    result = mailbox_store.store(clean["player"], sender, clean["message"])
    if result is None:
        return "Message trop court ou destinataire inconnu, rien n'a été enregistré."
    return (
        f"Message enregistré pour {clean['player']} ({len(clean['message'])} caractères) : "
        "il lui sera livré en privé à sa prochaine connexion."
    )
