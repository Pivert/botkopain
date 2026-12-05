"""Tests mécaniques du RAG FTS5 sur un corpus synthétique."""

import tempfile
import unittest
from pathlib import Path

from indexing.build_index import build_index
from app.rag import RagIndex, build_match_expression, query_tokens


class QueryTests(unittest.TestCase):
    def test_stopwords_removed(self):
        tokens = query_tokens("comment faire spawn ?")
        self.assertIn("spawn", tokens)
        self.assertNotIn("comment", tokens)

    def test_aliases_expand(self):
        tokens = query_tokens("où sont mes os")
        self.assertIn("bones", tokens)

    def test_match_expression_is_quoted(self):
        expr = build_match_expression(['foo" OR "bar', "baz"])
        self.assertEqual(expr, '"foo"" OR ""bar" OR "baz"')


class RagIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        corpus = root / "corpus" / "doc_fr"
        (corpus / "mods").mkdir(parents=True)
        (corpus / "mods" / "travelnet_README.md").write_text(
            "KEYWORDS: travelnet, reseau, station\n\n# Travelnet\n\n"
            "Le mod travelnet permet de créer un réseau de stations de téléportation.\n\n"
            "## Configuration\n\nPose deux stations et nomme leur réseau identiquement.\n",
            encoding="utf-8",
        )
        (corpus / "regs.md").write_text(
            "# Règlement\n\nIl est interdit de tuer les autres joueurs hors arène.\n",
            encoding="utf-8",
        )
        self.db_path = root / "index" / "rag.sqlite"
        self.manifest = build_index(corpus, self.db_path)
        self.index = RagIndex(str(self.db_path))

    def tearDown(self):
        self.index.close()
        self.tmp.cleanup()

    def test_manifest_counts(self):
        self.assertEqual(self.manifest["documents"], 2)
        self.assertGreaterEqual(self.manifest["chunks"], 2)

    def test_keyword_match(self):
        hits = self.index.search("comment utiliser travelnet", k=5)
        self.assertTrue(hits)
        self.assertIn("travelnet_README.md", hits[0].source)
        self.assertGreaterEqual(hits[0].score, 0.35)

    def test_title_match(self):
        hits = self.index.search("reglement", k=5)
        self.assertTrue(hits)
        self.assertIn("regs.md", hits[0].source)

    def test_absurd_query_empty(self):
        self.assertEqual(self.index.search("licornes violetnes dansent"), [])

    def test_fts_injection_safe(self):
        self.assertEqual(self.index.search('mort" OR "DROP TABLE'), [])

    def test_max_two_chunks_per_doc(self):
        hits = self.index.search("travelnet", k=5)
        sources = [h.source for h in hits]
        self.assertLessEqual(sources.count(hits[0].source), 2)


if __name__ == "__main__":
    unittest.main()
