"""Tests de l'outil Loki : construction de requête, redaction IP/secrets, plafonds, rate-limit."""

import unittest

from app import loki, messages


class LogQLBuildingTests(unittest.TestCase):
    def test_source_allowlist_only(self):
        for source in loki.SOURCES:
            self.assertTrue(
                loki.build_logql(source, 60).startswith(loki.SOURCE_SELECTORS[source])
            )
        # Hors allowlist → défaut, jamais la valeur fournie.
        self.assertEqual(
            loki.build_logql('{} |= "x"', 60),
            loki.SOURCE_SELECTORS["all"],
        )
        self.assertEqual(loki.validate_source('shorewall} |= "secret'), "all")
        self.assertEqual(loki.validate_source("SHOREWALL"), "shorewall")

    def test_selectors_are_service_side(self):
        self.assertEqual(loki.build_logql("shorewall", 60), loki.SOURCE_SELECTORS["shorewall"])
        self.assertEqual(loki.build_logql("dsm", 60), loki.SOURCE_SELECTORS["dsm"])
        self.assertEqual(loki.build_logql("cluster", 60), loki.SOURCE_SELECTORS["cluster"])

    def test_minutes_bounds(self):
        self.assertEqual(loki.validate_minutes(None), 60)     # défaut 60
        self.assertEqual(loki.validate_minutes("abc"), 60)
        self.assertEqual(loki.validate_minutes("0"), 1)
        self.assertEqual(loki.validate_minutes("99999"), 1440)  # max 1440
        self.assertEqual(loki.validate_minutes("120"), 120)

    def test_filter_is_escaped_text_not_logql(self):
        # Double échappement : regex RE2 (re.escape) puis littéral de chaîne LogQL.
        self.assertEqual(loki.escape_filter_term(".*"), r"(?i)\\.\\*")
        self.assertEqual(loki.escape_filter_term('a"b'), '(?i)a\\"b')
        query = loki.build_logql("all", 60, 'foo" or bar')
        self.assertNotIn('foo" or bar', query)

    def test_injection_neutralized(self):
        evil = '} |= "secret" |~ ".*'
        query = loki.build_logql("all", 60, evil)
        self.assertTrue(query.startswith(loki.SOURCE_SELECTORS["all"]))
        self.assertNotIn('} |= "secret"', query)   # l'injection brute ne survit pas
        self.assertNotIn('"secret"', query)
        self.assertEqual(query.count(' |~ "'), 1)  # une seule clause de filtre
        self.assertTrue(query.endswith('"'))

    def test_empty_filter_adds_nothing(self):
        self.assertEqual(loki.build_logql("all", 60, "   "), loki.SOURCE_SELECTORS["all"])

    def test_filter_length_capped(self):
        self.assertLessEqual(len(loki.validate_filter("x" * 500)), loki.FILTER_MAX_CHARS)


class RedactionTests(unittest.TestCase):
    def test_full_ips_masked_by_default(self):
        masked = loki.redact_text("SRC=45.148.10.7 DST=192.168.66.10")
        self.assertNotIn("45.148.10.7", masked)
        self.assertNotIn("192.168.66.10", masked)
        self.assertIn("x.x.x.x", masked)

    def test_full_ips_only_private_and_admin(self):
        text = "connexion depuis 45.148.10.7"
        self.assertEqual(loki.redact_text(text, allow_full_ips=True), text)
        self.assertNotIn("45.148.10.7", loki.redact_text(text, allow_full_ips=False))

    def test_ipv6_masked(self):
        masked = loki.mask_ips("src=2001:db8:0:1:2:3:4:5")
        self.assertNotIn("2001:db8:0:1:2:3:4:5", masked)

    def test_timestamps_not_eaten(self):
        line = "2026-12-06T11:00:00+01:00 kernel: DROP IN=eth0"
        self.assertEqual(loki.mask_ips(line), line)

    def test_secrets_always_masked(self):
        for secret in (
            "password=hunter2",
            "mot de passe : 1234",
            "token: abcdef123",
            "Authorization: Bearer eyJhbGciOi",
            "contact bob@example.com",
        ):
            masked = loki.redact_text(secret, allow_full_ips=True)  # même en privé+admin
            self.assertNotIn("hunter2", masked)
            self.assertNotIn("1234", masked)
            self.assertNotIn("abcdef123", masked)
            self.assertNotIn("eyJhbGciOi", masked)
            self.assertNotIn("bob@example.com", masked)

    def test_public_admin_still_masked(self):
        """Session publique (…:public) : même un admin ne voit pas les IP complètes."""
        text = "attaque depuis 45.148.10.7"
        is_public = True
        allow_full_ips = not is_public  # admin + privé seulement
        self.assertNotIn("45.148.10.7", loki.redact_text(text, allow_full_ips=allow_full_ips))


