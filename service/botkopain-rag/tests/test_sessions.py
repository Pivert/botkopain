"""Tests des sessions : invariant append-only, epochs, persistance, TTL."""

import tempfile
import unittest
from pathlib import Path

from app import prompting
from app.sessions import (
    COMPACT_BATCH,
    MAX_RAW_TURNS,
    Session,
    SessionStore,
    is_greeting,
    sanitize_player_name,
)


def _turn(i: int) -> list[dict]:
    return [
        {"role": "user", "content": f"[TOUR_DE_CONVERSATION]q{i}[/TOUR_DE_CONVERSATION]"},
        {"role": "assistant", "content": f"r{i}"},
    ]


class AppendOnlyTests(unittest.TestCase):
    def test_prompt_is_exact_prefix_of_next(self):
        """INVARIANT de cache : M(n) est un préfixe exact (octet à octet) de M(n+1)."""
        session = Session(session_id="s")
        session.commit_turn(_turn(1))
        m1 = session.assemble("PERSONA", _turn(2))
        session.commit_turn(_turn(2))
        m2 = session.assemble("PERSONA", _turn(3))
        self.assertEqual(m1, m2[: len(m1)])

    def test_summary_sits_after_persona_and_stays_put(self):
        session = Session(session_id="s", rolling_summary="résumé X")
        session.commit_turn(_turn(1))
        m1 = session.assemble("PERSONA", _turn(2))
        self.assertEqual(m1[0], {"role": "system", "content": "PERSONA"})
        self.assertIn("RÉSUMÉ_DE_LA_CONVERSATION_ANTÉRIEURE", m1[1]["content"])
        session.commit_turn(_turn(2))
        m2 = session.assemble("PERSONA", _turn(3))
        self.assertEqual(m1, m2[: len(m1)])

    def test_turns_are_never_rewritten(self):
        session = Session(session_id="s")
        session.commit_turn(_turn(1))
        snapshot = [list(t) for t in session.turns]
        session.assemble("P", _turn(9))
        self.assertEqual(session.turns, snapshot)

    def test_needs_compaction_threshold(self):
        session = Session(session_id="s")
        for i in range(MAX_RAW_TURNS):
            session.commit_turn(_turn(i))
            self.assertFalse(session.needs_compaction())
        session.commit_turn(_turn(99))
        self.assertTrue(session.needs_compaction())


class PersistenceTests(unittest.TestCase):
    def test_roundtrip_survives_new_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "sessions.sqlite"
            store = SessionStore(ttl_minutes=60, db_path=db)
            session = store.get("monde:Pivert")
            session.commit_turn(_turn(1))
            store.commit(session)

            reopened = SessionStore(ttl_minutes=60, db_path=db)
            loaded = reopened.get("monde:Pivert")
            self.assertEqual(len(loaded.turns), 1)
            self.assertEqual(loaded.turns[0][0]["content"], _turn(1)[0]["content"])
            self.assertEqual(reopened.stats()["persistent"], True)
            self.assertEqual(reopened.stats()["persistence_errors"], 0)

    def test_summary_and_epoch_persist(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "sessions.sqlite"
            store = SessionStore(ttl_minutes=60, db_path=db)
            session = store.get("s")
            session.rolling_summary = "Pivert préfère les réponses courtes"
            session.epoch = 2
            session.commit_turn(_turn(1))
            store.commit(session)
            loaded = SessionStore(ttl_minutes=60, db_path=db).get("s")
            self.assertEqual(loaded.rolling_summary, "Pivert préfère les réponses courtes")
            self.assertEqual(loaded.epoch, 2)

    def test_reset_and_ttl(self):
        store = SessionStore(ttl_minutes=1)
        session = store.get("s1")
        session.commit_turn(_turn(1))
        self.assertTrue(store.reset("s1"))
        self.assertFalse(store.reset("s1"))
        store.get("s2")
        store._sessions["s2"].last_used = 0
        store.sweep()
        self.assertEqual(store.stats()["active"], 0)


class HelpersTests(unittest.TestCase):
    def test_greeting_filter(self):
        self.assertTrue(is_greeting("Bonjour"))
        self.assertFalse(is_greeting("retiens ce mot secret : GRENADINE"))

    def test_sanitize_player_name(self):
        self.assertEqual(sanitize_player_name("Thomazo"), "Thomazo")
        self.assertEqual(sanitize_player_name("BotKopain"), "joueur")
        self.assertEqual(sanitize_player_name("a b<script>"), "joueur")

    def test_compaction_batch_constants(self):
        self.assertGreaterEqual(COMPACT_BATCH, 2)
        self.assertGreater(MAX_RAW_TURNS, COMPACT_BATCH)


if __name__ == "__main__":
    unittest.main()
