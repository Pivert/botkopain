"""Tests des profils positifs : extraction bornée, filtre positif, plafonds, purge, jobs."""

import asyncio
import tempfile
import time
import unittest
from pathlib import Path

from app import profiles
from app.knowledge import (
    KnowledgeStore,
    PROFILE_MAX_AGE_DAYS,
    PROFILE_MAX_PER_EXTRACTION,
    PROFILE_MAX_PER_PLAYER,
    is_acceptable_profile_item,
)


class ItemFilterTests(unittest.TestCase):
    def test_positive_supported_items_kept(self):
        for good in (
            "Aide souvent les nouveaux joueurs à construire leur première maison",
            "A réussi à monter une usine TechAge complète",
            "Préfère le bois cerisier pour ses constructions",
        ):
            self.assertTrue(is_acceptable_profile_item(good), good)

    def test_sensitive_diagnostic_rejected(self):
        for bad in (
            "Il est diabétique depuis l'enfance",
            "Souffre de dépression",
            "A 42 ans et vit à Lyon",
            "Est de confession catholique",
        ):
            self.assertFalse(is_acceptable_profile_item(bad), bad)

    def test_secrets_rejected(self):
        for bad in (
            "Mot de passe : 1234",
            "Donne souvent son code de porte",
            "Clé du coffre : 987654",
            "Son IP est 45.148.10.7",
            "Contact bob@example.com",
        ):
            self.assertFalse(is_acceptable_profile_item(bad), bad)

    def test_negative_and_speculative_rejected(self):
        for bad in (
            "Déteste le PvP et les arènes",
            "A raté toutes ses parties hier",
            "C'est sûrement un tricheur en secret",
            "Peut-être qu'il aime le bois de chêne",
            "Il semble vouloir quitter le serveur",
        ):
            self.assertFalse(is_acceptable_profile_item(bad), bad)

    def test_empty_and_oversized_rejected(self):
        self.assertFalse(is_acceptable_profile_item(""))
        self.assertFalse(is_acceptable_profile_item("court"))
        self.assertFalse(is_acceptable_profile_item("x" * 500))


class ExtractionParsingTests(unittest.TestCase):
    def test_structured_json_with_service_stamped_proof(self):
        text = (
            '[{"texte": "Aide les nouveaux joueurs", "preuve_turn_id": "forgé", "date": "1999-01-01"}]'
        )
        items = profiles.parse_extraction(text, "T-42", "2026-12-06")
        self.assertEqual(len(items), 1)
        # preuve_turn_id et date sont ré-attribués côté service : le modèle ne forge rien.
        self.assertEqual(items[0], {
            "texte": "Aide les nouveaux joueurs",
            "preuve_turn_id": "T-42",
            "date": "2026-12-06",
        })

    def test_max_three_items_per_extraction(self):
        entries = ",".join(
            '{"texte": "Aide les joueurs numéro %d à construire"}' % i for i in range(5)
        )
        items = profiles.parse_extraction(f"[{entries}]", "T1", "2026-12-06")
        self.assertEqual(len(items), PROFILE_MAX_PER_EXTRACTION)
        self.assertLessEqual(len(items), 3)

    def test_invalid_json_yields_nothing(self):
        self.assertEqual(profiles.parse_extraction("pas du json", "T1", "2026-12-06"), [])
        self.assertEqual(profiles.parse_extraction("", "T1", "2026-12-06"), [])
        self.assertEqual(profiles.parse_extraction('{"texte": "x"}', "T1", "2026-12-06"), [])
        self.assertEqual(
            profiles.parse_extraction('[{"texte": "Il est diabétique et malade"}]', "T1", "2026-12-06"),
            [],
        )

    def test_json_embedded_in_prose(self):
        text = 'Voici le profil : [{"texte": "Préfère construire en cerisier", "x": 1}] fin.'
        items = profiles.parse_extraction(text, "T1", "2026-12-06")
        self.assertEqual(len(items), 1)


