"""Tests d'assemblage du prompt : persona stable, budgets, suite d'outils."""

import unittest

from app import prompting
from app.rag import Hit


def _hit(i: int) -> Hit:
    return Hit(source=f"doc{i}.md", title=f"doc{i}", section="Sec", score=0.5, text="contenu " + str(i))


class PromptingTests(unittest.TestCase):
    def test_context_block_contains_essentials(self):
        block = prompting.build_context_block(
            [_hit(1)], "Pivert", "lundi 1 janvier 2026, 10:00 (Europe/Paris)", ["[Conversations précédentes: x]"]
        )
        self.assertIn("Joueur qui te parle : Pivert.", block)
        self.assertIn("Date et heure actuelles", block)
        self.assertIn("[1] (doc1.md — Sec)", block)
        self.assertIn("[Conversations précédentes: x]", block)
        self.assertTrue(block.startswith("[CONTEXTE"))
        self.assertTrue(block.endswith("[/CONTEXTE]"))

    def test_context_block_miss(self):
        block = prompting.build_context_block([], "Pivert", "maintenant", [])
        self.assertIn("Aucun extrait documentaire pertinent", block)

    def test_context_budget_capped(self):
        hits = [_hit(i) for i in range(20)]
        hits = [Hit(source=h.source, title=h.title, section="", score=1.0, text="x" * 2500) for h in hits]
        block = prompting.build_context_block(hits, "Pivert", "t", [])
        self.assertLessEqual(len(block), prompting.MAX_CONTEXT_CHARS + 800)
        block_detail = prompting.build_context_block(
            hits, "Pivert", "t", [], max_chars=prompting.MAX_CONTEXT_CHARS_DETAIL
        )
        self.assertLessEqual(len(block_detail), prompting.MAX_CONTEXT_CHARS_DETAIL + 800)
        self.assertGreater(len(block_detail), len(block))

    def test_messages_persona_first(self):
        persona = "PERSONA FIXE"
        msgs = prompting.build_messages(
            persona, "CTX", [{"role": "user", "content": "salut"}, {"role": "assistant", "content": "yo"}], "question"
        )
        self.assertEqual(msgs[0], {"role": "system", "content": persona})
        self.assertEqual(msgs[-1], {"role": "user", "content": "question"})
        self.assertEqual([m["role"] for m in msgs], ["system", "system", "user", "assistant", "user"])

    def test_history_budget(self):
        history = [{"role": "user", "content": "y" * 2000} for _ in range(6)]
        msgs = prompting.build_messages("P", "CTX", history, "q")
        history_kept = msgs[2:-1]
        self.assertLessEqual(len(history_kept), 3)
        self.assertLessEqual(
            sum(len(m["content"]) for m in history_kept), prompting.MAX_HISTORY_CHARS + 2000
        )

    def test_tool_followup_mentions_result(self):
        followup = prompting.build_tool_followup("search_death_coordinates", "Pivert: x=1,y=2")
        self.assertIn("search_death_coordinates", followup)
        self.assertIn("x=1,y=2", followup)


class ExpansionTests(unittest.TestCase):
    def test_merge_expansion(self):
        merged = prompting.merge_expansion("peut-on se battre ?", "pvp combat tuer arène règles")
        self.assertIn("peut-on se battre ?", merged)
        self.assertIn("pvp combat", merged)

    def test_merge_expansion_empty(self):
        self.assertEqual(prompting.merge_expansion("q", "  \n "), "q")


class RerankTests(unittest.TestCase):
    def test_parse_rerank(self):
        self.assertEqual(prompting.parse_rerank("3,1,7", 10), [2, 0, 6])
        self.assertEqual(prompting.parse_rerank("2 2 99 1", 3), [1, 0])
        self.assertIsNone(prompting.parse_rerank("aucun numéro ici", 5))
        self.assertIsNone(prompting.parse_rerank("", 5))

    def test_apply_rerank(self):
        hits = [f"h{i}" for i in range(5)]
        self.assertEqual(prompting.apply_rerank([2, 0], hits), ["h2", "h0", "h1", "h3", "h4"])
        self.assertEqual(prompting.apply_rerank(None, hits), hits)


if __name__ == "__main__":
    unittest.main()
