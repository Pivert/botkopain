"""Tests du client LLM : extraction contenu/usage, charge utile cache et slots."""

import unittest

from app.config import load_config
from app.llm import LlmClient, extract_content, extract_usage


class LlmExtractionTests(unittest.TestCase):
    def test_extract_content_ignores_reasoning(self):
        payload = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "Bonjour !",
                        "reasoning_content": "long raisonnement interne",
                    }
                }
            ]
        }
        self.assertEqual(extract_content(payload), "Bonjour !")

    def test_extract_content_empty(self):
        self.assertEqual(extract_content({"choices": [{"message": {"content": None}}]}), "")
        self.assertEqual(extract_content({}), "")
        self.assertEqual(extract_content({"choices": []}), "")

    def test_extract_usage_cache_details(self):
        payload = {
            "usage": {
                "prompt_tokens": 120,
                "completion_tokens": 5,
                "prompt_tokens_details": {"cached_tokens": 100},
            },
            "timings": {"prompt_ms": 30.5},
        }
        self.assertEqual(
            extract_usage(payload),
            {"prompt_tokens": 120, "completion_tokens": 5, "cached_tokens": 100, "prompt_ms": 30.5},
        )

    def test_extract_usage_distinguishes_absent_from_zero(self):
        # Champ absent (proxy) → None ; zéro réel → 0
        self.assertIsNone(extract_usage({"usage": {"prompt_tokens": 10}})["cached_tokens"])
        self.assertEqual(
            extract_usage({"usage": {"prompt_tokens": 10, "prompt_tokens_details": {"cached_tokens": 0}}})[
                "cached_tokens"
            ],
            0,
        )


class PayloadTests(unittest.TestCase):
    def test_cache_prompt_and_thinking(self):
        client = LlmClient(load_config())
        payload = client.build_payload([{"role": "user", "content": "salut"}], max_tokens=42)
        self.assertEqual(payload["max_tokens"], 42)
        self.assertTrue(payload["cache_prompt"])
        self.assertEqual(payload["chat_template_kwargs"], {"enable_thinking": False})
        self.assertNotIn("id_slot", payload)  # aucun slot par défaut (serveur --parallel 1)

    def test_slot_affinity(self):
        client = LlmClient(load_config())
        payload = client.build_payload([{"role": "user", "content": "x"}], slot=2)
        self.assertEqual(payload["id_slot"], 2)


if __name__ == "__main__":
    unittest.main()
