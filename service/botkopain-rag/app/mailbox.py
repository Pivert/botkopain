"""Boîte à messages : « dis à X que… » → livrés à X quand il se connecte.

Privacy : l'expéditeur est TOUJOURS le speaker authentifié (jamais le texte), la
livraison est PRIVÉE (au destinataire seul), les messages sont bornés et la
consommation est destructive (un message n'est livré qu'une fois).
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time

log = logging.getLogger("botkopain-rag")

MAX_TEXT = 300
MAX_PENDING_PER_RECIPIENT = 20
MAX_MESSAGE_LOGS = 200

_PLAYER_NAME_RE = re.compile(r"^[\w\-]{1,32}$", re.UNICODE)


def sanitize_text(text) -> str:
    text = re.sub(r"[\x00-\x1f]", " ", str(text or ""))
    return " ".join(text.split())[:MAX_TEXT]


def sanitize_name(name) -> str:
    value = str(name or "").strip()
    return value if _PLAYER_NAME_RE.match(value) else ""


class MailboxStore:
    """SQLite : messages en attente par destinataire (persistance, livraison unique)."""

    def __init__(self, db_path):
        self.persistence_errors = 0
        self._db = sqlite3.connect(str(db_path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA busy_timeout = 3000")
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS mailbox(
                id INTEGER PRIMARY KEY,
                recipient TEXT NOT NULL,
                sender TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            """
        )
        self._db.commit()

    def store(self, recipient: str, sender: str, text: str) -> dict | None:
        """Dépose un message pour `recipient` (bornes : 300 car, 20 en attente)."""
        recipient = sanitize_name(recipient)
        sender = sanitize_name(sender) or "joueur"
        text = sanitize_text(text)
        if not recipient or not text:
            return None
        try:
            pending = self._db.execute(
                "SELECT COUNT(*) AS n FROM mailbox WHERE recipient = ?", (recipient,)
            ).fetchone()["n"]
            while pending >= MAX_PENDING_PER_RECIPIENT:
                oldest = self._db.execute(
                    "SELECT id FROM mailbox WHERE recipient = ? ORDER BY id LIMIT 1", (recipient,)
                ).fetchone()
                if oldest is None:
                    break
                self._db.execute("DELETE FROM mailbox WHERE id = ?", (oldest["id"],))
                pending -= 1
            cursor = self._db.execute(
                "INSERT INTO mailbox(recipient, sender, text, created_at) VALUES (?, ?, ?, ?)",
                (recipient, sender, text, time.time()),
            )
            self._db.commit()
            return {"id": cursor.lastrowid, "recipient": recipient, "sender": sender, "text": text}
        except sqlite3.Error as exc:
            self.persistence_errors += 1
            log.warning("échec de dépôt de message : %s", exc)
            return None

    def claim(self, recipient: str) -> list[dict]:
        """Récupère ET supprime les messages en attente (livraison unique)."""
        recipient = sanitize_name(recipient)
        if not recipient:
            return []
        try:
            rows = self._db.execute(
                "SELECT id, sender, text, created_at FROM mailbox WHERE recipient = ? ORDER BY id",
                (recipient,),
            ).fetchall()
            if rows:
                self._db.executemany("DELETE FROM mailbox WHERE id = ?", [(r["id"],) for r in rows])
                self._db.commit()
            return [
                {"sender": r["sender"], "text": r["text"], "ts": r["created_at"]}
                for r in rows[:MAX_MESSAGE_LOGS]
            ]
        except sqlite3.Error as exc:
            self.persistence_errors += 1
            log.warning("échec de livraison de messages : %s", exc)
            return []

    def pending_count(self, recipient: str) -> int:
        recipient = sanitize_name(recipient)
        if not recipient:
            return 0
        try:
            return self._db.execute(
                "SELECT COUNT(*) AS n FROM mailbox WHERE recipient = ?", (recipient,)
            ).fetchone()["n"]
        except sqlite3.Error:
            return 0

    def stats(self) -> dict:
        try:
            total = self._db.execute("SELECT COUNT(*) AS n FROM mailbox").fetchone()["n"]
        except sqlite3.Error:
            total = -1
        return {"pending": total, "persistence_errors": self.persistence_errors}
