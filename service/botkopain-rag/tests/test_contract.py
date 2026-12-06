"""Tests de contrat HTTP contre une instance en fonctionnement (skippés sinon).

Lancer le service puis : BOTKOPAIN_RAG_URL=http://127.0.0.1:5001 python -m unittest tests.test_contract -v
"""

import json
import os
import unittest
import urllib.error
import urllib.request
import uuid

BASE_URL = os.environ.get("BOTKOPAIN_RAG_URL", "http://127.0.0.1:5001").rstrip("/")


def _reachable() -> bool:
    try:
        with urllib.request.urlopen(BASE_URL + "/livez", timeout=2) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError):
        return False


def _call(path: str, payload: dict | None = None, timeout: float = 90.0):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        BASE_URL + path,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST" if payload is not None else "GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:  # codes 4xx/5xx : on les retourne tels quels
        return exc.code, json.loads(exc.read().decode("utf-8") or "{}")


class ContractTests(unittest.TestCase):
    def setUp(self):
        if not _reachable():
            self.skipTest(f"service injoignable sur {BASE_URL}")

    def test_livez_readyz(self):
        self.assertEqual(_call("/livez")[0], 200)
        status, body = _call("/readyz")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ready")

    def test_status_shape(self):
        status, body = _call("/status")
        self.assertEqual(status, 200)
        self.assertEqual(body["service"], "botkopain-rag")
        self.assertIn("corpus", body)
        self.assertIn("chunks", body["corpus"])
        self.assertIn("reachable", body["llm"])

    def test_chat_round_trip(self):
        status, body = _call(
            "/v1/chat",
            {
                "request_id": str(uuid.uuid4()),
                "session_id": "test-suite:contract",
                "player_name": "Pivert",
                "query": "comment faire spawn ?",
                "detail": False,
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertTrue(body["result"])
        self.assertNotIn("\n", body["result"])
        self.assertIn(body["meta"]["retrieval"], ("hit", "miss"))
        self.assertFalse(body["session_reset"])

    def test_chat_validation(self):
        status, _ = _call("/v1/chat", {"session_id": "x", "player_name": "Pivert"})
        self.assertEqual(status, 400)

    def test_session_reset(self):
        status, body = _call("/v1/session/reset", {"session_id": "test-suite:contract"})
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")

    def test_conversation_memory(self):
        """Acceptation oracle : la mémoire conversationnelle doit être réellement utilisée."""
        sid = "test-suite:memoire"
        _call("/v1/session/reset", {"session_id": sid})
        _call(
            "/v1/chat",
            {
                "request_id": "mem1",
                "session_id": sid,
                "player_name": "Pivert",
                "query": "retiens ce mot secret : GRENADINE",
                "detail": False,
            },
        )
        status, body = _call(
            "/v1/chat",
            {
                "request_id": "mem2",
                "session_id": sid,
                "player_name": "Pivert",
                "query": "quel était le mot secret ?",
                "detail": False,
            },
        )
        self.assertEqual(status, 200)
        self.assertIn("GRENADINE", body["result"], f"mémoire perdue : {body['result']}")
        self.assertNotIn("pas de mémoire", body["result"].lower())

    def test_shared_room_thread(self):
        """Multi-joueurs : le fil de salon (session partagé) est mémorisé pour tous."""
        sid = "test-suite:salon"
        _call("/v1/session/reset", {"session_id": sid})
        _call(
            "/v1/chat",
            {
                "request_id": "room1",
                "session_id": sid,
                "player_name": "Pivert",
                "query": "retiens que ma couleur préférée est l'INDIGO",
                "detail": False,
            },
        )
        status, body = _call(
            "/v1/chat",
            {
                "request_id": "room2",
                "session_id": sid,
                "player_name": "Kitty",
                "query": "quelle est la couleur préférée de Pivert ?",
                "detail": False,
            },
        )
        self.assertEqual(status, 200)
        self.assertIn("INDIGO", body["result"].upper(), f"fil de salon perdu : {body['result']}")

    def test_room_ambience_remembered(self):
        """Observation : le chat ambiant (room_messages) doit être exploitable ensuite."""
        sid = "test-suite:salon"
        _call("/v1/session/reset", {"session_id": sid})
        status, body = _call(
            "/v1/chat",
            {
                "request_id": "amb1",
                "session_id": sid,
                "player_name": "Kitty",
                "query": "de quoi parlait Kitty tout à l'heure ? cite le bois préféré",
                "detail": False,
                "room_messages": ["Kitty: mon bois préféré c'est le cerisier"],
            },
        )
        self.assertEqual(status, 200)
        lowered = body["result"].lower()
        self.assertTrue(
            any(terme in lowered for terme in ("cerisier", "ceris")),
            f"ambiance ignorée : {body['result']}",
        )

    def _missing_questions(self) -> list[str]:
        _status, body = _call("/v1/missing")
        return [item["question"] for item in body.get("missing", [])]

    def test_missing_self_detected(self):
        """Évolution : une question sans réponse doit atterrir dans /v1/missing."""
        question = "comment activer le mode licorne violet du serveur ?"
        _call(
            "/v1/chat",
            {
                "request_id": "miss1",
                "session_id": "test-suite:evolution",
                "player_name": "Pivert",
                "query": question,
                "detail": False,
            },
        )
        self.assertTrue(
            any(question[:40] in q for q in self._missing_questions()),
            f"trou non détecté : {self._missing_questions()}",
        )

    def test_missing_from_user_feedback(self):
        """Évolution : un retour négatif du joueur signale la question précédente."""
        sid = "test-suite:evolution"
        _call("/v1/session/reset", {"session_id": sid})
        question = "quel est le meilleur serveur de la galaxie selon la doc ?"
        _call(
            "/v1/chat",
            {"request_id": "fb1", "session_id": sid, "player_name": "Pivert", "query": question, "detail": False},
        )
        _call(
            "/v1/chat",
            {"request_id": "fb2", "session_id": sid, "player_name": "Pivert", "query": "non, c'est faux ça !", "detail": False},
        )
        self.assertTrue(
            any(question[:40] in q for q in self._missing_questions()),
            f"retour joueur ignoré : {self._missing_questions()}",
        )

    def test_bkremember_answered_after(self):
        """Évolution : une connaissance enseignée au vol doit être utilisable ensuite."""
        sid = "test-suite:evolution"
        _call("/v1/session/reset", {"session_id": sid})
        status, body = _call(
            "/v1/knowledge",
            {
                "author": "Pivert",
                "text": "Le code de la porte des toilettes du spawn est 1234.",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        status, body = _call(
            "/v1/chat",
            {
                "request_id": "know1",
                "session_id": sid,
                "player_name": "Kitty",
                "query": "quel est le code de la porte des toilettes ?",
                "detail": False,
            },
        )
        self.assertEqual(status, 200)
        self.assertIn("1234", body["result"], f"connaissance ignorée : {body['result']}")


if __name__ == "__main__":
    unittest.main()
