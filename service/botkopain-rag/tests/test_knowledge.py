"""Tests d'évolution : trous de connaissances, retours joueurs, ajouts au vol."""

import tempfile
import unittest
from pathlib import Path

from app.knowledge import (
    KnowledgeStore,
    classify_feedback,
    is_unsatisfactory,
    strip_html,
)


class FeedbackTests(unittest.TestCase):
    def test_negative(self):
        self.assertEqual(classify_feedback("non, c'est faux ça"), "negative")
        self.assertEqual(classify_feedback("tu te trompes complètement"), "negative")
        self.assertEqual(classify_feedback("n'importe quoi"), "negative")
        self.assertEqual(classify_feedback("ça ne marche pas"), "negative")

    def test_positive(self):
        self.assertEqual(classify_feedback("merci, parfait !"), "positive")
        self.assertEqual(classify_feedback("c'est bon"), "positive")

    def test_neutral(self):
        self.assertIsNone(classify_feedback("et la mine de charbon alors ?"))
        self.assertIsNone(classify_feedback(""))

    def test_unsatisfactory_replies(self):
        self.assertTrue(is_unsatisfactory("Je n'ai pas cette information dans la documentation disponible."))
        self.assertTrue(is_unsatisfactory("Je ne sais pas."))
        self.assertFalse(is_unsatisfactory("Le spawn se trouve au centre de la carte :)"))


class HtmlTests(unittest.TestCase):
    def test_strip_html(self):
        title, text = strip_html(
            "<html><head><title>Doc</title><script>x()</script></head>"
            "<body><p>Bonjour le <b>monde</b></p></body></html>"
        )
        self.assertEqual(title, "Doc")
        self.assertIn("Bonjour le monde", text)
        self.assertNotIn("x()", text)


class MissingStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = KnowledgeStore(Path(self.tmp.name) / "k.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def test_register_and_dedupe(self):
        self.store.register_missing("comment faire X ?", "aucun extrait")
        self.store.register_missing("COMMENT faire x ?", "signalée par le joueur")
        items = self.store.list_missing()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].count, 2)

    def test_feedback_registers_previous_question(self):
        verdict = self.store.note_feedback("comment installer travelnet ?", "non, c'est faux !")
        self.assertEqual(verdict, "negative")
        items = self.store.list_missing()
        self.assertEqual(items[0].question, "comment installer travelnet ?")
        self.assertIn("joueur", items[0].reason)

    def test_feedback_positive_registers_nothing(self):
        verdict = self.store.note_feedback("comment installer travelnet ?", "merci parfait")
        self.assertEqual(verdict, "positive")
        self.assertEqual(self.store.list_missing(), [])


class KnowledgeAddTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = KnowledgeStore(Path(self.tmp.name) / "k.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_text_and_search(self):
        item_id = self.store.add_text("Le code des toilettes du spawn est 1234.", "Pivert")
        self.assertIsNotNone(item_id)
        hits = self.store.search("code toilettes spawn")
        self.assertEqual(len(hits), 1)
        self.assertIn("1234", hits[0]["text"])
        self.assertEqual(hits[0]["author"], "Pivert")
        self.assertEqual(self.store.search("licornes violetnes"), [])

    def test_add_url_rejects_bad_schemes(self):
        self.assertIsNone(self.store.add_url("ftp://exemple.fr", "Pivert"))
        self.assertIsNone(self.store.add_url("pas une url", "Pivert"))

    def test_stats(self):
        self.store.register_missing("q ?", "r")
        self.store.add_text("texte", "Pivert")
        stats = self.store.stats()
        self.assertEqual(stats["missing_open"], 1)
        self.assertEqual(stats["knowledge_items"], 1)


if __name__ == "__main__":
    unittest.main()
