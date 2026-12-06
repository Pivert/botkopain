"""Tests de l'outil de logs du jeu — portée privacy FIGÉE (jeu + joueur + hors CHAT)."""

import unittest

from app import loki
from app.config import load_config


class LogqlPrivacyTests(unittest.TestCase):
    """La requête ne contient QUE le serveur de jeu, le joueur, et l'exclusion CHAT."""

    def test_game_only_selector(self):
        query = loki.build_logql("Pivert", 60)
        self.assertIn('{job="minetest/luantiserver"}', query)
        self.assertNotIn("syslog", query)          # plus jamais Shorewall/DSM
        self.assertNotIn("brazil", query)          # jamais l'autre serveur
        self.assertNotIn("kubernetes", query)

    def test_player_filter_always_present(self):
        query = loki.build_logql("Pivert", 60)
        self.assertIn("Pivert", query)
        self.assertIn(loki.CHAT_EXCLUSION, query)

    def test_optional_filter_never_drops_privacy_terms(self):
        query = loki.build_logql("Zia", 30, "joins")
        self.assertIn("Zia", query)
        self.assertIn(loki.CHAT_EXCLUSION, query)
        self.assertIn("joins", query)

    def test_chat_exclusion_is_not_a_plain_substring(self):
        # Regex insensible à la casse sur « chat » suivi de « : » — jamais contournable
        self.assertIn("!~", loki.CHAT_EXCLUSION)
        self.assertIn("(?i)", loki.CHAT_EXCLUSION)

    def test_filter_cannot_inject_logql(self):
        query = loki.build_logql("Pivert", 60, 'x"} |= "CHAT')
        # le terme est échappé : il ne devient pas un opérateur
        self.assertEqual(query.count("{"), 1)
        self.assertNotIn('} |= "CHAT', query)


class ValidatePlayerTests(unittest.TestCase):
    def test_valid_names(self):
        self.assertEqual(loki.validate_player("Pivert", "X"), "Pivert")
        self.assertEqual(loki.validate_player("Zia-12", "X"), "Zia-12")

    def test_falls_back_to_speaker(self):
        self.assertEqual(loki.validate_player("", "Pivert"), "Pivert")
        self.assertEqual(loki.validate_player("../../etc", "Pivert"), "Pivert")
        self.assertEqual(loki.validate_player("a b<script>", "Pivert"), "Pivert")

    def test_no_valid_name_at_all(self):
        self.assertEqual(loki.validate_player("", ""), "")


class BuildQueryTests(unittest.TestCase):
    def test_minutes_validate(self):
        self.assertEqual(loki.validate_minutes("120"), 120)
        self.assertEqual(loki.validate_minutes("99999"), loki.MAX_MINUTES)
        self.assertEqual(loki.validate_minutes("abc"), loki.DEFAULT_MINUTES)

    def test_filter_validate_strips_controls(self):
        self.assertEqual(loki.validate_filter("joins\x00\x1b"), "joins")
        self.assertLessEqual(len(loki.validate_filter("x" * 500)), loki.FILTER_MAX_CHARS)


class SearchFallbackTests(unittest.TestCase):
    def test_fallback_keeps_player_and_chat_exclusion(self):
        calls = []
        original = loki.fetch_query_range

        def fake_fetch(cfg, logql, minutes, now=None):
            calls.append(logql)
            return [] if "introuvable" in logql else [(1700000000.0, "ACTION[Server]: Pivert joins game")]

        loki.fetch_query_range = fake_fetch
        try:
            out = loki.search_loki_text(load_config(), "Pivert", 60, "introuvable", False)
        finally:
            loki.fetch_query_range = original
        self.assertEqual(len(calls), 2)
        # LE REPLI GARDÉ LES DEUX INVARIANTS PRIVACY
        for logql in calls:
            self.assertIn("Pivert", logql)
            self.assertIn(loki.CHAT_EXCLUSION, logql)
        self.assertIn("Note", out)
        self.assertIn("joins", out)

    def test_no_fallback_when_filter_hits(self):
        original = loki.fetch_query_range
        loki.fetch_query_range = lambda cfg, logql, minutes, now=None: [
            (1700000000.0, "ACTION[Server]: Pivert joins game")
        ]
        try:
            out = loki.search_loki_text(load_config(), "Pivert", 60, "joins", False)
        finally:
            loki.fetch_query_range = original
        self.assertNotIn("Note", out)

    def test_connections_mode_without_player(self):
        """Sans player → mode CONNEXIONS : la requête part, nominative par construction."""
        calls = []
        original = loki.fetch_query_range

        def fake_fetch(cfg, logql, minutes, now=None):
            calls.append(logql)
            return [(1700000000.0, "Zia [10.0.0.1] joins game. List of players: Zia")]

        loki.fetch_query_range = fake_fetch
        try:
            out = loki.search_loki_text(load_config(), "", 60, "", False)
        finally:
            loki.fetch_query_range = original
        self.assertEqual(len(calls), 1)
        self.assertIn(loki.CONNECTIONS_PATTERN, calls[0])
        self.assertIn(loki.CHAT_EXCLUSION, calls[0])
        self.assertNotIn("10.0.0.1", out)  # IP masquée sans admin
        self.assertIn("joins game", out)


if __name__ == "__main__":
    unittest.main()
