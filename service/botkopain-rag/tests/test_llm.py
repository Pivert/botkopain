"""Tests du client LLM : extraction du contenu visible et charge utile."""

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

    def test_extract_usage(self):
        usage = extract_usage({"usage": {"prompt_tokens": 10, "completion_tokens": 5}})
        self.assertEqual(usage, {"prompt_tokens": 10, "completion_tokens": 5})
        self.assertEqual(extract_usage({}), {})


class PayloadTests(unittest.TestCase):
    def test_thinking_disabled_by_default(self):
        client = LlmClient(load_config())
        payload = client.build_payload([{"role": "user", "content": "salut"}], max_tokens=42)
        self.assertEqual(payload["max_tokens"], 42)
        self.assertEqual(payload["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual(payload["model"], load_config().llm_model)


if __name__ == "__main__":
    unittest.main()
