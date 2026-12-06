"""Tests de contrat HTTP contre une instance en fonctionnement (skippés sinon).

Lancer le service puis : BOTKOPAIN_RAG_URL=http://127.0.0.1:5001 python -m unittest tests.test_contract -v
"""

import json
import os
import re
import unittest
import urllib.error
import urllib.request
import uuid

BASE_URL = os.environ.get("BOTKOPAIN_RAG_URL", "http://127.0.0.1:5001").rstrip("/")

# Champs interdits dans le contrat de réponse (surtout dans `actions`).
FORBIDDEN_FIELDS = ("requester", "owner", "pos1", "pos2", "recursive")
ACTION_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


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


def _presence(player: str, others=(), admin: bool = False) -> dict:
    """Les deux structures AJOUTÉES du contrat /v1/chat (validées côté service)."""
    players = [{"name": player, "position": [1, 2, 3], "role": "SPEAKER"}]
    for index, other in enumerate(others, start=1):
        players.append({"name": other, "position": [4 + index, 5, 6], "role": "OTHER"})
    return {
        "authenticated_speaker": {"name": player, "position": [1, 2, 3], "is_bkadmin": admin},
        "online_players_snapshot": {
            "at": "2026-12-06T11:00:00+01:00",
            "players": players,
        },
    }


def _chat_payload(session_id, player, query, request_id=None, detail=False,
                  room_messages=None, others=(), admin=False) -> dict:
    payload = {
        "request_id": request_id or str(uuid.uuid4()),
        "session_id": session_id,
        "player_name": player,
        "query": query,
        "detail": detail,
    }
    payload.update(_presence(player, others=others, admin=admin))
    if room_messages is not None:
        payload["room_messages"] = room_messages
    return payload


