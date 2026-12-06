"""Évolution du bot : trous de connaissances détectés + connaissances ajoutées au vol.

Deux sources de signalement :
- le bot lui-même (aucun extrait, « je ne sais pas ») ;
- le joueur au tour suivant (« faux », « tu te trompes »… → la question précédente
  est enregistrée comme non satisfaite ; « merci, parfait » → la clôt).

Les connaissances ajoutées (`/bkremember`, texte ou URL compilée) sont indexées
FTS5 et remontées en tête des sources de jeu lors des recherches suivantes.
"""

from __future__ import annotations

import html
import logging
import re
import sqlite3
import time
import urllib.request
from dataclasses import dataclass

log = logging.getLogger("botkopain-rag")

MAX_MISSING = 500
MAX_KNOWLEDGE_CHARS = 50000
MAX_FETCH_BYTES = 200_000
MAX_FETCH_TIMEOUT = 10

# Signalement par le joueur (au tour suivant) — déterministe et testable
_NEGATIVE_RE = re.compile(
    r"\b(faux|fausse|incorrect|incorrecte|n.importe quoi|pas du tout|tu te trompes|"
    r"c.est pas (ça|ca)|ça (ne )?marche pas|ca (ne )?marche pas|ne marche pas|"
    r"c.est raté|totalement faux|hors[- ]sujet|c.est n.imp)\b",
    re.IGNORECASE,
)
_POSITIVE_RE = re.compile(
    r"\b(merci|parfait|parfaite|exact|exacte|c.est (bon|juste)|ça marche|ca marche|"
    r"impeccable|nickel|juste ça|c.good)\b",
    re.IGNORECASE,
)

# « Je ne sais pas » du bot = trou de connaissance auto-détecté
_UNSATISFACTORY_RE = re.compile(
    r"(pas cette information|je ne sais pas|je l'ignore|ne peux pas t'aider|pas dans la documentation|"
    r"je ne (le )?trouve pas|je ne connais pas|aucune idée|je ne vois pas de|"
    r"n.existe pas|aucune trace|pas moyen|impossible (de|à) (trouver|dire))",
    re.IGNORECASE,
)


@dataclass
class MissingItem:
    id: int
    question: str
    reason: str
    count: int
    first_seen: float
    last_seen: float


def normalize_question(question: str) -> str:
    return " ".join((question or "").lower().split())[:300]


def strip_html(raw: str) -> tuple[str, str]:
    """(titre, texte) d'une page HTML — balises retirées, scripts/styles ignorés."""
    title = ""
    match = re.search(r"<title[^>]*>(.*?)</title>", raw, re.IGNORECASE | re.DOTALL)
    if match:
        title = " ".join(html.unescape(match.group(1)).split())
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    return title, " ".join(html.unescape(text).split())


def classify_feedback(message: str) -> str | None:
    """'negative' | 'positive' | None selon la réaction du joueur."""
    if _NEGATIVE_RE.search(message or ""):
        return "negative"
    if _POSITIVE_RE.search(message or ""):
        return "positive"
    return None


def is_unsatisfactory(reply: str) -> bool:
    """Vrai si la réponse du bot avoue un trou de connaissance (« je ne sais pas »)."""
    return bool(_UNSATISFACTORY_RE.search(reply or ""))