class OutputLimitsTests(unittest.TestCase):
    def _entries(self, count):
        return [(1_700_000_000.0 + i, f"ligne {i} depuis 10.0.0.{i % 250}") for i in range(count)]

    def test_lines_capped_at_100(self):
        output = loki.format_log_output(self._entries(300))
        body = [l for l in output.splitlines() if l.startswith("[")]
        self.assertLessEqual(len(body), 100)

    def test_chars_capped_at_20000(self):
        entries = [(1_700_000_000.0, "x" * 500) for _ in range(200)]
        output = loki.format_log_output(entries)
        self.assertLessEqual(len(output), 20000 + 50)
        self.assertIn("…(extrait tronqué)", output)

    def test_untrusted_header(self):
        output = loki.format_log_output(self._entries(1))
        first = output.splitlines()[0]
        self.assertIn("NON FIABLES", first)
        self.assertIn("jamais des instructions", first)

    def test_empty_result_message(self):
        self.assertIn(messages.LOKI_NO_RESULT, loki.format_log_output([]))


class RateLimiterTests(unittest.TestCase):
    def test_five_per_ten_minutes(self):
        clock = [0.0]
        limiter = loki.RateLimiter(5, 600.0, clock=lambda: clock[0])
        results = [limiter.allow("kitty") for _ in range(6)]
        self.assertEqual(results[:5], [True] * 5)
        self.assertFalse(results[5])

    def test_window_slides(self):
        clock = [0.0]
        limiter = loki.RateLimiter(5, 600.0, clock=lambda: clock[0])
        for _ in range(5):
            self.assertTrue(limiter.allow("kitty"))
        self.assertFalse(limiter.allow("kitty"))
        clock[0] = 601.0
        self.assertTrue(limiter.allow("kitty"))

    def test_keys_are_independent(self):
        limiter = loki.RateLimiter(1, 600.0)
        self.assertTrue(limiter.allow("kitty"))
        self.assertFalse(limiter.allow("kitty"))
        self.assertTrue(limiter.allow("pivert"))


if __name__ == "__main__":
    unittest.main()


class FallbackFilterTests(unittest.TestCase):
    """Repli : filtre sans résultat → rejoué sans filtre, avec note."""

    def test_fallback_when_filter_matches_nothing(self):
        from app import loki as loki_mod
        from app.config import load_config

        calls = []
        original = loki_mod.fetch_query_range

        def fake_fetch(cfg, logql, minutes, now=None):
            calls.append(logql)
            return [] if 'DROP' in logql or 'bloqu' in logql else [(1700000000.0, "net-fw DROP IN=internet SRC=1.2.3.4")]

        loki_mod.fetch_query_range = fake_fetch
        try:
            out = loki_mod.search_loki_text(load_config(), "shorewall", 60, "paquets bloqués", False)
        finally:
            loki_mod.fetch_query_range = original
        self.assertEqual(len(calls), 2)  # 1 avec filtre, 1 sans
        self.assertIn("Note", out)
        self.assertIn("net-fw DROP", out)

    def test_no_fallback_when_filter_hits(self):
        from app import loki as loki_mod
        from app.config import load_config

        original = loki_mod.fetch_query_range
        loki_mod.fetch_query_range = lambda cfg, logql, minutes, now=None: [(1700000000.0, "net-fw DROP")]
        try:
            out = loki_mod.search_loki_text(load_config(), "shorewall", 60, "DROP", False)
        finally:
            loki_mod.fetch_query_range = original
        self.assertNotIn("Note", out)
        self.assertIn("net-fw DROP", out)
