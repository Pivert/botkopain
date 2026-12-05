"""Tests des outils : parsing strict, validation sans eval, heure locale."""

import unittest

from app import tools


class ParseToolTests(unittest.TestCase):
    def test_valid_tool_call(self):
        parsed = tools.parse_tool_call('TOOL_CALL:search_death_coordinates(username="Thomazo")')
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["name"], "search_death_coordinates")
        self.assertEqual(parsed["args"].get("username"), "Thomazo")

    def test_typo_tolerant_tool_call(self):
        parsed = tools.parse_tool_call('TOOOL_CALL:search_death_coordinates(username="Pivert")')
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["name"], "search_death_coordinates")

    def test_unknown_tool_rejected(self):
        self.assertIsNone(tools.parse_tool_call('TOOL_CALL:rm_rf(username="x")'))

    def test_no_marker(self):
        self.assertIsNone(tools.parse_tool_call("Oui, je t'explique :)"))

    def test_bare_and_int_args(self):
        parsed = tools.parse_tool_call('TOOL_CALL:search_death_coordinates(username="Bob", limit=7)')
        clean = tools.validate_args(parsed["name"], parsed["args"], "joueur")
        self.assertEqual(clean["username"], "Bob")
        self.assertEqual(clean["limit"], 7)

    def test_injection_never_evaluated(self):
        parsed = tools.parse_tool_call('TOOL_CALL:search_death_coordinates(username="__import__(1)")')
        clean = tools.validate_args(parsed["name"], parsed["args"], "joueur")
        self.assertEqual(clean["username"], "joueur")  # caractères invalides → défaut

    def test_bot_name_rejected(self):
        parsed = tools.parse_tool_call('TOOL_CALL:search_death_coordinates(username="BotKopain")')
        clean = tools.validate_args(parsed["name"], parsed["args"], "Pivert")
        self.assertEqual(clean["username"], "Pivert")

    def test_bad_dates_dropped(self):
        parsed = tools.parse_tool_call(
            'TOOL_CALL:search_death_coordinates(username="Bob", start_date="hier; DROP")'
        )
        clean = tools.validate_args(parsed["name"], parsed["args"], "joueur")
        self.assertNotIn("start_date", clean)
        self.assertEqual(clean["limit"], 3)

    def test_limit_bounded(self):
        parsed = tools.parse_tool_call('TOOL_CALL:search_death_coordinates(username="Bob", limit=999)')
        clean = tools.validate_args(parsed["name"], parsed["args"], "joueur")
        self.assertEqual(clean["limit"], 10)


class TimeTests(unittest.TestCase):
    def test_current_time_text(self):
        text = tools.current_time_text("Europe/Paris")
        self.assertRegex(text, r"^(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche) \d{1,2} ")
        self.assertIn("Europe/Paris", text)


if __name__ == "__main__":
    unittest.main()
