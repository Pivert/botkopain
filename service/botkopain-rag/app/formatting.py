"""Mise en forme des réponses pour le chat Luanti : une seule ligne, sans marqueur d'outil."""

from __future__ import annotations

import re

from . import messages

# Marqueur interne d'appel d'outil (jamais visible dans le chat).
# Tolérant aux coquilles du modèle (TOOLCALL, TOOOL_CALL, tool call...).
TOOL_MARKER_RE = re.compile(r"T?O{1,3}L[_\s]?CALL\s*:\s*[A-Za-z_][A-Za-z0-9_]*\s*\([^)]*\)", re.IGNORECASE)

# Le modèle s'identifie parfois dans sa réponse ; le chat affiche déjà <BotKopain>.
_BOT_PREFIX_RE = re.compile(r"^\s*(?:BotKopain|Kopain|BK)\s*[:>]\s*", re.IGNORECASE)

# Garde anti-promesse : sur un tour d'action de zone, la réponse ne doit JAMAIS
# annoncer un succès ni une exécution (« le résultat sera annoncé par le jeu »).
_ACTION_SUCCESS_RE = re.compile(
    r"\b("
    r"c'est (fait|bon|prêt|pret|ok)|voil[àa]|"
    r"j'ai (bien )?(créé|cree|supprimé|supprime|retiré|retire|enlevé|enleve|fait)|"
    r"(création|creation|suppression) (est |a été |a ete )?(faite|effectuée|effectuee|terminée|terminee|réussie|reussie)|"
    r"(zone|aire|area) (créée|creee|supprimée|supprimee|retirée|retiree)|"
    r"(zone|aire|area) (a été|a ete|est) (créée|creee|supprimée|supprimee|retirée|retiree)|"
    r"(opération|operation) (est |a été |a ete )?(réussie|reussie|effectuée|effectuee)|"
    r"action (est |a été |a ete )?(réussie|reussie|effectuée|effectuee|exécutée|executee|terminée|terminee)"
    r")\b",
    re.IGNORECASE,
)


def strip_tool_markers(text: str) -> str:
    """Retire tout marqueur TOOL_CALL résiduel et le préfixe de nom du bot."""
    text = TOOL_MARKER_RE.sub("", text or "")
    text = _BOT_PREFIX_RE.sub("", text)
    return text.strip()


def promises_action_success(text: str) -> bool:
    """Vrai si la réponse annonce une réussite/exécution d'action de zone (interdit)."""
    return bool(_ACTION_SUCCESS_RE.search(text or ""))


def to_single_line(text: str, max_len: int = 1000) -> str:
    """Colle tout sur une seule ligne, normalise les espaces, tronque proprement."""
    text = (text or "").replace("\r", " ").replace("\n", " ")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= max_len:
        return text
    truncated = text[:max_len]
    cut = max(truncated.rfind(". "), truncated.rfind("! "), truncated.rfind("? "))
    if cut >= int(max_len * 0.6):
        return truncated[: cut + 1].strip()
    cut = truncated.rfind(" ")
    if cut >= int(max_len * 0.6):
        return truncated[:cut].strip() + "..."
    return truncated.strip() + "..."


def clean_reply(text: str, max_len: int = 1000) -> str:
    """Format final d'une réponse : une ligne, sans marqueur, repli si vide."""
    reply = to_single_line(strip_tool_markers(text), max_len=max_len)
    return reply if reply else messages.FALLBACK_EMPTY