class ExtractionPromptTests(unittest.TestCase):
    def test_only_the_speaker_message_is_analyzed(self):
        message = "retiens que j'aide les novices à builder"
        built = profiles.build_extraction_messages("Kitty", message, "T1", "2026-12-06")
        user = built[1]["content"]
        self.assertIn(message, user)
        self.assertNotIn("room_messages", user)
        # Rien d'autre que le message du speaker (jamais les autres joueurs, jamais les logs).
        self.assertNotIn("Pivert", user)
        self.assertNotIn("journal", user.lower())

    def test_selection_caps_at_five_most_relevant(self):
        items = [
            {"texte": f"Préfère le matériau numéro {i} pour construire", "created_at": float(i)}
            for i in range(10)
        ]
        selected = profiles.select_relevant_items(items, "quel matériau pour construire ?", limit=5)
        self.assertLessEqual(len(selected), 5)


class ProfileStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = KnowledgeStore(Path(self.tmp.name) / "knowledge.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def _item(self, text):
        return {"texte": text, "preuve_turn_id": "T1", "date": "2026-12-06"}

    def test_max_three_new_items_per_extraction(self):
        items = [self._item(f"Aide les joueurs à construire la maison {i}") for i in range(5)]
        added = self.store.add_profile_items("Kitty", items, "T1", "2026-12-06")
        self.assertLessEqual(added, PROFILE_MAX_PER_EXTRACTION)
        self.assertLessEqual(self.store.profile_count("Kitty"), 3)

    def test_deduplicated_per_player(self):
        item = self._item("Préfère le bois cerisier pour ses constructions")
        self.assertEqual(self.store.add_profile_items("Kitty", [item], "T1", "2026-12-06"), 1)
        self.assertEqual(self.store.add_profile_items("Kitty", [item], "T2", "2026-12-06"), 0)
        self.assertEqual(self.store.profile_count("Kitty"), 1)

    def test_ceiling_per_player_keeps_newest(self):
        # 40 éléments uniques, 3 par appel → plafond 20-30 (30) gardés, les plus récents.
        now = time.time()
        for batch in range(14):
            items = [
                self._item(f"Aide les joueurs à construire le poste {batch}-{i}") for i in range(3)
            ]
            self.store.add_profile_items(
                "Kitty", items, f"T{batch}", "2026-12-06", now=now + batch
            )
        self.assertLessEqual(self.store.profile_count("Kitty"), PROFILE_MAX_PER_PLAYER)
        self.assertGreaterEqual(self.store.profile_count("Kitty"), 20)
        texts = [i["texte"] for i in self.store.list_profile_items("Kitty")]
        self.assertTrue(any("13-" in t for t in texts), "les plus récents doivent survivre")

    def test_purge_forget_command(self):
        self.store.add_profile_items("Kitty", [self._item("Aide les novices à construire")], "T1", "2026-12-06")
        self.store.add_profile_items("Pivert", [self._item("A réussi sa première usine")], "T1", "2026-12-06")
        purged = self.store.purge_profile("Kitty")
        self.assertEqual(purged, 1)
        self.assertEqual(self.store.profile_count("Kitty"), 0)
        self.assertEqual(self.store.profile_count("Pivert"), 1)  # purge ciblée
        self.assertEqual(self.store.purge_profile("Kitty"), 0)   # idempotent

    def test_retention_180_days_sliding(self):
        now = time.time()
        self.store.add_profile_items("Kitty", [self._item("Aide les novices à construire")], "T1", "2026-12-06", now=now)
        self.store.add_profile_items(
            "Kitty",
            [self._item("A réussi sa première usine TechAge")],
            "T0",
            "2026-06-01",
            now=now - (PROFILE_MAX_AGE_DAYS + 1) * 86400.0,
        )
        removed = self.store.sweep_profiles(now=now)
        self.assertEqual(removed, 1)
        remaining = [i["texte"] for i in self.store.list_profile_items("Kitty")]
        self.assertEqual(remaining, ["Aide les novices à construire"])


class _StubLlm:
    """LLM factice : capture les messages reçus et répond avec un JSON préparé."""

    def __init__(self, reply='[{"texte": "Aide les novices à construire"}]'):
        self.reply = reply
        self.calls: list[list[dict]] = []
        self.gate = asyncio.Event()

    async def chat(self, messages, max_tokens=None, slot=None):
        self.calls.append(messages)
        await self.gate.wait()
        return self.reply, {}


class ProfileExtractorTests(unittest.TestCase):
    def test_single_pending_job_per_player(self):
        async def scenario():
            store, tmp = self._store()
            llm = _StubLlm()
            extractor = profiles.ProfileExtractor(store, llm)
            self.assertTrue(extractor.schedule("Kitty", "j'aide les novices", "T1", "2026-12-06"))
            await asyncio.sleep(0)  # laisse le job démarrer (suspendu sur gate)
            # Un SEUL job en attente par joueur : la deuxième demande est écartée.
            self.assertFalse(extractor.schedule("Kitty", "encore moi", "T2", "2026-12-06"))
            self.assertTrue(extractor.is_pending("Kitty"))
            self.assertEqual(len(llm.calls), 1)
            llm.gate.set()
            for _ in range(3):
                await asyncio.sleep(0)
            self.assertFalse(extractor.is_pending("Kitty"))
            self.assertEqual(extractor.stats["skipped"], 1)
            tmp.cleanup()

        asyncio.run(scenario())

    def test_extraction_uses_only_speaker_message(self):
        async def scenario():
            store, tmp = self._store()
            llm = _StubLlm()
            extractor = profiles.ProfileExtractor(store, llm)
            extractor.schedule(
                "Kitty",
                "retiens que j'aide Pivert à builder sa maison",
                "T1",
                "2026-12-06",
            )
            await asyncio.sleep(0)
            llm.gate.set()
            for _ in range(3):
                await asyncio.sleep(0)
            prompt = llm.calls[0]
            user = prompt[1]["content"]
            self.assertIn("retiens que j'aide Pivert à builder sa maison", user)
            # Le message du speaker EST analysé (il parle de Pivert) mais aucun autre
            # canal (logs, ambiance) n'entre dans le prompt d'extraction.
            self.assertNotIn("NON FIABLES", user)
            self.assertNotIn("[JOUEURS_EN_LIGNE]", user)
            self.assertNotIn("[SOURCES_JEU_POUR_CE_TOUR]", user)
            tmp.cleanup()

        asyncio.run(scenario())

    def test_stored_items_are_positive_and_stamped(self):
        async def scenario():
            store, tmp = self._store()
            llm = _StubLlm(
                '[{"texte": "Aide les novices à construire", "preuve_turn_id": "forgé", "date": "1999"},'
                ' {"texte": "Il est diabétique", "preuve_turn_id": "forgé", "date": "1999"}]'
            )
            extractor = profiles.ProfileExtractor(store, llm)
            extractor.schedule("Kitty", "j'aide les novices", "T-77", "2026-12-06")
            await asyncio.sleep(0)
            llm.gate.set()
            for _ in range(3):
                await asyncio.sleep(0)
            items = store.list_profile_items("Kitty")
            self.assertEqual(len(items), 1)  # le trait sensible est écarté
            self.assertEqual(items[0]["preuve_turn_id"], "T-77")
            self.assertEqual(items[0]["date"], "2026-12-06")
            tmp.cleanup()

        asyncio.run(scenario())

    def test_cancel_prevents_revival_after_purge(self):
        async def scenario():
            store, tmp = self._store()
            llm = _StubLlm()
            extractor = profiles.ProfileExtractor(store, llm)
            extractor.schedule("Kitty", "j'aide les novices", "T1", "2026-12-06")
            await asyncio.sleep(0)
            self.assertTrue(extractor.cancel("Kitty"))  # commande d'oubli
            llm.gate.set()
            for _ in range(3):
                await asyncio.sleep(0)
            self.assertEqual(store.profile_count("Kitty"), 0)
            tmp.cleanup()

        asyncio.run(scenario())

    def _store(self):
        tmp = tempfile.TemporaryDirectory()
        store = KnowledgeStore(Path(tmp.name) / "knowledge.sqlite")
        return store, tmp


if __name__ == "__main__":
    unittest.main()
