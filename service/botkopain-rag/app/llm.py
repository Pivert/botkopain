"""Client LLM OpenAI-compatible (llama.cpp) avec bornage des appels simultanés."""

from __future__ import annotations

import asyncio

from .config import Config

_MAX_CONCURRENT_LLM = 2


class LlmError(Exception):
    """Erreur de transport ou de protocole LLM."""


class LlmBusy(Exception):
    """Trop d'appels LLM simultanés : on renvoie un repli plutôt qu'une file infinie."""


def extract_content(payload: dict) -> str:
    """Ne retient que le contenu visible ; reasoning_content n'est jamais affiché."""
    try:
        message = payload["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return ""
    content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, str) else ""


def extract_usage(payload: dict) -> dict:
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        return {}
    details = usage.get("prompt_tokens_details") or {}
    timings = payload.get("timings") or {}
    return {
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        # None = champ absent (proxy) ; 0 = réellement aucun token de cache
        "cached_tokens": details.get("cached_tokens") if isinstance(details, dict) else None,
        "prompt_ms": timings.get("prompt_ms") if isinstance(timings, dict) else None,
    }


class LlmClient:
    """Client HTTP asynchrone, un seul worker en aval (sessions en mémoire)."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._sem = asyncio.Semaphore(_MAX_CONCURRENT_LLM)
        self._client = None

    def _get_client(self):
        if self._client is None:
            import httpx  # import tardif : les tests sans httpx restent exécutables

            headers = {"Content-Type": "application/json"}
            if self.cfg.llm_api_key:
                headers["Authorization"] = f"Bearer {self.cfg.llm_api_key}"
            self._client = httpx.AsyncClient(
                base_url=self.cfg.llm_base_url,
                headers=headers,
                timeout=self.cfg.llm_timeout_s,
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def build_payload(self, messages: list[dict], max_tokens: int | None = None, slot: int | None = None) -> dict:
        payload = {
            "model": self.cfg.llm_model,
            "messages": messages,
            "max_tokens": max_tokens or self.cfg.llm_max_tokens,
            "temperature": self.cfg.llm_temperature,
            # Réutilisation explicite du cache de préfixe (append-only côté service).
            "cache_prompt": True,
        }
        if slot is not None:
            # Affinité de slot (llama-server) : le cache KV vit par slot. Les appels
            # auxiliaires (expansion/rerank/compactage) doivent viser un autre slot
            # que la conversation principale. Nécessite --parallel >= 2 côté serveur.
            payload["id_slot"] = slot
        if not self.cfg.llm_thinking:
            # Le thinking consommerait les tokens de sortie ; vérifié fonctionnel sur llama.cpp.
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        return payload

    async def chat(
        self, messages: list[dict], max_tokens: int | None = None, slot: int | None = None
    ) -> tuple[str, dict]:
        """Un appel de complétion ; renvoie (contenu visible, usage enrichi)."""
        payload = self.build_payload(messages, max_tokens=max_tokens, slot=slot)
        try:
            await asyncio.wait_for(self._sem.acquire(), timeout=self.cfg.llm_timeout_s)
        except asyncio.TimeoutError as exc:
            raise LlmBusy("semaphore LLM saturé") from exc
        try:
            response = await self._get_client().post("/chat/completions", json=payload)
        except Exception as exc:  # noqa: BLE001 - transport : devient un repli côté API
            raise LlmError(str(exc)) from exc
        finally:
            self._sem.release()
        if response.status_code != 200:
            raise LlmError(f"HTTP {response.status_code}")
        try:
            data = response.json()
        except Exception as exc:  # noqa: BLE001
            raise LlmError("réponse JSON invalide") from exc
        return extract_content(data), extract_usage(data)

    async def probe(self) -> bool:
        """Sonde légère du backend (/models) — utilisée uniquement par /status."""
        try:
            response = await self._get_client().get("/models", timeout=2.0)
            return response.status_code == 200
        except Exception:  # noqa: BLE001
            return False
