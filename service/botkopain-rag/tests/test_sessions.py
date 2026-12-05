"""Tests des sessions en mémoire : historique, compactage, TTL, reset."""

import asyncio
import unittest

from app.sessions import SessionStore, sanitize_player_name


class SessionTests(unittest.TestCase):
    def test_greetings_not_stored(self):
        store = SessionStore()
        session = store.get("s1")
        store.add_exchange(session, "Bonjour", "Salut !")
        self.assertEqual(session.exchanges, [])
        store.add_exchange(session, "comment on mine ?", "Avec une pioche.")
        self.assertEqual(len(session.exchanges), 1)

    def test_prompt_history_order(self):
        store = SessionStore()
        session = store.get("s1")
        session.compacted.append({"summary": "[Conversations précédentes: z]", "start_ts": 0, "end_ts": 1})
        store.add_exchange(session, "q1", "r1")
        history = session.prompt_history()
        self.assertEqual(history[0]["role"], "system")
        self.assertEqual(history[1], {"role": "user", "content": "q1"})

    def test_compaction_success(self):
        store = SessionStore()
        session = store.get("s1")
        for i in range(6):
            store.add_exchange(session, f"q{i}", f"r{i}")

        async def summarizer(_text):
            return "résumé utile"

        done = asyncio.run(store.compact(session, summarizer))
        self.assertTrue(done)
        self.assertEqual(len(session.exchanges), 1)
        self.assertEqual(len(session.compacted), 1)
        self.assertIn("résumé utile", session.compacted[0]["summary"])

    def test_compaction_failure_truncates(self):
        store = SessionStore()
        session = store.get("s1")
        for i in range(6):
            store.add_exchange(session, f"q{i}", f"r{i}")

        async def summarizer(_text):
            raise RuntimeError("LLM mort")

        done = asyncio.run(store.compact(session, summarizer, on_failure="truncate"))
        self.assertFalse(done)
        self.assertEqual(len(session.exchanges), 1)
        self.assertTrue(session.reset_happened)

    def test_reset_and_sweep(self):
        store = SessionStore(ttl_minutes=1)
        session = store.get("s1")
        store.add_exchange(session, "q", "r")
        self.assertTrue(store.reset("s1"))
        self.assertFalse(store.reset("s1"))
        store.get("s2")
        store._sessions["s2"].last_used = 0
        store.sweep()
        self.assertEqual(store.stats()["active"], 0)

    def test_sanitize_player_name(self):
        self.assertEqual(sanitize_player_name("Thomazo"), "Thomazo")
        self.assertEqual(sanitize_player_name("BotKopain"), "joueur")
        self.assertEqual(sanitize_player_name("a b<script>"), "joueur")


if __name__ == "__main__":
    unittest.main()
