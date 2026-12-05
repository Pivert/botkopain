"""Tests de mise en forme des réponses (stdlib uniquement)."""

import unittest

from app import messages
from app.formatting import clean_reply, strip_tool_markers, to_single_line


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

    def test_clean_reply_fallback(self):
        self.assertEqual(clean_reply("  \n "), messages.FALLBACK_EMPTY)

    def test_clean_reply_keeps_content(self):
        self.assertEqual(clean_reply("Voilà\nla réponse."), "Voilà la réponse.")


if __name__ == "__main__":
    unittest.main()
