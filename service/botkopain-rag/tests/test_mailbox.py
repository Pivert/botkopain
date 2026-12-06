"""Tests de la boîte à messages (dépôt, livraison unique, bornes)."""

import tempfile
import unittest
from pathlib import Path

from app.mailbox import MailboxStore, sanitize_name, sanitize_text


class SanitizeTests(unittest.TestCase):
    def test_text(self):
        self.assertEqual(sanitize_text("bonjour\x00\x1b toi"), "bonjour toi")
        self.assertLessEqual(len(sanitize_text("x" * 500)), 300)

    def test_names(self):
        self.assertEqual(sanitize_name("Zia"), "Zia")
        self.assertEqual(sanitize_name("a b<script>"), "")
        self.assertEqual(sanitize_name(""), "")


class MailboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.box = MailboxStore(Path(self.tmp.name) / "m.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def test_store_and_claim_once(self):
        stored = self.box.store("Zia", "Pivert", "le code est 42")
        self.assertIsNotNone(stored)
        self.assertEqual(self.box.pending_count("Zia"), 1)
        first = self.box.claim("Zia")
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["sender"], "Pivert")
        self.assertEqual(first[0]["text"], "le code est 42")
        self.assertEqual(self.box.claim("Zia"), [])  # livraison UNIQUE

    def test_only_recipient_claims(self):
        self.box.store("Zia", "Pivert", "privé")
        self.assertEqual(self.box.claim("Kitty"), [])
        self.assertEqual(len(self.box.claim("Zia")), 1)

    def test_caps(self):
        for i in range(25):
            self.box.store("Zia", "Pivert", f"message {i}")
        self.assertLessEqual(self.box.pending_count("Zia"), 20)  # plafond 20
        self.assertIsNone(self.box.store("Zia", "Pivert", ""))     # texte vide refusé
        self.assertIsNone(self.box.store("", "Pivert", "x"))       # destinataire absent

    def test_sanitize_on_store(self):
        self.box.store("Zia", "Pivert", "bonjour\x00 les amis")
        msg = self.box.claim("Zia")[0]
        self.assertNotIn("\x00", msg["text"])

    def test_stats(self):
        self.box.store("Zia", "Pivert", "x")
        self.assertEqual(self.box.stats()["pending"], 1)


if __name__ == "__main__":
    unittest.main()
