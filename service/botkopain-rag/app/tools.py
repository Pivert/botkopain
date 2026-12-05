"""Outils du bot : parsing strict des marqueurs, validation d'arguments, exécution Bones."""

from __future__ import annotations

import asyncio
import json
import re
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

from .config import Config

TOOL_NAME = "search_death_coordinates"
ALLOWED_TOOLS = {TOOL_NAME}

# Tolérant aux coquilles du modèle observées en réel : TOOOL_CALL, TOOLCALL, tool call...
_TOOL_CALL_RE = re.compile(r"T?O{1,3}L[_\s]?CALL\s*:\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*)\)", re.IGNORECASE)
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


def parse_tool_call(text: str) -> dict | None:
    """Extrait un TOOL_CALL strict ; None si absent, inconnu ou invalide."""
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
    if name != TOOL_NAME:
        return {}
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


def _post_json(url: str, payload: dict, timeout: float) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - URL interne configurable
        return json.loads(response.read().decode("utf-8"))


async def exec_tool(name: str, args: dict, cfg: Config, default_username: str) -> str:
    """Exécute un outil approuvé ; renvoie un texte injectable dans le prompt."""
    if name != TOOL_NAME:
        return "Outil inconnu."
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
