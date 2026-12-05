"""Sessions de conversation en mémoire : historique court, résumés, TTL."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field

MAX_EXCHANGES = 10
MAX_COMPACTED = 5
COMPACT_BATCH = 5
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
    exchanges: list[dict] = field(default_factory=list)   # {question, answer, ts}
    compacted: list[dict] = field(default_factory=list)   # {summary, start_ts, end_ts}
    last_used: float = field(default_factory=time.time)
    reset_happened: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def prompt_history(self) -> list[dict]:
        """Historique réinjectable : résumés d'abord (system), puis paires user/assistant."""
        history: list[dict] = []
        for entry in self.compacted:
            history.append({"role": "system", "content": entry["summary"]})
        for entry in self.exchanges:
            history.append({"role": "user", "content": entry["question"]})
            history.append({"role": "assistant", "content": entry["answer"]})
        return history

    def summary_texts(self) -> list[str]:
        return [entry["summary"] for entry in self.compacted]


class SessionStore:
    """Registre de sessions à mémoire vive : la perte au redémarrage est assumée."""

    def __init__(self, ttl_minutes: int = 45):
        self.ttl_s = ttl_minutes * 60
        self._sessions: dict[str, Session] = {}

    def get(self, session_id: str) -> Session:
        self.sweep()
        session = self._sessions.get(session_id)
        if session is None:
            while len(self._sessions) >= MAX_SESSIONS:
                oldest_id = min(self._sessions, key=lambda k: self._sessions[k].last_used)
                del self._sessions[oldest_id]
            session = Session(session_id=session_id)
            self._sessions[session_id] = session
        session.last_used = time.time()
        return session

    def add_exchange(self, session: Session, question: str, answer: str) -> None:
        if _is_greeting(question):
            return
        session.exchanges.append({"question": question, "answer": answer, "ts": time.time()})

    def needs_compaction(self, session: Session) -> bool:
        return len(session.exchanges) > MAX_EXCHANGES

    async def compact(self, session: Session, summarizer, on_failure: str = "truncate") -> bool:
        """Compacte les plus vieilles paires en un résumé ; sinon tronque (jamais de blocage)."""
        if len(session.exchanges) < COMPACT_BATCH:
            return False
        batch = session.exchanges[:COMPACT_BATCH]
        conversation_text = "\n".join(
            f"{entry['question']}\n{entry['answer']}" for entry in batch
        )
        summary = None
        try:
            summary = await summarizer(conversation_text)
        except Exception:  # noqa: BLE001 - la compaction ne doit jamais casser une réponse
            summary = None
        if summary:
            if len(self._sessions.get(session.session_id, session).compacted) >= MAX_COMPACTED:
                session.compacted.pop(0)
            session.compacted.append(
                {
                    "summary": f"[Conversations précédentes: {summary}]",
                    "start_ts": batch[0]["ts"],
                    "end_ts": batch[-1]["ts"],
                }
            )
            session.exchanges = session.exchanges[len(batch):]
            return True
        if on_failure == "truncate":
            session.exchanges = session.exchanges[len(batch):]
            session.reset_happened = True
        return False

    def reset(self, session_id: str) -> bool:
        return self._sessions.pop(session_id, None) is not None

    def sweep(self) -> None:
        now = time.time()
        expired = [k for k, s in self._sessions.items() if now - s.last_used > self.ttl_s]
        for key in expired:
            del self._sessions[key]

    def stats(self) -> dict:
        return {
            "active": len(self._sessions),
            "ttl_minutes": self.ttl_s // 60,
            "max_sessions": MAX_SESSIONS,
        }


def sanitize_player_name(name: str) -> str:
    """Nom de joueur Luanti propre ; défaut 'joueur' si invalide."""
    name = (name or "").strip()
    if re.fullmatch(r"[\w\-]{1,32}", name, re.UNICODE) and name.lower() not in ("botkopain", "kopain", "bk"):
        return name
    return "joueur"
