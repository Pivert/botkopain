"""Tests de mise en forme des réponses (stdlib uniquement)."""

import unittest

from app import messages
from app.formatting import (
    clean_reply,
    promises_action_success,
    strip_tool_markers,
    to_single_line,
)


class FormattingTests(unittest.TestCase):
    def test_single_line(self):
        self.assertEqual(to_single_line("Bonjour\nà\ntoi  !"), "Bonjour à toi !")

    def test_truncate_at_sentence(self):
        text = "Phrase une qui dure. " * 100
        out = to_single_line(text, max_len=60)
        self.assertLessEqual(len(out), 61)
        self.assertNotIn("\n", out)

    def test_strip_tool_markers(self):
        self.assertEqual(
            strip_tool_markers('TOOL_CALL:search_death_coordinates(username="Pivert")'),
            "",
        )
        self.assertEqual(strip_tool_markers("BotKopain: Salut !"), "Salut !")

    def test_strip_tool_markers_typo_tolerant(self):
        self.assertEqual(
            strip_tool_markers('TOOOL_CALL:search_death_coordinates(username="Pivert")'),
            "",
        )
        self.assertEqual(strip_tool_markers("toolcall:search_death_coordinates() ok?"), "ok?")

    def test_strip_action_markers(self):
        self.assertEqual(strip_tool_markers("TOOL_CALL:create_area()"), "")
        self.assertEqual(strip_tool_markers("TOOL_CALL:request_remove_area(area_id=12) bonjour"), "bonjour")

    def test_clean_reply_fallback(self):
        self.assertEqual(clean_reply("  \n "), messages.FALLBACK_EMPTY)

    def test_clean_reply_keeps_content(self):
        self.assertEqual(clean_reply("Voilà\nla réponse."), "Voilà la réponse.")


class ActionSuccessGuardTests(unittest.TestCase):
    """Sur un tour d'action de zone : JAMAIS d'annonce de succès ni d'exécution."""

    def test_success_claims_detected(self):
        for claim in (
            "C'est fait !",
            "Voilà, ta zone est créée",
            "J'ai créé la zone demandée",
            "La suppression est effectuée",
            "Action exécutée avec succès",
            "L'opération est réussie",
        ):
            self.assertTrue(promises_action_success(claim), claim)

    def test_pending_formulations_allowed(self):
        for safe in (
            "Demande transmise au jeu ; le résultat sera annoncé par le jeu.",
            "J'ai transmis ta demande de création de zone au jeu.",
            "Le jeu confirmera le résultat, je ne peux pas l'exécuter moi-même.",
            "Précise-moi l'identifiant de la zone à retirer.",
        ):
            self.assertFalse(promises_action_success(safe), safe)

    def test_no_false_positive_on_plain_replies(self):
        self.assertFalse(promises_action_success("Oui, TechAge est le mod central :)"))
        self.assertFalse(promises_action_success(""))


if __name__ == "__main__":
    unittest.main()