class ContractTests(unittest.TestCase):
    def setUp(self):
        if not _reachable():
            self.skipTest(f"service injoignable sur {BASE_URL}")

    def _assert_actions_shape(self, body: dict) -> list:
        """Contrat `actions` : liste de 0 ou 1 entrée, uuid4, jamais de champ pos/owner."""
        self.assertIn("actions", body, "champ actions absent de la réponse")
        actions = body["actions"]
        self.assertIsInstance(actions, list)
        self.assertLessEqual(len(actions), 1, "max 1 action par réponse")
        for action in actions:
            self.assertIsInstance(action, dict)
            self.assertRegex(action.get("id", ""), ACTION_ID_RE)
            self.assertIn(action.get("type"), ("create_area", "request_remove_area"))
            self.assertLessEqual(set(action.keys()), {"id", "type", "area_id"})
            if action["type"] == "create_area":
                self.assertEqual(set(action.keys()), {"id", "type"})
            else:
                self.assertIsInstance(action.get("area_id"), int)
            for field in FORBIDDEN_FIELDS:
                self.assertNotIn(field, action)
        return actions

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
            _chat_payload("test-suite:contract", "Pivert", "comment faire spawn ?"),
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertTrue(body["result"])
        self.assertNotIn("\n", body["result"])
        self.assertIn(body["meta"]["retrieval"], ("hit", "miss"))
        self.assertFalse(body["session_reset"])
        self._assert_actions_shape(body)

    def test_chat_validation(self):
        status, _ = _call("/v1/chat", {"session_id": "x", "player_name": "Pivert"})
        self.assertEqual(status, 400)

    def test_presence_structures_required(self):
        """Anti-usurpation : les deux structures sont obligatoires et validées."""
        payload = _chat_payload("test-suite:contract", "Pivert", "salut")
        for field in ("authenticated_speaker", "online_players_snapshot"):
            broken = dict(payload)
            del broken[field]
            status, _ = _call("/v1/chat", broken)
            self.assertEqual(status, 400, f"{field} accepté en absent")

        # is_bkadmin doit être un vrai booléen (jamais inféré).
        broken = dict(payload)
        broken["authenticated_speaker"] = {"name": "Pivert", "position": [1, 2, 3], "is_bkadmin": "true"}
        self.assertEqual(_call("/v1/chat", broken)[0], 400)

        # Le snapshot doit marquer le speaker authentifié, et lui seul, SPEAKER.
        broken = dict(payload)
        broken["online_players_snapshot"] = {
            "at": "2026-12-06T11:00:00+01:00",
            "players": [{"name": "Imposteur", "position": [0, 0, 0], "role": "SPEAKER"}],
        }
        self.assertEqual(_call("/v1/chat", broken)[0], 400)

        # player_name doit coller au speaker authentifié.
        broken = dict(payload)
        broken["player_name"] = "Imposteur"
        self.assertEqual(_call("/v1/chat", broken)[0], 400)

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
            _chat_payload(sid, "Pivert", "retiens ce mot secret : GRENADINE", request_id="mem1"),
        )
        status, body = _call(
            "/v1/chat",
            _chat_payload(sid, "Pivert", "quel était le mot secret ?", request_id="mem2"),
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
            _chat_payload(sid, "Pivert", "retiens que ma couleur préférée est l'INDIGO", request_id="room1"),
        )
        status, body = _call(
            "/v1/chat",
            _chat_payload(sid, "Kitty", "quelle est la couleur préférée de Pivert ?", request_id="room2",
                          others=("Pivert",)),
        )
        self.assertEqual(status, 200)
        self.assertIn("INDIGO", body["result"].upper(), f"fil de salon perdu : {body['result']}")

    def test_room_ambience_remembered(self):
        """Observation : le chat ambiant (room_messages) doit être exploitable ensuite."""
        sid = "test-suite:salon"
        _call("/v1/session/reset", {"session_id": sid})
        status, body = _call(
            "/v1/chat",
            _chat_payload(
                sid, "Kitty", "de quoi parlait Kitty tout à l'heure ? cite le bois préféré",
                request_id="amb1", room_messages=["Kitty: mon bois préféré c'est le cerisier"],
            ),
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
        question = "combien de blorptifrons dans un grumus ?"
        _call(
            "/v1/chat",
            _chat_payload("test-suite:evolution", "Pivert", question, request_id="miss1"),
        )
        self.assertTrue(
            any(question[:30] in q for q in self._missing_questions()),
            f"trou non détecté : {self._missing_questions()}",
        )

    def test_missing_from_user_feedback(self):
        """Évolution : un retour négatif du joueur signale la question précédente."""
        sid = "test-suite:evolution"
        _call("/v1/session/reset", {"session_id": sid})
        question = "quel est le meilleur serveur de la galaxie selon la doc ?"
        _call("/v1/chat", _chat_payload(sid, "Pivert", question, request_id="fb1"))
        _call("/v1/chat", _chat_payload(sid, "Pivert", "non, c'est faux ça !", request_id="fb2"))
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
            _chat_payload(sid, "Kitty", "quel est le code de la porte des toilettes ?", request_id="know1"),
        )
        self.assertEqual(status, 200)
        self.assertIn("1234", body["result"], f"connaissance ignorée : {body['result']}")

    def test_actions_field_contract(self):
        """Champ `actions` : toujours présent, max 1, uuid4, jamais de champ pos/owner."""
        status, body = _call(
            "/v1/chat",
            _chat_payload("test-suite:actions", "Kitty", "peux-tu créer une zone autour de moi ?"),
        )
        self.assertEqual(status, 200)
        actions = self._assert_actions_shape(body)
        for action in actions:
            # La réponse texte n'annonce jamais l'exécution (le jeu confirme).
            self.assertNotRegex(body["result"].lower(), r"c'est fait|voilà, .*créé")
        # Même contrôle sur une réponse lambda (liste vide, forme respectée).
        self.assertIsInstance(body["actions"], list)

    def test_profile_purge_endpoint(self):
        """Commande d'oubli : purge immédiate du profil positif d'un joueur."""
        status, body = _call("/v1/profile/purge", {"player": "Testeur"})
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["player"], "Testeur")
        self.assertIsInstance(body["purged"], int)
        # Idempotent, ciblé, jamais sur un nom invalide.
        self.assertEqual(_call("/v1/profile/purge", {"player": "Testeur"})[0], 200)
        self.assertEqual(_call("/v1/profile/purge", {"player": "bad name; drop"})[0], 400)
        self.assertEqual(_call("/v1/profile/purge", {})[0], 400)


if __name__ == "__main__":
    unittest.main()
