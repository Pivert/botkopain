"""API HTTP de botkopain-rag : /v1/chat, /v1/session/reset, /livez, /readyz, /status."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import VERSION, formatting, messages, prompting, tools
from .config import Config, load_config
from .embed import try_create as try_create_embedder
from .llm import LlmBusy, LlmClient, LlmError
from .rag import RagIndex
from .sessions import Session, SessionStore
from indexing.build_index import ensure_index

log = logging.getLogger("botkopain-rag")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

MAX_BODY_BYTES = 16 * 1024
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_:%.\-]{1,80}$")
PLAYER_NAME_RE = re.compile(r"^[\w\-]{1,32}$", re.UNICODE)
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
LOCK_WAIT_S = 30.0
COMPACT_TOKENS = 200


@dataclass
class AppState:
    cfg: Config
    index: RagIndex | None
    persona: str
    llm: LlmClient
    store: SessionStore
    manifest: dict
    embedder: object | None = None
    started_at: float = field(default_factory=time.time)
    compacting: set[str] = field(default_factory=set)


def _fallback(
    request_id: str,
    result: str = messages.FALLBACK_UNAVAILABLE,
    status: str = "degraded",
    session_reset: bool = False,
) -> dict:
    return {
        "request_id": request_id,
        "result": result,
        "status": status,
        "session_reset": session_reset,
        "meta": {"retrieval": "none", "source_count": 0},
    }


def _load_manifest(index_path: Path) -> dict:
    manifest_path = index_path.parent / "manifest.json"
    try:
        with open(manifest_path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = load_config()
    index = None
    index_error = None
    manifest: dict = {}
    try:
        # Reconstruction à la volée si besoin : corpus ~177 fichiers, mesure journalisée.
        started = time.time()
        db_path, built = ensure_index(cfg.corpus_dir, cfg.index_path, cfg.rebuild_index)
        if built is not None:
            manifest = built
            log.info("index RAG reconstruit en %.2fs (%s chunks)", built.get("build_seconds", 0), built.get("chunks"))
        else:
            manifest = _load_manifest(db_path)
        log.info("index RAG chargé depuis %s en %.2fs", db_path, time.time() - started)
        index = RagIndex(str(db_path))
    except Exception as exc:  # noqa: BLE001 - prêt seulement si l'index charge
        index_error = str(exc)
        log.error("index RAG indisponible (%s) : %s", cfg.index_path, exc)
    persona = ""
    try:
        persona = prompting.load_persona(cfg.persona_path)
    except OSError as exc:
        log.error("persona indisponible (%s) : %s", cfg.persona_path, exc)
    state = AppState(
        cfg=cfg,
        index=index,
        persona=persona,
        llm=LlmClient(cfg),
        store=SessionStore(cfg.session_ttl_minutes),
        manifest=manifest,
        embedder=try_create_embedder(),
    )
    if index_error:
        state.manifest["error"] = index_error
    app.state.bot = state
    log.info(
        "botkopain-rag %s prêt : index=%s chunks=%s modèle=%s",
        VERSION,
        cfg.index_path,
        index.chunk_count if index else 0,
        cfg.llm_model,
    )
    try:
        yield
    finally:
        await state.llm.close()


app = FastAPI(title="botkopain-rag", version=VERSION, lifespan=lifespan)


@app.get("/livez")
async def livez() -> dict:
    return {"status": "alive"}


@app.get("/readyz")
async def readyz(request: Request) -> JSONResponse:
    state: AppState = request.app.state.bot
    ready = state.index is not None and bool(state.persona)
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "status": "ready" if ready else "not_ready",
            "chunks": state.index.chunk_count if state.index else 0,
        },
    )


@app.get("/status")
async def status(request: Request) -> dict:
    state: AppState = request.app.state.bot
    cfg = state.cfg
    return {
        "service": "botkopain-rag",
        "version": VERSION,
        "corpus": {
            "schema_version": state.manifest.get("schema_version"),
            "corpus_sha256": state.manifest.get("corpus_sha256"),
            "files": state.manifest.get("files"),
            "documents": state.manifest.get("documents"),
            "chunks": state.manifest.get("chunks"),
            "embeddings": state.manifest.get("embeddings", "none"),
            "hybrid_vectors": bool(state.index and state.index._has_vectors and state.embedder),
        },
        "llm": {
            "base_url": cfg.llm_base_url,
            "model": cfg.llm_model,
            "thinking": cfg.llm_thinking,
            "reachable": await state.llm.probe(),
        },
        "bones_url_configured": bool(cfg.bones_url),
        "sessions": state.store.stats(),
        "uptime_s": int(time.time() - state.started_at),
    }


@app.post("/v1/session/reset")
async def session_reset(request: Request) -> JSONResponse:
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        return JSONResponse(status_code=400, content={"status": "error", "detail": "corps trop volumineux"})
    try:
        payload = json.loads(body)
    except ValueError:
        return JSONResponse(status_code=400, content={"status": "error", "detail": "JSON invalide"})
    session_id = payload.get("session_id") if isinstance(payload, dict) else None
    if not isinstance(session_id, str) or not SESSION_ID_RE.match(session_id):
        return JSONResponse(status_code=400, content={"status": "error", "detail": "session_id invalide"})
    state: AppState = request.app.state.bot
    state.store.reset(session_id)
    return JSONResponse(content={"status": "ok"})


@app.post("/v1/chat")
async def chat(request: Request) -> JSONResponse:
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        return JSONResponse(status_code=400, content=_fallback("", result=""))
    try:
        payload = json.loads(body)
    except ValueError:
        return JSONResponse(status_code=400, content=_fallback("", result=""))
    if not isinstance(payload, dict):
        return JSONResponse(status_code=400, content=_fallback("", result=""))

    request_id = payload.get("request_id") or ""
    if not isinstance(request_id, str) or not REQUEST_ID_RE.match(request_id):
        request_id = ""
    session_id = payload.get("session_id")
    player_name = payload.get("player_name")
    query = payload.get("query")
    if (
        not isinstance(session_id, str)
        or not SESSION_ID_RE.match(session_id)
        or not isinstance(player_name, str)
        or not PLAYER_NAME_RE.match(player_name)
        or not isinstance(query, str)
        or not query.strip()
    ):
        return JSONResponse(status_code=400, content=_fallback(request_id, result=""))

    state: AppState = request.app.state.bot
    if state.index is None or not state.persona:
        return JSONResponse(status_code=503, content=_fallback(request_id))

    query = query.strip()[: state.cfg.max_query_chars]
    detail = bool(payload.get("detail", False))
    session = state.store.get(session_id)

    try:
        await asyncio.wait_for(session.lock.acquire(), timeout=LOCK_WAIT_S)
    except asyncio.TimeoutError:
        return JSONResponse(status_code=429, content=_fallback(request_id, result=messages.FALLBACK_BUSY))
    try:
        code, response = await _handle_chat(state, session, request_id, player_name, query, detail)
    finally:
        session.lock.release()
    return JSONResponse(status_code=code, content=response)


async def _handle_chat(
    state: AppState, session: Session, request_id: str, player_name: str, query: str, detail: bool
) -> tuple[int, dict]:
    cfg = state.cfg
    max_tokens = cfg.llm_detail_max_tokens if detail else cfg.llm_max_tokens
    max_len = 2000 if detail else 1000
    started = time.time()

    # 1) Expansion de requête : résout la synonymie (« se battre » → pvp tuer arène…)
    query_expanded = query
    if cfg.query_expansion:
        try:
            expansion, _ = await state.llm.chat(prompting.build_expansion_messages(query), max_tokens=60)
            query_expanded = prompting.merge_expansion(query, expansion)
        except LlmError as exc:
            log.info("expansion indisponible, requête brute (%s)", exc)

    # 2) Recherche élargie (BM25 + vecteurs) dans un pool de candidats
    final_k = cfg.rag_k * (2 if detail else 1)
    pool = state.index.search(query_expanded, k=max(final_k * 3, 24), embedder=state.embedder)

    # 3) Ré-ordonnancement par le modèle sur les titres/amorces, puis coupe au budget
    if cfg.rerank and len(pool) > final_k:
        try:
            verdict, _ = await state.llm.chat(prompting.build_rerank_messages(query, pool), max_tokens=40)
            pool = prompting.apply_rerank(prompting.parse_rerank(verdict, len(pool)), pool)
        except LlmError as exc:
            log.info("rerank indisponible, ordre BM25 conservé (%s)", exc)
    hits = pool[:final_k]

    if not hits:
        # Boucle de rétroaction : les questions sans extrait révèlent les trous du corpus.
        log.warning("aucun extrait documentaire pour: %r (joueur=%s)", query, player_name)
    context_block = prompting.build_context_block(
        hits,
        player_name,
        tools.current_time_text(cfg.tz_name),
        session.summary_texts(),
        max_chars=prompting.MAX_CONTEXT_CHARS_DETAIL if detail else prompting.MAX_CONTEXT_CHARS,
    )
    prompt_messages = prompting.build_messages(
        state.persona, context_block, session.prompt_history(), query
    )
    try:
        content, usage = await state.llm.chat(prompt_messages, max_tokens=max_tokens)
        tool_call = tools.parse_tool_call(content)
        if tool_call:
            try:
                tool_output = await tools.exec_tool(tool_call["name"], tool_call["args"], cfg, player_name)
            except tools.ToolUnavailable as exc:
                log.warning("outil indisponible (%s) : %s", request_id, exc)
                reply = messages.FALLBACK_TOOL_UNAVAILABLE
                state.store.add_exchange(session, query, reply)
                _schedule_compaction(state, session)
                return 200, {
                    "request_id": request_id,
                    "result": reply,
                    "status": "degraded",
                    "session_reset": _take_reset_flag(session),
                    "meta": {"retrieval": "hit" if hits else "miss", "source_count": len(hits)},
                }
            followup = prompting.build_tool_followup(tool_call["name"], tool_output)
            prompt_messages = prompt_messages + [
                {"role": "assistant", "content": content},
                {"role": "user", "content": followup},
            ]
            content, usage = await state.llm.chat(prompt_messages, max_tokens=max_tokens)
        reply = formatting.clean_reply(content, max_len=max_len)
    except LlmBusy as exc:
        log.warning("LLM saturé (%s) : %s", request_id, exc)
        return 429, _fallback(request_id, result=messages.FALLBACK_BUSY)
    except LlmError as exc:
        log.error("LLM indisponible (%s) : %s", request_id, exc)
        return 200, _fallback(request_id)

    _log_turn(request_id, player_name, hits, usage, time.time() - started)
    state.store.add_exchange(session, query, reply)
    _schedule_compaction(state, session)
    status_text = "ok" if reply != messages.FALLBACK_EMPTY else "degraded"
    return 200, {
        "request_id": request_id,
        "result": reply,
        "status": status_text,
        "session_reset": _take_reset_flag(session),
        "meta": {"retrieval": "hit" if hits else "miss", "source_count": len(hits)},
    }


def _take_reset_flag(session: Session) -> bool:
    reset = session.reset_happened
    session.reset_happened = False
    return reset


def _schedule_compaction(state: AppState, session: Session) -> None:
    """Compacte après la réponse ; en cas d'échec répété, tronque sans bloquer le joueur."""
    if not state.store.needs_compaction(session) or session.session_id in state.compacting:
        return
    state.compacting.add(session.session_id)

    async def _run() -> None:
        async def summarizer(conversation_text: str) -> str | None:
            prompt = prompting.build_compaction_messages(conversation_text)
            content, _ = await state.llm.chat(prompt, max_tokens=COMPACT_TOKENS)
            return formatting.to_single_line(content, max_len=400) or None

        try:
            async with session.lock:
                await state.store.compact(session, summarizer, on_failure="truncate")
        except Exception:  # noqa: BLE001 - la compaction ne casse jamais le chat
            log.exception("compactage échoué pour %s", session.session_id)
        finally:
            state.compacting.discard(session.session_id)

    asyncio.create_task(_run())


def _log_turn(request_id: str, player_name: str, hits, usage: dict, elapsed: float) -> None:
    log.info(
        "chat id=%s joueur=%s sources=%s %.2fs prompt_tokens=%s completion_tokens=%s",
        request_id or "-",
        player_name,
        len(hits),
        elapsed,
        usage.get("prompt_tokens"),
        usage.get("completion_tokens"),
    )


if __name__ == "__main__":
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run("app.main:app", host="0.0.0.0", port=load_config().port, workers=1)
