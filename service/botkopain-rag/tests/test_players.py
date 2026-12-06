"""Tests anti-usurpation : validation des deux structures Luanti et enveloppe [JOUEURS_EN_LIGNE]."""

import unittest

from app import players


def _speaker(name="Kitty", position=(1, 2, 3), is_bkadmin=False):
    return {"name": name, "position": list(position), "is_bkadmin": is_bkadmin}


def _snapshot(entries=None, at="2026-12-06T11:00:00+01:00"):
    if entries is None:
        entries = [{"name": "Kitty", "position": [1, 2, 3], "role": "SPEAKER"}]
    return {"at": at, "players": entries}


class SpeakerValidationTests(unittest.TestCase):
    def test_valid_speaker(self):
        speaker = players.parse_authenticated_speaker(_speaker())
        self.assertIsNotNone(speaker)
        self.assertEqual(speaker.name, "Kitty")
        self.assertEqual(speaker.position, (1.0, 2.0, 3.0))
        self.assertFalse(speaker.is_bkadmin)

    def test_admin_flag_is_strict_bool(self):
        for bad in ("true", "false", 1, 0, None, "oui"):
            self.assertIsNone(
                players.parse_authenticated_speaker(_speaker(is_bkadmin=bad)),
                f"is_bkadmin={bad!r} accepté",
            )

    def test_missing_fields_rejected(self):
        self.assertIsNone(players.parse_authenticated_speaker({"name": "Kitty"}))
        self.assertIsNone(players.parse_authenticated_speaker(None))
        self.assertIsNone(players.parse_authenticated_speaker("Kitty"))

    def test_bad_name_or_position_rejected(self):
        self.assertIsNone(players.parse_authenticated_speaker(_speaker(name="")))
        self.assertIsNone(players.parse_authenticated_speaker(_speaker(name="a b; rm -rf")))
        self.assertIsNone(players.parse_authenticated_speaker(_speaker(position=(1, 2))))
        self.assertIsNone(players.parse_authenticated_speaker(_speaker(position=(1, 2, 3, 4))))
        self.assertIsNone(players.parse_authenticated_speaker(_speaker(position=(1, "x", 3))))
        self.assertIsNone(players.parse_authenticated_speaker(_speaker(position=(1, True, 3))))


class SnapshotValidationTests(unittest.TestCase):
    def test_valid_snapshot(self):
        parsed = players.parse_online_players_snapshot(_snapshot())
        self.assertIsNotNone(parsed)
        at, entries = parsed
        self.assertEqual(at, "2026-12-06T11:00:00+01:00")
        self.assertEqual(entries[0].role, "SPEAKER")

    def test_bad_at_rejected(self):
        for bad in ("hier", "", "2026-12-06", 42, None):
            self.assertIsNone(players.parse_online_players_snapshot(_snapshot(at=bad)), f"at={bad!r}")

    def test_bad_roles_rejected(self):
        entry = {"name": "Kitty", "position": [1, 2, 3], "role": "ADMIN"}
        self.assertIsNone(players.parse_online_players_snapshot(_snapshot([entry])))

    def test_empty_or_bounded_players(self):
        self.assertIsNone(players.parse_online_players_snapshot(_snapshot([])))
        many = [
            {"name": f"P{i}", "position": [0, 0, 0], "role": "OTHER"} for i in range(41)
        ]
        many[0] = {"name": "Kitty", "position": [1, 2, 3], "role": "SPEAKER"}
        self.assertIsNone(players.parse_online_players_snapshot(_snapshot(many)))

    def test_duplicate_names_rejected(self):
        entries = [
            {"name": "Kitty", "position": [1, 2, 3], "role": "SPEAKER"},
            {"name": "Kitty", "position": [4, 5, 6], "role": "OTHER"},
        ]
        self.assertIsNone(players.parse_online_players_snapshot(_snapshot(entries)))


class PresenceCrossValidationTests(unittest.TestCase):
    def test_valid_presence(self):
        snap = _snapshot(
            [
                {"name": "Kitty", "position": [1, 2, 3], "role": "SPEAKER"},
                {"name": "Pivert", "position": [4, 5, 6], "role": "OTHER"},
            ]
        )
        presence = players.parse_presence(_speaker(), snap, "Kitty")
        self.assertIsNotNone(presence)
        self.assertEqual(presence.speaker.name, "Kitty")
        self.assertEqual([p.role for p in presence.players], ["SPEAKER", "OTHER"])

    def test_player_name_must_match_authenticated_speaker(self):
        presence = players.parse_presence(_speaker(), _snapshot(), "Imposteur")
        self.assertIsNone(presence)

    def test_exactly_one_speaker_flag(self):
        snap = _snapshot(
            [
                {"name": "Kitty", "position": [1, 2, 3], "role": "SPEAKER"},
                {"name": "Pivert", "position": [4, 5, 6], "role": "SPEAKER"},
            ]
        )
        self.assertIsNone(players.parse_presence(_speaker(), snap, "Kitty"))

    def test_speaker_flag_must_be_the_authenticated_one(self):
        snap = _snapshot(
            [
                {"name": "Kitty", "position": [1, 2, 3], "role": "OTHER"},
                {"name": "Pivert", "position": [4, 5, 6], "role": "SPEAKER"},
            ]
        )
        self.assertIsNone(players.parse_presence(_speaker(), snap, "Kitty"))

    def test_speaker_must_be_present_in_snapshot(self):
        snap = _snapshot(
            [
                {"name": "Pivert", "position": [4, 5, 6], "role": "SPEAKER"},
            ]
        )
        self.assertIsNone(players.parse_presence(_speaker(), snap, "Kitty"))

    def test_no_cross_talk_between_the_two_structures(self):
        """Une structure valide ne rachète pas l'autre : les deux sont exigées."""
        self.assertIsNone(players.parse_presence(_speaker(), None, "Kitty"))
        self.assertIsNone(players.parse_presence(None, _snapshot(), "Kitty"))


class PlayersBlockTests(unittest.TestCase):
    def _presence(self, is_bkadmin=False):
        snap = _snapshot(
            [
                {"name": "Kitty", "position": [1, 2, 3], "role": "SPEAKER"},
                {"name": "Pivert", "position": [4, 5, 6], "role": "OTHER"},
            ]
        )
        return players.parse_presence(_speaker(is_bkadmin=is_bkadmin), snap, "Kitty")

    def test_block_content(self):
        block = players.build_players_block(self._presence())
        self.assertTrue(block.startswith("[JOUEURS_EN_LIGNE]"))
        self.assertTrue(block.endswith("[/JOUEURS_EN_LIGNE]"))
        self.assertIn("- SPEAKER Kitty — position (1, 2, 3)", block)
        self.assertIn("- OTHER Pivert — position (4, 5, 6)", block)
        self.assertIn("Demandeur authentifié (authenticated_speaker, fourni par Luanti) : Kitty", block)
        self.assertIn("at: 2026-12-06T11:00:00+01:00", block)

    def test_admin_status_reflected(self):
        self.assertIn("administrateur : non", players.build_players_block(self._presence()))
        self.assertIn("administrateur : oui", players.build_players_block(self._presence(True)))

    def test_format_position(self):
        self.assertEqual(players.format_position((1.0, 2.0, 3.0)), "(1, 2, 3)")
        self.assertEqual(players.format_position((4.5, 0.25, -2.0)), "(4.5, 0.25, -2)")


if __name__ == "__main__":
    unittest.main()
