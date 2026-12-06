"""Tests d'assemblage du prompt : enveloppe de tour, sources, outils, expansion/rerank."""

import unittest

from app import prompting
from app.rag import Hit


def _hit(i: int) -> Hit:
    return Hit(source=f"doc{i}.md", title=f"doc{i}", section="Sec", score=0.5, text="contenu " + str(i))


class TurnEnvelopeTests(unittest.TestCase):
    def test_envelope_structure(self):
        turn = prompting.build_turn_messages(
            "Pivert", "dimanche 6 décembre 2026, 10:42 (Europe/Paris)", [_hit(1)], "comment spawn ?"
        )
        self.assertEqual(len(turn), 1)
        content = turn[0]["content"]
        self.assertTrue(content.startswith("[TOUR_DE_CONVERSATION]"))
        self.assertIn("Joueur : Pivert", content)
        self.assertIn("Date/heure : dimanche 6 décembre 2026, 10:42 (Europe/Paris)", content)
        self.assertIn("[SOURCES_JEU_POUR_CE_TOUR]", content)
        self.assertIn("[Source 1 — doc1.md / Sec]", content)
        self.assertIn("[QUESTION_DU_JOUEUR]\ncomment spawn ?\n[FIN_DU_TOUR]", content)

    def test_sources_miss(self):
        block = prompting.build_sources_block([])
        self.assertIn("Aucun extrait documentaire pertinent", block)

    def test_sources_budget_capped(self):
        hits = [Hit(source=f"d{i}.md", title="t", section="", score=1.0, text="x" * 2500) for i in range(20)]
        block = prompting.build_sources_block(hits)
        self.assertLessEqual(len(block), prompting.MAX_SOURCES_CHARS + 800)
        block_detail = prompting.build_sources_block(hits, max_chars=prompting.MAX_SOURCES_CHARS_DETAIL)
        self.assertGreater(len(block_detail), len(block))

    def test_question_extraction(self):
        turn = prompting.build_turn_messages("Pivert", "t", [], "où sont mes os ?")
        self.assertEqual(prompting.turn_question(turn), "où sont mes os ?")

    def test_room_ambience_in_envelope(self):
        turn = prompting.build_turn_messages(
            "Pivert", "t", [], "qu'est-ce que disait Kitty ?",
            room_messages=["Kitty: mon préféré c'est le bois de cerisier"],
        )
        content = turn[0]["content"]
        self.assertIn("[AMBIANCE_DU_SALON]", content)
        self.assertIn("Kitty: mon préféré c'est le bois de cerisier", content)
        # L'ambiance précède la question, qui reste en fin d'enveloppe
        self.assertLess(content.index("[AMBIANCE_DU_SALON]"), content.index("[QUESTION_DU_JOUEUR]"))

    def test_query_truncated(self):
        turn = prompting.build_turn_messages("Pivert", "t", [], "q" * 900)
        self.assertIn("q" * prompting.MAX_QUERY_CHARS, turn[0]["content"])
        self.assertNotIn("q" * (prompting.MAX_QUERY_CHARS + 10), turn[0]["content"])


class ToolFollowupTests(unittest.TestCase):
    def test_followup_is_a_message(self):
        followup = prompting.build_tool_followup("search_death_coordinates", "Pivert: x=1,y=2")
        self.assertEqual(followup["role"], "user")
        self.assertIn("search_death_coordinates", followup["content"])
        self.assertIn("x=1,y=2", followup["content"])


class CompactionTests(unittest.TestCase):
    def test_compaction_messages_merge_old_summary(self):
        msgs = prompting.build_compaction_messages("ancien résumé", "joueur: salut\nbot: bonjour")
        self.assertIn("Résumé cumulatif existant :\nancien résumé", msgs[1]["content"])
        self.assertIn("joueur: salut", msgs[1]["content"])
        self.assertIn("N'invente aucun fait de jeu", msgs[0]["content"])

    def test_format_turns_text(self):
        turn = prompting.build_turn_messages("Pivert", "t", [], "ma question ?")
        turn.append({"role": "assistant", "content": "ma réponse"})
        text = prompting.format_turns_text([turn])
        self.assertIn("joueur: ma question ?", text)
        self.assertIn("bot: ma réponse", text)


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
