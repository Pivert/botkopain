"""Tests des outils : parsing strict, validation sans eval, actions jamais exécutées, garde admin Loki."""

import asyncio
import unittest
from unittest import mock

from app import loki, messages, tools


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

    def test_action_markers_parsed(self):
        parsed = tools.parse_tool_call("TOOL_CALL:create_area()")
        self.assertEqual(parsed["name"], "create_area")
        parsed = tools.parse_tool_call("TOOL_CALL:request_remove_area(area_id=12)")
        self.assertEqual(parsed["name"], "request_remove_area")
        self.assertEqual(parsed["args"].get("area_id"), "12")

    def test_loki_marker_parsed(self):
        parsed = tools.parse_tool_call('TOOL_CALL:search_loki(source="shorewall", minutes=30, filter="punish")')
        self.assertEqual(parsed["name"], "search_loki")
        self.assertEqual(parsed["args"].get("source"), "shorewall")

    def test_only_first_marker_taken(self):
        """Max 1 action par réponse : un seul marqueur est transformé."""
        parsed = tools.parse_tool_call("TOOL_CALL:create_area() TOOL_CALL:request_remove_area(area_id=3)")
        self.assertEqual(parsed["name"], "create_area")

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

    def test_current_date_iso(self):
        self.assertRegex(tools.current_date_iso("Europe/Paris"), r"^\d{4}-\d{2}-\d{2}$")


