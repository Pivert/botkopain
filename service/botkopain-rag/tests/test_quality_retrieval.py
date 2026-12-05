"""Tests de qualité de recherche sur le vrai corpus (skippés si corpus absent)."""

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from app.rag import RagIndex
from indexing.build_index import build_index

_CANDIDATES = [
    os.environ.get("CORPUS_DIR", ""),
    "/app/corpus/doc_fr",
    "/workdir/LocalDocuments/BotKopain_DocFR/doc_fr",
    "/home/pivert/LocalDocuments/BotKopain_DocFR/doc_fr",
]


def _find_corpus() -> Path | None:
    for candidate in _CANDIDATES:
        if candidate and Path(candidate).is_dir():
            return Path(candidate)
    return None


CORPUS = _find_corpus()

# (question, source attendu dans le top 5)
GOLDEN = [
    ("comment faire spawn", "Un_Monde_Merveilleux/spawn.md"),
    ("règles du serveur reglement", "Un_Monde_Merveilleux/Reglement_FR.md"),
    ("comment utiliser travelnet", "mods/travelnet_README.md"),
    ("comment protéger ma maison", "mods/protector_README.md"),
    ("comment miner efficacement", "luanti-player-manual/mining.md"),
    ("les commandes du serveur", "luanti-player-manual/server-commands.md"),
    ("armure et armors", "mods/3d_armor_README.md"),
    ("ascenseur celevator rail", "mods/celevator_francais.md"),
    # Régression 2026-12-06 : requêtes en langage naturel retombées à 0 source
    ("explique en détail comment faire progresser une mine TechAge TA3", "techage/manual_ta3_FR.md"),
    ("comment gagner de l'argent et quelles sont les règles du serveur ?", "Un_Monde_Merveilleux/Reglement_FR.md"),
    (
        "comment gagner de l'argent et quelles sont les règles du serveur ?",
        ("mods/currency_README.md", "mods/smartshop-guide.md", "mods/exchange-shop-guide.md"),
    ),
    # Régression 2026-12-06 (rapport utilisateur) : « Décris-moi le spawn en détail. »
    ("Décris-moi le spawn en détail.", "Un_Monde_Merveilleux/spawn.md"),
    ("décris-moi le spawn en détail.", "Un_Monde_Merveilleux/spawn.md"),
    # Régression 2026-12-06 (rapport utilisateur) : synonymie « se battre » ↔ « tuer / arène »
    ("peut-on se battre ?", "Un_Monde_Merveilleux/FAQ.md"),
]

# Sources qui ne doivent JAMAIS répondre à la question.
FORBIDDEN = [
    ("comment faire spawn", "mods/farming_README.md"),
    ("comment utiliser travelnet", "techage/manual_ta4_FR.md"),
]


@unittest.skipUnless(CORPUS, "corpus doc_fr introuvable")
class RetrievalQualityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="botkopain-quality-")
        db_path = Path(cls.tmp) / "rag.sqlite"
        cls.manifest = build_index(CORPUS, db_path)
        cls.index = RagIndex(str(db_path))

    @classmethod
    def tearDownClass(cls):
        cls.index.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_corpus_loaded(self):
        self.assertGreaterEqual(self.manifest["files"], 150)
        self.assertGreaterEqual(self.manifest["chunks"], 300)

    def test_golden_queries(self):
        for query, expected in GOLDEN:
            alternatives = (expected,) if isinstance(expected, str) else tuple(expected)
            with self.subTest(query=query):
                hits = self.index.search(query, k=5)
                sources = [h.source for h in hits]
                self.assertTrue(
                    any(alt in s for alt in alternatives for s in sources),
                    f"'{query}' : {alternatives} absents du top 5 → {sources}",
                )

    def test_forbidden_sources(self):
        for query, forbidden in FORBIDDEN:
            with self.subTest(query=query):
                sources = [h.source for h in self.index.search(query, k=5)]
                self.assertFalse(
                    any(forbidden in s for s in sources),
                    f"'{query}' : {forbidden} ne doit pas apparaître → {sources}",
                )

    def test_absurd_query_returns_nothing(self):
        self.assertEqual(self.index.search("licornes violetnes dansent sur la lune"), [])


if __name__ == "__main__":
    unittest.main()
