"""Embeddings sémantiques (FastEmbed/ONNX dans le conteneur) — recherche hybride.

Facultatif : si FastEmbed ou le modèle est absent, le service reste en BM25 pur.
Aucune dépendance réseau en production (le modèle est téléchargé au build).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

log = logging.getLogger("botkopain-rag")

DEFAULT_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DEFAULT_CACHE = Path(os.environ.get("EMBED_CACHE", "/app/embed-cache"))


class Embedder:
    """Paire requête/document autour d'un modèle FastEmbed."""

    def __init__(self, model_name: str = DEFAULT_MODEL, cache_dir: Path | str = DEFAULT_CACHE):
        from fastembed import TextEmbedding  # import tardif : reste optionnel

        self.model_name = model_name
        self._model = TextEmbedding(model_name=model_name, cache_dir=str(cache_dir))
        probe = list(self._model.embed(["dimension"]))
        self.dim = len(probe[0]) if probe else 0

    def embed_documents(self, texts: list[str], batch_size: int = 32) -> list[list[float]]:
        return [list(v) for v in self._model.embed(texts, batch_size=batch_size)]

    def embed_query(self, text: str) -> list[float]:
        vectors = list(self._model.embed([text]))
        return list(vectors[0]) if vectors else []


def try_create(model_name: str | None = None) -> Embedder | None:
    """Crée l'embedder si possible ; None sinon (mode lexical seul, sans erreur)."""
    if os.environ.get("EMBEDDINGS", "auto").strip().lower() in ("off", "false", "0"):
        return None
    name = model_name or os.environ.get("EMBED_MODEL", DEFAULT_MODEL)
    try:
        embedder = Embedder(name)
        log.info("embeddings actifs : %s (%s dimensions)", name, embedder.dim)
        return embedder
    except Exception as exc:  # noqa: BLE001 - mode dégradé assumé
        log.warning("embeddings indisponibles, RAG lexical seul : %s", exc)
        return None
