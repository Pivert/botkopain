"""Configuration de botkopain-rag : uniquement des variables d'environnement."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _env_str(name: str, default: str) -> str:
    value = os.environ.get(name)
    return default if value is None or value.strip() == "" else value.strip()


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.environ.get(name, "")
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(lo, min(hi, value))


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(name, "")
    try:
        value = float(raw)
    except ValueError:
        return default
    return max(lo, min(hi, value))


def _env_optional_int(name: str) -> int | None:
    raw = os.environ.get(name, "")
    try:
        return int(raw)
    except ValueError:
        return None


@dataclass(frozen=True)
class Config:
    port: int
    llm_base_url: str
    llm_model: str
    llm_api_key: str
    llm_temperature: float
    llm_max_tokens: int
    llm_detail_max_tokens: int
    llm_timeout_s: float
    llm_thinking: bool
    rag_k: int
    bones_url: str
    bones_timeout_s: float
    session_ttl_minutes: int
    max_query_chars: int
    corpus_dir: Path
    index_path: Path
    rebuild_index: str  # auto | always | never
    persona_path: Path
    tz_name: str
    query_expansion: bool
    rerank: bool
    sessions_db: Path
    llm_main_slot: int | None
    llm_aux_slot: int | None
    loki_url: str
    loki_tenant: str
    loki_timeout_s: float
    loki_max_lines: int
    loki_max_chars: int
    loki_rate_limit: int
    loki_rate_window_s: int


def load_config() -> Config:
    """Lit la configuration depuis l'environnement (valeurs par défaut = déploiement local)."""
    return Config(
        port=_env_int("PORT", 5001, 1, 65535),
        llm_base_url=_env_str("LLM_BASE_URL", "http://192.168.232.36:8000/v1").rstrip("/"),
        llm_model=_env_str("LLM_MODEL", "Qwen4-35B-A3B"),
        llm_api_key=os.environ.get("LLM_API_KEY", ""),
        llm_temperature=_env_float("LLM_TEMPERATURE", 0.2, 0.0, 2.0),
        llm_max_tokens=_env_int("LLM_MAX_TOKENS", 350, 16, 4000),
        llm_detail_max_tokens=_env_int("LLM_DETAIL_MAX_TOKENS", 1000, 16, 8000),
        llm_timeout_s=_env_float("LLM_TIMEOUT_S", 60.0, 1.0, 300.0),
        llm_thinking=os.environ.get("LLM_THINKING", "off").strip().lower() in ("on", "true", "1"),
        rag_k=_env_int("RAG_K", 8, 0, 40),
        bones_url=_env_str("BONES_URL", "").rstrip("/"),
        bones_timeout_s=_env_float("BONES_TIMEOUT_S", 5.0, 0.5, 60.0),
        # TTL 7 jours glissants : une conversation de jeu reprise le lendemain doit survivre.
        session_ttl_minutes=_env_int("SESSION_TTL_MINUTES", 10080, 1, 43200),
        sessions_db=Path(_env_str("SESSIONS_DB", "/data/sessions/sessions.sqlite")),
        llm_main_slot=_env_optional_int("LLM_MAIN_SLOT"),
        llm_aux_slot=_env_optional_int("LLM_AUX_SLOT"),
        max_query_chars=_env_int("MAX_QUERY_CHARS", 500, 50, 4000),
        corpus_dir=Path(_env_str("CORPUS_DIR", str(PROJECT_ROOT / "corpus" / "doc_fr"))),
        index_path=Path(_env_str("INDEX_PATH", str(PROJECT_ROOT / "index" / "rag.sqlite"))),
        rebuild_index=_env_str("REBUILD_INDEX", "auto"),
        persona_path=Path(_env_str("PERSONA_PATH", str(PROJECT_ROOT / "prompts" / "persona.md"))),
        tz_name=_env_str("TZ_NAME", "Europe/Paris"),
        query_expansion=os.environ.get("QUERY_EXPANSION", "on").strip().lower() in ("on", "true", "1"),
        rerank=os.environ.get("RERANK", "on").strip().lower() in ("on", "true", "1"),
        # Outil search_loki : endpoint interne du gateway Loki, tenant en X-Scope-OrgID.
        loki_url=_env_str("LOKI_URL", "http://loki-gateway.loki.svc.cluster.local").rstrip("/"),
        loki_tenant=_env_str("LOKI_TENANT", "monitoring"),
        # Timeout borné 5-10 s (verdict oracle).
        loki_timeout_s=_env_float("LOKI_TIMEOUT_S", 8.0, 5.0, 10.0),
        loki_max_lines=_env_int("LOKI_MAX_LINES", 100, 1, 500),
        loki_max_chars=_env_int("LOKI_MAX_CHARS", 20000, 1000, 100000),
        loki_rate_limit=_env_int("LOKI_RATE_LIMIT", 5, 1, 60),
        loki_rate_window_s=_env_int("LOKI_RATE_WINDOW_S", 600, 60, 3600),
    )