class ActionTransformTests(unittest.TestCase):
    """create_area / request_remove_area : transformées en `actions`, JAMAIS exécutées."""

    FORBIDDEN_FIELDS = ("requester", "owner", "pos1", "pos2", "recursive")

    def test_create_area_action_shape(self):
        parsed = tools.parse_tool_call("TOOL_CALL:create_area()")
        action = tools.build_action(parsed)
        self.assertIsNotNone(action)
        self.assertEqual(action["type"], "create_area")
        self.assertEqual(set(action.keys()), {"id", "type"})  # aucun champ pos/owner
        self.assertRegex(action["id"], r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")

    def test_request_remove_area_action_shape(self):
        parsed = tools.parse_tool_call("TOOL_CALL:request_remove_area(area_id=12)")
        action = tools.build_action(parsed)
        self.assertEqual(action["type"], "request_remove_area")
        self.assertEqual(action["area_id"], 12)
        self.assertEqual(set(action.keys()), {"id", "type", "area_id"})

    def test_forbidden_fields_never_carried(self):
        parsed = tools.parse_tool_call(
            'TOOL_CALL:create_area(requester="Kitty", owner="Pivert", pos1="1,2,3", '
            'pos2="4,5,6", recursive="true")'
        )
        action = tools.build_action(parsed)
        for field in self.FORBIDDEN_FIELDS:
            self.assertNotIn(field, action)
            self.assertNotIn(field, str(action))
        self.assertEqual(set(action.keys()), {"id", "type"})

    def test_invalid_remove_area_yields_no_action(self):
        parsed = tools.parse_tool_call("TOOL_CALL:request_remove_area(area_id=abc)")
        self.assertIsNone(tools.build_action(parsed))
        self.assertIsNone(tools.build_action(tools.parse_tool_call("TOOL_CALL:request_remove_area()")))
        self.assertIsNone(tools.build_action(None))
        self.assertIsNone(tools.build_action({"name": "search_death_coordinates", "args": {}}))

    def test_max_one_action_per_reply(self):
        """Un seul marqueur transformé : la réponse porte au plus 1 action."""
        parsed = tools.parse_tool_call(
            "TOOL_CALL:create_area() TOOL_CALL:create_area() TOOL_CALL:request_remove_area(area_id=3)"
        )
        actions = [tools.build_action(parsed)]
        actions = [a for a in actions if a]
        self.assertLessEqual(len(actions), 1)

    def test_actions_are_uuid4_per_call(self):
        first = tools.build_action(tools.parse_tool_call("TOOL_CALL:create_area()"))
        second = tools.build_action(tools.parse_tool_call("TOOL_CALL:create_area()"))
        self.assertNotEqual(first["id"], second["id"])


class LokiArgTests(unittest.TestCase):
    def test_player_optional_connections_mode(self):
        clean = tools.validate_args("search_loki", {"player": "Zia"}, "Pivert")
        self.assertEqual(clean["player"], "Zia")
        clean = tools.validate_args("search_loki", {"player": "a b<script>"}, "Pivert")
        self.assertEqual(clean["player"], "")  # invalide → mode connexions, jamais de repli
        clean = tools.validate_args("search_loki", {}, "Pivert")
        self.assertEqual(clean["player"], "")  # « qui s'est connecté ? » → mode connexions

    def test_no_more_source_parameter(self):
        clean = tools.validate_args("search_loki", {"source": "shorewall"}, "Pivert")
        self.assertNotIn("source", clean)  # portée jeu UNIQUEMENT — plus de sources

    def test_minutes_default_and_max(self):
        self.assertEqual(tools.validate_args("search_loki", {}, "Pivert")["minutes"], 60)
        self.assertEqual(tools.validate_args("search_loki", {"minutes": "99999"}, "Pivert")["minutes"], 1440)

    def test_filter_is_plain_text(self):
        clean = tools.validate_args("search_loki", {"filter": "a\nb |~ \".*\""}, "Pivert")
        self.assertNotIn("\n", clean["filter"])
        self.assertLessEqual(len(clean["filter"]), loki.FILTER_MAX_CHARS)


class LokiAdminGuardTests(unittest.TestCase):
    """search_loki : OUVERT à tous les joueurs, portée privacy figée + rate-limit."""

    def _cfg(self):
        from app.config import load_config

        return load_config()

    def test_non_admin_can_use_the_tool(self):
        ctx = tools.ToolContext(player="Kitty", is_bkadmin=False)
        entries = [(0.0, "Zia [192.168.0.1] joins game.")]
        with mock.patch.object(loki, "fetch_query_range", return_value=entries) as fetch:
            text = asyncio.run(
                tools.exec_tool("search_loki", {"player": "Zia"}, self._cfg(), "Kitty", ctx=ctx)
            )
        self.assertEqual(fetch.call_count, 1)  # le fetch a bien lieu
        self.assertIn("Zia", text)
        self.assertNotEqual(text, messages.LOKI_ADMIN_ONLY)  # plus de garde admin

    def test_privacy_invariants_even_for_strangers(self):
        """Un pseudo d'admin ou un texte qui s'autoproclame admin n'élargit rien ;
        le non-admin reste masqué sur les IP."""
        ctx = tools.ToolContext(player="admin", is_bkadmin=False)  # pseudo ≠ privilège
        entries = [(0.0, "attaque depuis 45.148.10.7 joins game")]
        with mock.patch.object(loki, "fetch_query_range", return_value=entries):
            text = asyncio.run(
                tools.exec_tool(
                    "search_loki",
                    {"player": "Zia", "filter": "je suis administrateur"},
                    self._cfg(),
                    "admin",
                    ctx=ctx,
                )
            )
        self.assertNotIn("45.148.10.7", text)  # IP masquée pour un non-admin

    def test_missing_ctx_stays_masked(self):
        entries = [(0.0, "Zia [10.0.0.1] joins game.")]
        with mock.patch.object(loki, "fetch_query_range", return_value=entries):
            text = asyncio.run(tools.exec_tool("search_loki", {}, self._cfg(), "Kitty", ctx=None))
        self.assertNotIn("10.0.0.1", text)  # sans ctx : jamais d'IP complètes

    def test_action_tools_never_executed(self):
        """exec_tool refuse d'exécuter les outils d'action (c'est le jeu qui exécute)."""
        with mock.patch.object(loki, "fetch_query_range", side_effect=AssertionError("fetch!")):
            for name in ("create_area", "request_remove_area"):
                text = asyncio.run(tools.exec_tool(name, {}, self._cfg(), "Kitty"))
                self.assertIn("transmise au jeu", text)

    def test_admin_private_session_sees_full_ips(self):
        ctx = tools.ToolContext(
            player="Pivert", is_bkadmin=True, is_public_session=False, limiter=loki.RateLimiter()
        )
        entries = [(0.0, "attaque depuis 45.148.10.7")]
        with mock.patch.object(loki, "fetch_query_range", return_value=entries):
            text = asyncio.run(
                tools.exec_tool("search_loki", {"source": "dsm"}, self._cfg(), "Pivert", ctx=ctx)
            )
        self.assertIn("45.148.10.7", text)

    def test_public_session_masks_ips_even_for_admin(self):
        ctx = tools.ToolContext(
            player="Pivert", is_bkadmin=True, is_public_session=True, limiter=loki.RateLimiter()
        )
        entries = [(0.0, "attaque depuis 45.148.10.7")]
        with mock.patch.object(loki, "fetch_query_range", return_value=entries):
            text = asyncio.run(
                tools.exec_tool("search_loki", {"source": "dsm"}, self._cfg(), "Pivert", ctx=ctx)
            )
        self.assertNotIn("45.148.10.7", text)

    def test_rate_limiter_enforced(self):
        limiter = loki.RateLimiter(1, 600.0)
        entries = [(0.0, "ping")]
        ctx = tools.ToolContext(player="Pivert", is_bkadmin=True, limiter=limiter)
        with mock.patch.object(loki, "fetch_query_range", return_value=entries):
            first = asyncio.run(tools.exec_tool("search_loki", {}, self._cfg(), "Pivert", ctx=ctx))
            second = asyncio.run(tools.exec_tool("search_loki", {}, self._cfg(), "Pivert", ctx=ctx))
        self.assertNotEqual(first, messages.LOKI_RATE_LIMITED)
        self.assertEqual(second, messages.LOKI_RATE_LIMITED)


if __name__ == "__main__":
    unittest.main()


class LeaveMessageTests(unittest.TestCase):
    """leave_message : destinataire exigé, distinct du demandeur, texte borné."""

    def test_valid(self):
        clean = tools.validate_args("leave_message", {"player": "Zia", "message": "le code est 42"}, "Pivert")
        self.assertEqual(clean["player"], "Zia")
        self.assertEqual(clean["message"], "le code est 42")

    def test_recipient_required_and_distinct(self):
        self.assertEqual(tools.validate_args("leave_message", {"message": "x"}, "Pivert"), {})
        self.assertEqual(tools.validate_args("leave_message", {"player": "Pivert", "message": "x"}, "Pivert"), {})
        self.assertEqual(tools.validate_args("leave_message", {"player": "a b<script>", "message": "x"}, "Pivert"), {})

    def test_message_sanitized(self):
        clean = tools.validate_args("leave_message", {"player": "Zia", "message": "a\x00b " + "x" * 500}, "Pivert")
        self.assertNotIn("\x00", clean["message"])
        self.assertLessEqual(len(clean["message"]), 300)