class KnowledgeStore:
    """SQLite : missing_knowledge (trous) + knowledge (ajouts au vol, FTS5)."""

    def __init__(self, db_path):
        self.persistence_errors = 0
        self._db = sqlite3.connect(str(db_path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA busy_timeout = 3000")
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS missing_knowledge(
                id INTEGER PRIMARY KEY,
                question TEXT NOT NULL,
                question_norm TEXT NOT NULL UNIQUE,
                reason TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 1,
                first_seen REAL NOT NULL,
                last_seen REAL NOT NULL,
                resolved INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS knowledge(
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                source TEXT NOT NULL,
                author TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
                content, title, source,
                tokenize="unicode61 remove_diacritics 2"
            );
            """
        )
        self._db.commit()

    # -- Trous de connaissances --
    def register_missing(self, question: str, reason: str) -> None:
        norm = normalize_question(question)
        if not norm:
            return
        now = time.time()
        try:
            self._db.execute(
                """
                INSERT INTO missing_knowledge(question, question_norm, reason, count, first_seen, last_seen)
                VALUES (?, ?, ?, 1, ?, ?)
                ON CONFLICT(question_norm) DO UPDATE SET
                    count = count + 1, last_seen = ?, resolved = 0
                """,
                (question[:500], norm, reason, now, now, now),
            )
            self._db.commit()
        except sqlite3.Error as exc:
            self.persistence_errors += 1
            log.warning("échec d'enregistrement missing_knowledge : %s", exc)

    def list_missing(self, limit: int = 50, include_resolved: bool = False) -> list[MissingItem]:
        sql = "SELECT * FROM missing_knowledge"
        if not include_resolved:
            sql += " WHERE resolved = 0"
        sql += " ORDER BY last_seen DESC LIMIT ?"
        rows = self._db.execute(sql, (limit,)).fetchall()
        return [
            MissingItem(
                id=r["id"], question=r["question"], reason=r["reason"],
                count=r["count"], first_seen=r["first_seen"], last_seen=r["last_seen"],
            )
            for r in rows
        ]

    def note_feedback(self, previous_question: str, user_message: str) -> str | None:
        """Réaction du joueur sur la réponse précédente → signalement/clôture."""
        verdict = classify_feedback(user_message)
        if verdict == "negative" and previous_question:
            self.register_missing(previous_question, "signalée insatisfaisante par le joueur")
            return "negative"
        return verdict

    # -- Connaissances ajoutées au vol --
    def add_text(self, text: str, author: str, title: str = "", source: str = "saisie directe") -> int | None:
        text = (text or "").strip()[:MAX_KNOWLEDGE_CHARS]
        if not text:
            return None
        title = (title or text[:60]).strip()
        try:
            cursor = self._db.execute(
                "INSERT INTO knowledge(title, source, author, content, created_at) VALUES (?, ?, ?, ?, ?)",
                (title, source, author, text, time.time()),
            )
            self._db.execute(
                "INSERT INTO knowledge_fts(rowid, content, title, source) VALUES (?, ?, ?, ?)",
                (cursor.lastrowid, text, title, source),
            )
            self._db.commit()
            return cursor.lastrowid
        except sqlite3.Error as exc:
            self.persistence_errors += 1
            log.warning("échec d'ajout de connaissance : %s", exc)
            return None

    def add_url(self, url: str, author: str) -> dict | None:
        """Compile une page externe en connaissance (titre + texte dépouillé)."""
        if not re.match(r"^https?://[^\s]+$", url or ""):
            return None
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "botkopain-rag/1.0"})
            with urllib.request.urlopen(request, timeout=MAX_FETCH_TIMEOUT) as response:  # noqa: S310
                raw = response.read(MAX_FETCH_BYTES).decode("utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001 - URL invalide/injoignable
            log.warning("compilation d'URL impossible (%s) : %s", url, exc)
            return None
        title, text = strip_html(raw)
        if not text:
            return None
        item_id = self.add_text(text, author, title=title or url, source=url)
        return {"id": item_id, "title": title or url, "source": url, "chars": len(text)}

    def search(self, query: str, k: int = 2) -> list[dict]:
        """Extraits de connaissances ajoutées au vol (rejoignent les sources de jeu)."""
        from .rag import base_query_tokens, build_match_expression

        tokens = base_query_tokens(query)
        if not tokens:
            return []
        try:
            rows = self._db.execute(
                """
                SELECT k.id AS id, k.title AS title, k.source AS source, k.author AS author,
                       k.content AS content, bm25(knowledge_fts, 1.0, 3.0, 1.5) AS score
                FROM knowledge_fts JOIN knowledge k ON k.id = knowledge_fts.rowid
                WHERE knowledge_fts MATCH ?
                ORDER BY score LIMIT ?
                """,
                (build_match_expression(tokens), k),
            ).fetchall()
        except sqlite3.Error:
            return []
        return [
            {
                "id": r["id"],
                "title": r["title"],
                "source": r["source"],
                "author": r["author"],
                "text": r["content"][:2000],
            }
            for r in rows
        ]

    def stats(self) -> dict:
        missing = self._db.execute(
            "SELECT COUNT(*) AS n FROM missing_knowledge WHERE resolved = 0"
        ).fetchone()["n"]
        knowledge = self._db.execute("SELECT COUNT(*) AS n FROM knowledge").fetchone()["n"]
        return {"missing_open": missing, "knowledge_items": knowledge, "persistence_errors": self.persistence_errors}
