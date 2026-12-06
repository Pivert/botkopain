"""Sessions de conversation : tours append-only, epochs, persistance SQLite.

Principe (arbitrage cache KV) : la liste de messages envoyée au LLM est un préfixe
strict de la suivante — hors compactage, qui ouvre explicitement une nouvelle
epoch. Les tours sont stockés TELS QUELS (avec leur bloc de sources), jamais
réécrits. Persistance SQLite pour survivre aux redémarrages du service.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("botkopain-rag")

MAX_RAW_TURNS = 10      # avant compactage
COMPACT_BATCH = 5       # les plus anciens → résumé cumulatif
MAX_SUMMARY_CHARS = 2000
MAX_SESSIONS = 200

_GREETINGS = {
    "bonjour", "bonsoir", "salut", "hello", "hey", "hi", "coucou", "bonjour!", "bonsoir!",
    "salut!", "hello!", "hey!", "hi!", "coucou!", "'soir", "bijour", "ola",
}


def _is_greeting(question: str) -> bool:
    return (question or "").strip().lower() in _GREETINGS


@dataclass
class Session:
    session_id: str
    turns: list[list[dict]] = field(default_factory=list)  # tours complets (messages exacts envoyés)
    rolling_summary: str = ""                              # résumé cumulatif (epoch ≥ 1)
    epoch: int = 0
    reset_happened: bool = False                           # mémoire partielle perdue (échec de compactage)
    last_used: float = field(default_factory=time.time)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    # -- Assemblage du prompt : préfixe append-only --
    def assemble(self, persona: str, current_turn_messages: list[dict]) -> list[dict]:
        """[persona] + [résumé] + tours complets immuables + tour courant (suffixe)."""
        messages: list[dict] = [{"role": "system", "content": persona}]
        if self.rolling_summary:
            messages.append(
                {
                    "role": "system",
                    "content": (
                        "[RÉSUMÉ_DE_LA_CONVERSATION_ANTÉRIEURE]\n"
                        + self.rolling_summary
                        + "\n[FIN_DU_RÉSUMÉ]"
                    ),
                }
            )
        for turn in self.turns:
            messages.extend(turn)
        messages.extend(current_turn_messages)
        return messages

    def commit_turn(self, turn_messages: list[dict]) -> None:
        """Grave un tour complet (déjà envoyé tel quel) — append-only."""
        self.turns.append(list(turn_messages))

    def needs_compaction(self) -> bool:
        return len(self.turns) > MAX_RAW_TURNS

    def summary_source(self) -> str:
        return self.rolling_summary


class SessionStore:
    """Registre de sessions : mémoire vive + table SQLite (survie aux redémarrages)."""

    def __init__(self, ttl_minutes: int = 10080, db_path: str | Path | None = None):
        self.ttl_s = ttl_minutes * 60
        self._sessions: dict[str, Session] = {}
        self._db: sqlite3.Connection | None = None
        self.persistence_errors = 0
        if db_path:
            try:
                path = Path(db_path)
                path.parent.mkdir(parents=True, exist_ok=True)
                self._db = sqlite3.connect(str(path), check_same_thread=False)
                self._db.execute("PRAGMA busy_timeout = 3000")
                self._db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS sessions(
                        session_id TEXT PRIMARY KEY,
                        data TEXT NOT NULL,
                        last_used REAL NOT NULL
                    )
                    """
                )
                self._db.commit()
            except sqlite3.Error as exc:
                log.warning("persistance sessions indisponible (%s) : %s", db_path, exc)
                self._db = None
                self.persistence_errors += 1

    # -- Cycle de vie --
    def get(self, session_id: str) -> Session:
        self.sweep()
        session = self._sessions.get(session_id)
        if session is None:
            while len(self._sessions) >= MAX_SESSIONS:
                oldest_id = min(self._sessions, key=lambda k: self._sessions[k].last_used)
                self._persist(self._sessions[oldest_id])
                del self._sessions[oldest_id]
            session = self._load(session_id) or Session(session_id=session_id)
            self._sessions[session_id] = session
        session.last_used = time.time()
        return session

    def commit(self, session: Session) -> None:
        self._persist(session)

    def reset(self, session_id: str) -> bool:
        existed = self._sessions.pop(session_id, None) is not None
        if self._db is not None:
            try:
                self._db.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
                self._db.commit()
            except sqlite3.Error:
                self.persistence_errors += 1
        return existed

    def sweep(self) -> None:
        now = time.time()
        expired = [k for k, s in self._sessions.items() if now - s.last_used > self.ttl_s]
        for key in expired:
            del self._sessions[key]
        if self._db is not None and expired:
            try:
                self._db.executemany("DELETE FROM sessions WHERE session_id = ?", [(k,) for k in expired])
                self._db.commit()
            except sqlite3.Error:
                self.persistence_errors += 1

    def stats(self) -> dict:
        return {
            "active": len(self._sessions),
            "ttl_minutes": self.ttl_s // 60,
            "max_sessions": MAX_SESSIONS,
            "persistent": self._db is not None,
            "persistence_errors": self.persistence_errors,
        }

    # -- Persistance (contenus canoniques envoyés au LLM) --
    def _persist(self, session: Session) -> None:
        if self._db is None:
            return
        payload = json.dumps(
            {
                "turns": session.turns,
                "rolling_summary": session.rolling_summary,
                "epoch": session.epoch,
            },
            ensure_ascii=False,
        )
        try:
            self._db.execute(
                "INSERT OR REPLACE INTO sessions(session_id, data, last_used) VALUES (?, ?, ?)",
                (session.session_id, payload, session.last_used),
            )
            self._db.commit()
        except sqlite3.Error as exc:
            self.persistence_errors += 1
            log.warning("échec de sauvegarde de session : %s", exc)

    def _load(self, session_id: str) -> Session | None:
        if self._db is None:
            return None
        try:
            row = self._db.execute(
                "SELECT data, last_used FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        except sqlite3.Error:
            self.persistence_errors += 1
            return None
        if row is None or time.time() - row[1] > self.ttl_s:
            return None
        try:
            data = json.loads(row[0])
        except ValueError:
            return None
        session = Session(
            session_id=session_id,
            turns=[[{"role": m.get("role", "user"), "content": m.get("content", "")} for m in turn]
                   for turn in data.get("turns", [])],
            rolling_summary=data.get("rolling_summary", ""),
            epoch=int(data.get("epoch", 0)),
            last_used=row[1],
        )
        return session


def sanitize_player_name(name: str) -> str:
    """Nom de joueur Luanti propre ; défaut 'joueur' si invalide."""
    name = (name or "").strip()
    if re.fullmatch(r"[\w\-]{1,32}", name, re.UNICODE) and name.lower() not in ("botkopain", "kopain", "bk"):
        return name
    return "joueur"


def is_greeting(question: str) -> bool:
    """Expose le filtre de salutations (utilisé avant d'engranger un tour)."""
    return _is_greeting(question)
