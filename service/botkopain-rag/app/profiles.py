"""Profils positifs des joueurs : extraction en tâche de fond, bornée, révocable.

- stockage : table `player_profiles` de la base connaissances (app/knowledge.py) ;
  cycle de vie DISTINCT des sessions (rétention 180 jours glissants, purge explicite) ;
- extraction APRÈS la réponse, en tâche de fond asyncio (zéro latence de chat),
  UN SEUL job en attente par joueur ;
- source d'extraction : UNIQUEMENT le message du speaker authentifié — jamais les
  autres joueurs, jamais les journaux ;
- sortie structurée JSON {texte, preuve_turn_id, date} (preuve_turn_id et date sont
  ré-attribués côté service : le modèle ne peut pas les forger) ;
- ne garde que le positif étayé : aides, réussites, préférences de jeu, traits
  positifs. Aucun trait sensible/diagnostic/secret/négatif/spéculatif (filtre
  déterministe dans app/knowledge.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re

from .knowledge import (
    PROFILE_MAX_PER_EXTRACTION,
    is_acceptable_profile_item,
    normalize_profile_text,
)

log = logging.getLogger("botkopain-rag")

PROFILE_INJECT_MAX = 5
ITEM_MAX_CHARS = 200

_EXTRACTION_SYSTEM = (
    "Tu extrais un profil de joueur de Luanti à partir de SON SEUL message, en français. "
    "Ne garde que des éléments POSITIFS et étayés par ce message : aides apportées à "
    "d'autres joueurs, réussites de jeu, préférences de jeu, traits positifs de jeu. "
    "EXCLUS absolument : toute donnée sensible ou diagnostic (santé, âge, origine, "
    "opinions), tout secret (mots de passe, codes, clés), tout élément négatif, et "
    "toute spéculation (« peut-être », « il semble »). "
    "Réponds UNIQUEMENT par un tableau JSON de 0 à 3 objets exactement de la forme "
    '[{"texte": "phrase courte de 15 mots maximum", "preuve_turn_id": "…", "date": "AAAA-MM-JJ"}]. '
    "Si rien de pertinent : []"
)


def build_extraction_messages(player: str, message: str, turn_id: str, item_date: str) -> list[dict]:
    """Prompt d'extraction : le SEUL contenu analysable est le message du speaker."""
    user = (
        f"Message du joueur {player} :\n"
        f"{message[:1000]}\n\n"
        f"(métadonnées fournies par le service — preuve_turn_id: {turn_id}, date: {item_date})"
    )
    return [
        {"role": "system", "content": _EXTRACTION_SYSTEM},
        {"role": "user", "content": user},
    ]


def parse_extraction(text: str, turn_id: str, item_date: str) -> list[dict]:
    """Tableau JSON {texte, preuve_turn_id, date} validé ; [] si illisible.

    Les champs `preuve_turn_id` et `date` sont TOUJOURS ré-attribués côté service
    (preuve = le tour réellement joué), et le filtre positif s'applique au stockage.
    """
    raw = (text or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        match = re.search(r"\[.*\]", raw, re.DOTALL)
        if not match:
            return []
        try:
            data = json.loads(match.group(0))
        except ValueError:
            return []
    if not isinstance(data, list):
        return []
    items: list[dict] = []
    seen: set[str] = set()
    for entry in data[: PROFILE_MAX_PER_EXTRACTION * 2]:
        if not isinstance(entry, dict):
            continue
        texte = " ".join(str(entry.get("texte", "")).split())[:ITEM_MAX_CHARS]
        if len(texte) < 8:
            continue
        norm = normalize_profile_text(texte)
        if not norm or norm in seen:
            continue
        if not is_acceptable_profile_item(texte):
            continue
        seen.add(norm)
        items.append({"texte": texte, "preuve_turn_id": turn_id, "date": item_date})
        if len(items) >= PROFILE_MAX_PER_EXTRACTION:
            break
    return items


def select_relevant_items(items: list[dict], query: str, limit: int = PROFILE_INJECT_MAX) -> list[dict]:
    """Les éléments les plus pertinents pour la question, puis les plus récents."""
    from .rag import base_query_tokens

    tokens = [t for t in base_query_tokens(query or "") if len(t) >= 3]
    normalized_query = " ".join(tokens)

    def score(item: dict) -> tuple[int, float]:
        text = normalize_profile_text(item.get("texte", ""))
        overlap = sum(1 for t in tokens if t in text) if normalized_query else 0
        return overlap, float(item.get("created_at") or 0.0)

    ranked = sorted(items, key=score, reverse=True)
    return ranked[: max(1, limit)]


class ProfileExtractor:
    """Tâches de fond d'extraction : au plus UN job en attente par joueur."""

    def __init__(self, store, llm, aux_slot: int | None = None):
        self._store = store
        self._llm = llm
        self._aux_slot = aux_slot
        self._pending: dict[str, asyncio.Task] = {}
        self.stats = {"scheduled": 0, "skipped": 0, "items_added": 0, "failures": 0}

    def is_pending(self, player: str) -> bool:
        task = self._pending.get(player)
        return task is not None and not task.done()

    def schedule(self, player: str, message: str, turn_id: str, item_date: str) -> bool:
        """Lance l'extraction en tâche de fond ; False si un job est déjà en attente."""
        if self.is_pending(player):
            self.stats["skipped"] += 1
            return False
        self.stats["scheduled"] += 1
        self._pending[player] = asyncio.create_task(
            self._run(player, message, turn_id, item_date)
        )
        return True

    def cancel(self, player: str) -> bool:
        """Annule le job en attente (commande d'oubli) pour ne pas revivifier le profil."""
        task = self._pending.pop(player, None)
        if task is None or task.done():
            return False
        task.cancel()
        return True

    async def extract(self, player: str, message: str, turn_id: str, item_date: str) -> list[dict]:
        content, _ = await self._llm.chat(
            build_extraction_messages(player, message, turn_id, item_date),
            max_tokens=200,
            slot=self._aux_slot,
        )
        return parse_extraction(content, turn_id, item_date)

    async def _run(self, player: str, message: str, turn_id: str, item_date: str) -> None:
        try:
            items = await self.extract(player, message, turn_id, item_date)
            if items:
                added = self._store.add_profile_items(player, items, turn_id, item_date)
                self.stats["items_added"] += added
            self._store.sweep_profiles()  # rétention 180 jours glissants
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - l'extraction ne casse jamais le chat
            self.stats["failures"] += 1
            log.exception("extraction de profil échouée pour %s", player)
        finally:
            task = self._pending.get(player)
            if task is asyncio.current_task():
                del self._pending[player]
