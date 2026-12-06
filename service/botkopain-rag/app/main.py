"""API HTTP de botkopain-rag : /v1/chat, /v1/session/reset, /livez, /readyz, /status."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import VERSION, formatting, messages, players, prompting, sessions, tools
from .config import Config, load_config
from .rag import Hit, RagIndex
from .embed import try_create as try_create_embedder
from .knowledge import KnowledgeStore, is_unsatisfactory as knowledge_is_unsatisfactory
from .llm import LlmBusy, LlmClient, LlmError
from .mailbox import MailboxStore
from .loki import RateLimiter
from .profiles import ProfileExtractor, select_relevant_items
from .rag import RagIndex
from .sessions import Session, SessionStore, sanitize_player_name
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
    knowledge: object | None = None
    mailbox: object | None = None
    embedder: object | None = None
    profile_jobs: object | None = None
    loki_limiter: object | None = None
    started_at: float = field(default_factory=time.time)
    compacting: set[str] = field(default_factory=set)
    metrics: dict = field(default_factory=lambda: {
        "turns": 0,
        "cache_hits": 0,
        "cache_metrics_missing": 0,
        "prompt_tokens_total": 0,
        "cached_tokens_total": 0,
        "prompt_eval_ms": [],
        "total_ms": [],
        "compactions": 0,
        "compaction_failures": 0,
        "expansions": 0,
        "reranks": 0,
    })

    def cache_status(self) -> dict:
        m = self.metrics

        def pct(values: list, q: float):
            if not values:
                return None
            ordered = sorted(values)
            return ordered[min(len(ordered) - 1, int(q * len(ordered)))]

        return {
            "llm_cache_metrics_available": m["turns"] > m["cache_metrics_missing"],
            "turns": m["turns"],
            "turns_with_cache_hit": m["cache_hits"],
            "cache_hit_ratio": round(m["cache_hits"] / m["turns"], 3) if m["turns"] else None,
            "cached_tokens_total": m["cached_tokens_total"],
            "prompt_tokens_total": m["prompt_tokens_total"],
            "prompt_eval_ms_p50": pct(m["prompt_eval_ms"], 0.5),
            "prompt_eval_ms_p95": pct(m["prompt_eval_ms"], 0.95),
            "total_ms_p50": pct(m["total_ms"], 0.5),
            "total_ms_p95": pct(m["total_ms"], 0.95),
            "compactions": m["compactions"],
            "compaction_failures": m["compaction_failures"],
            "expansions": m["expansions"],
            "reranks": m["reranks"],
        }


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
        "actions": [],
        "meta": {"retrieval": "none", "source_count": 0},
    }


def _load_manifest(index_path: Path) -> dict:
    manifest_path = index_path.parent / "manifest.json"
    try:
        with open(manifest_path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def _writable_dir(directory: Path) -> bool:
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / ".write-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def _sanitize_room_messages(raw) -> list[str]:
    """Ambiance du salon : 15 messages max, 220 caractères chacun, texte seul."""
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw[-15:]:
        if isinstance(item, str) and item.strip():
            out.append(" ".join(item.split())[:220])
    return out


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
    sessions_db = cfg.sessions_db
    if not _writable_dir(sessions_db.parent):
        sessions_db = Path("/tmp") / "botkopain-sessions" / "sessions.sqlite"
        log.warning("SESSIONS_DB inaccessible, repli volatile sur %s", sessions_db)
    knowledge = None
    try:
        knowledge = KnowledgeStore(sessions_db.parent / "knowledge.sqlite")
    except sqlite3.Error as exc:  # pragma: no cover - jamais bloquant
        log.warning("base de connaissances indisponible : %s", exc)
    mailbox = None
    try:
        mailbox = MailboxStore(sessions_db.parent / "mailbox.sqlite")
        tools.set_mailbox_store(mailbox)
    except sqlite3.Error as exc:  # pragma: no cover - jamais bloquant
        log.warning("boîte à messages indisponible : %s", exc)
    llm_client = LlmClient(cfg)
    state = AppState(
        cfg=cfg,
        index=index,
        persona=persona,
        llm=llm_client,
        store=SessionStore(cfg.session_ttl_minutes, db_path=sessions_db),
        manifest=manifest,
        knowledge=knowledge,
        mailbox=mailbox,
        embedder=try_create_embedder(),
        profile_jobs=(
            ProfileExtractor(knowledge, llm_client, cfg.llm_aux_slot) if knowledge is not None else None
        ),
        loki_limiter=RateLimiter(cfg.loki_rate_limit, cfg.loki_rate_window_s),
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
        "cache": state.cache_status(),
        "uptime_s": int(time.time() - state.started_at),
    }


@app.get("/v1/missing")
async def list_missing(request: Request, limit: int = 50) -> JSONResponse:
    """Trous de connaissances (commande /bkmissing) — réservé aux admins côté Lua."""
    state: AppState = request.app.state.bot
    if state.knowledge is None:
        return JSONResponse(status_code=503, content={"status": "error", "detail": "base indisponible"})
    items = state.knowledge.list_missing(limit=max(1, min(limit, 200)))
    return JSONResponse(
        content={
            "status": "ok",
            "missing": [
                {
                    "id": item.id,
                    "question": item.question,
                    "reason": item.reason,
                    "count": item.count,
                    "first_seen": item.first_seen,
                    "last_seen": item.last_seen,
                }
                for item in items
            ],
        }
    )


@app.post("/v1/knowledge")
async def add_knowledge(request: Request) -> JSONResponse:
    """Ajoute une connaissance au vol (/bkremember) : texte ou URL à compiler."""
    state: AppState = request.app.state.bot
    if state.knowledge is None:
        return JSONResponse(status_code=503, content={"status": "error", "detail": "base indisponible"})
    body = await request.body()
    if len(body) > MAX_BODY_BYTES * 4:
        return JSONResponse(status_code=400, content={"status": "error", "detail": "corps trop volumineux"})
    try:
        payload = json.loads(body)
    except ValueError:
        return JSONResponse(status_code=400, content={"status": "error", "detail": "JSON invalide"})
    if not isinstance(payload, dict):
        return JSONResponse(status_code=400, content={"status": "error", "detail": "JSON invalide"})
    author = sessions.sanitize_player_name(payload.get("author", ""))
    text = payload.get("text")
    url = payload.get("url")
    if isinstance(url, str) and url.strip():
        result = state.knowledge.add_url(url.strip(), author)
        if result is None:
            return JSONResponse(
                status_code=400,
                content={"status": "error", "detail": "URL illisible ou injoignable"},
            )
        return JSONResponse(content={"status": "ok", "compiled": result})
    if isinstance(text, str) and text.strip():
        item_id = state.knowledge.add_text(text, author)
        if item_id is None:
            return JSONResponse(status_code=400, content={"status": "error", "detail": "texte vide"})
        return JSONResponse(content={"status": "ok", "id": item_id, "chars": len(text)})
    return JSONResponse(status_code=400, content={"status": "error", "detail": "texte ou url requis"})


@app.post("/v1/messages/claim")
async def claim_messages(request: Request) -> JSONResponse:
    """Livraison à la connexion : récupère ET supprime les messages du joueur."""
    state: AppState = request.app.state.bot
    if state.mailbox is None:
        return JSONResponse(status_code=503, content={"status": "error", "detail": "boîte indisponible"})
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        return JSONResponse(status_code=400, content={"status": "error", "detail": "corps trop volumineux"})
    try:
        payload = json.loads(body)
    except ValueError:
        return JSONResponse(status_code=400, content={"status": "error", "detail": "JSON invalide"})
    player = payload.get("player") if isinstance(payload, dict) else None
    if not isinstance(player, str):
        return JSONResponse(status_code=400, content={"status": "error", "detail": "player requis"})
    pending = state.mailbox.claim(player)
    return JSONResponse(content={"status": "ok", "player": player, "messages": pending})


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


@app.post("/v1/profile/purge")
async def profile_purge(request: Request) -> JSONResponse:
    """Commande d'oubli : purge immédiate du profil positif d'un joueur."""
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        return JSONResponse(status_code=400, content={"status": "error", "detail": "corps trop volumineux"})
    try:
        payload = json.loads(body)
    except ValueError:
        return JSONResponse(status_code=400, content={"status": "error", "detail": "JSON invalide"})
    player = payload.get("player") if isinstance(payload, dict) else None
    if not isinstance(player, str) or not PLAYER_NAME_RE.match(player):
        return JSONResponse(status_code=400, content={"status": "error", "detail": "player invalide"})
    state: AppState = request.app.state.bot
    if state.knowledge is None:
        return JSONResponse(status_code=503, content={"status": "error", "detail": "base indisponible"})
    if state.profile_jobs is not None:
        state.profile_jobs.cancel(player)  # un job en attente ne doit pas revivifier le profil
    purged = state.knowledge.purge_profile(player)
    log.info("purge profil joueur=%s éléments=%s", player, purged)
    return JSONResponse(content={"status": "ok", "player": player, "purged": purged})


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

    # Anti-usurpation : deux structures DISTINCTES, validées côté service. Le speaker
    # authentifié est la seule identité (et le seul porteur de is_bkadmin) ; jamais
    # inféré du pseudo ni du texte.
    presence = players.parse_presence(
        payload.get("authenticated_speaker"),
        payload.get("online_players_snapshot"),
        player_name,
    )
    if presence is None:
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
        code, response = await _handle_chat(
            state, session, request_id, player_name, query, detail,
            room_messages=_sanitize_room_messages(payload.get("room_messages")),
            presence=presence,
            session_id=session_id,
        )
    finally:
        session.lock.release()
    return JSONResponse(status_code=code, content=response)


async def _handle_chat(
    state: AppState, session: Session, request_id: str, player_name: str, query: str, detail: bool,
    room_messages: list[str] | None = None,
    presence: players.Presence | None = None,
    session_id: str = "",
) -> tuple[int, dict]:
    cfg = state.cfg
    max_tokens = cfg.llm_detail_max_tokens if detail else cfg.llm_max_tokens
    max_len = 2000 if detail else 1000
    started = time.time()
    speaker = presence.speaker if presence is not None else None
    is_bkadmin = bool(speaker and speaker.is_bkadmin)
    turn_id = request_id or uuid.uuid4().hex[:12]
    turn_date = tools.current_date_iso(cfg.tz_name)

    # 0) Évolution : réaction du joueur sur la réponse précédente (« faux » → trou)
    if state.knowledge is not None and session.turns:
        previous_question = prompting.turn_question(session.turns[-1])
        verdict = state.knowledge.note_feedback(previous_question, query)
        if verdict == "negative":
            log.info("retour joueur négatif → missing_knowledge: %r", previous_question[:80])

    # 1) Expansion de requête (synonymie) — slot auxiliaire : ne doit pas écraser le
    #    cache de préfixe de la conversation (voir arbitrage cache KV).
    query_expanded = query
    if cfg.query_expansion:
        try:
            expansion, _ = await state.llm.chat(
                prompting.build_expansion_messages(query), max_tokens=60, slot=cfg.llm_aux_slot
            )
            query_expanded = prompting.merge_expansion(query, expansion)
            state.metrics["expansions"] += 1
        except LlmError as exc:
            log.info("expansion indisponible, requête brute (%s)", exc)

    # 2) Recherche élargie (BM25 + vecteurs) dans un pool de candidats
    final_k = cfg.rag_k * (2 if detail else 1)
    # Recherche stricte (mots de la question seule) : son échec = trou de connaissance
    # certain, quelle que soit la formulation de la réponse.
    strict_hits = state.index.search(query, k=1)
    pool = state.index.search(query_expanded, k=max(final_k * 3, 24), embedder=state.embedder)

    # 3) Ré-ordonnancement par le modèle (slot auxiliaire), puis coupe au budget
    if cfg.rerank and len(pool) > final_k:
        try:
            verdict, _ = await state.llm.chat(
                prompting.build_rerank_messages(query, pool), max_tokens=40, slot=cfg.llm_aux_slot
            )
            pool = prompting.apply_rerank(prompting.parse_rerank(verdict, len(pool)), pool)
            state.metrics["reranks"] += 1
        except LlmError as exc:
            log.info("rerank indisponible, ordre BM25 conservé (%s)", exc)
    hits = pool[:final_k]

    # 3bis) Connaissances ajoutées au vol (/bkremember) : toujours prioritaires
    knowledge_hit_count = 0
    if state.knowledge is not None:
        for item in state.knowledge.search(query, k=2):
            knowledge_hit_count += 1
            hits = [
                Hit(
                    source=f"connaissance (ajoutée par {item['author']} — {item['source']})",
                    title=item["title"],
                    section="",
                    score=1.0,
                    text=item["text"],
                )
            ] + hits

    if not hits:
        # Boucle de rétroaction : les questions sans extrait révèlent les trous du corpus.
        log.warning("aucun extrait documentaire pour: %r (joueur=%s)", query, player_name)
        if state.knowledge is not None:
            state.knowledge.register_missing(query, "aucun extrait documentaire")

    # 4) Le tour = enveloppe user figée (joueurs en ligne, profil positif, date,
    #    sources, ambiance du salon, question)
    profile_items: list[str] = []
    if state.knowledge is not None and presence is not None:
        selected = select_relevant_items(
            state.knowledge.list_profile_items(presence.speaker.name), query, limit=5
        )
        profile_items = [item["texte"] for item in selected]
    turn = prompting.build_turn_messages(
        player_name, tools.current_time_text(cfg.tz_name), hits, query,
        detail=detail, room_messages=room_messages,
        presence=presence, profile_items=profile_items,
    )
    prompt_messages = session.assemble(state.persona, turn)

    action: dict | None = None
    try:
        content, usage = await state.llm.chat(
            prompt_messages, max_tokens=max_tokens, slot=cfg.llm_main_slot
        )
        tool_call = tools.parse_tool_call(content)
        if tool_call and tool_call["name"] in tools.ACTION_TOOLS:
            # Action de zone : JAMAIS exécutée côté service → champ `actions`
            # (uuid côté service, max 1). Le jeu exécute et annonce le résultat.
            action = tools.build_action(tool_call)
            turn.append({"role": "assistant", "content": content})
            turn.append(prompting.build_action_followup(tool_call["name"], action))
            prompt_messages = session.assemble(state.persona, turn)
            try:
                content, usage = await state.llm.chat(
                    prompt_messages, max_tokens=max_tokens, slot=cfg.llm_main_slot
                )
                reply = formatting.clean_reply(content, max_len=max_len)
            except (LlmBusy, LlmError):
                reply = messages.ACTION_PENDING
            if formatting.promises_action_success(reply):
                # Filet de sécurité : jamais d'annonce de succès pour une action area.
                reply = messages.ACTION_PENDING
        elif tool_call:
            # Outils exécutés côté service (morts, logs du jeu, messages) —
            # portée privacy des logs figée dans loki.py : jeu UMM uniquement,
            # lignes nominatives, CHAT toujours exclus, IP masquées hors admin.
            # Tour d'outil append-only : réponse brute, résultat, relance, réponse finale.
            ctx = tools.ToolContext(
                player=player_name,
                is_bkadmin=is_bkadmin,
                is_public_session=session_id.endswith(":public"),
                limiter=state.loki_limiter,
            )
            tool_output = await tools.exec_tool(tool_call["name"], tool_call["args"], cfg, player_name, ctx=ctx)
            turn.append({"role": "assistant", "content": content})
            turn.append(prompting.build_tool_followup(tool_call["name"], tool_output))
            prompt_messages = session.assemble(state.persona, turn)
            content, usage = await state.llm.chat(
                prompt_messages, max_tokens=max_tokens, slot=cfg.llm_main_slot
            )
            reply = formatting.clean_reply(content, max_len=max_len)
        else:
            reply = formatting.clean_reply(content, max_len=max_len)
    except tools.ToolUnavailable as exc:
        log.warning("outil indisponible (%s) : %s", request_id, exc)
        reply = messages.FALLBACK_TOOL_UNAVAILABLE
        turn.append({"role": "assistant", "content": reply})
        if not sessions.is_greeting(query):
            session.commit_turn(turn)
            state.store.commit(session)
        _schedule_compaction(state, session)
        return 200, {
            "request_id": request_id,
            "result": reply,
            "status": "degraded",
            "session_reset": _take_reset_flag(session),
            "actions": [],
            "meta": {"retrieval": "hit" if hits else "miss", "source_count": len(hits)},
        }
    except LlmBusy as exc:
        log.warning("LLM saturé (%s) : %s", request_id, exc)
        return 429, _fallback(request_id, result=messages.FALLBACK_BUSY)
    except LlmError as exc:
        # Panne LLM : le tour en cours est perdu, les tours déjà gravés survivent.
        log.error("LLM indisponible (%s) : %s", request_id, exc)
        return 200, _fallback(request_id)

    turn.append({"role": "assistant", "content": reply})
    if not sessions.is_greeting(query):
        session.commit_turn(turn)
        state.store.commit(session)
    # Profils positifs : extraction APRÈS la réponse, en tâche de fond (zéro latence
    # de chat), UN SEUL job en attente par joueur, depuis le SEUL message du speaker
    # authentifié (jamais les autres joueurs, jamais les journaux).
    if state.profile_jobs is not None and presence is not None and not sessions.is_greeting(query):
        state.profile_jobs.schedule(presence.speaker.name, query, turn_id, turn_date)
    # Évolution : « je ne sais pas » ou question strictement sans documentation
    # = trou de connaissance auto-détecté (salutations et connaissances déjà
    # enseignées via /bkremember exceptées).
    if state.knowledge is not None and not sessions.is_greeting(query):
        no_doc_support = not strict_hits and knowledge_hit_count == 0
        if no_doc_support or not hits or knowledge_is_unsatisfactory(reply):
            reason = (
                "aucune documentation correspondante"
                if no_doc_support
                else ("aucun extrait documentaire" if not hits else "réponse insatisfaisante (je ne sais pas)")
            )
            state.knowledge.register_missing(query, reason)
    _schedule_compaction(state, session)
    _record_turn(state, session, request_id, player_name, usage, time.time() - started, hits)
    status_text = "ok" if reply != messages.FALLBACK_EMPTY else "degraded"
    return 200, {
        "request_id": request_id,
        "result": reply,
        "status": status_text,
        "session_reset": _take_reset_flag(session),
        # Max 1 action par réponse ; jamais de champ requester/owner/pos1/pos2/recursive.
        "actions": [action] if action else [],
        "meta": {"retrieval": "hit" if hits else "miss", "source_count": len(hits)},
    }


def _take_reset_flag(session: Session) -> bool:
    reset = session.reset_happened
    session.reset_happened = False
    return reset


def _schedule_compaction(state: AppState, session: Session) -> None:
    """Compactage = ouverture d'une nouvelle epoch (miss de cache ponctuel assumé).

    Les 5 plus anciens tours fondent dans le résumé cumulatif ; les 5 récents
    restent inchangés (préfixe réutilisable). En cas d'échec du résumé, les vieux
    tours sont écartés quand même (mémoire partielle perdue, signalée au client).
    """
    if not session.needs_compaction() or session.session_id in state.compacting:
        return
    state.compacting.add(session.session_id)

    async def _run() -> None:
        try:
            async with session.lock:
                batch = session.turns[: sessions.COMPACT_BATCH]
                rest = session.turns[sessions.COMPACT_BATCH :]
                try:
                    content, _ = await state.llm.chat(
                        prompting.build_compaction_messages(
                            session.rolling_summary, prompting.format_turns_text(batch)
                        ),
                        max_tokens=200,
                        slot=state.cfg.llm_aux_slot,
                    )
                    summary = formatting.to_single_line(content, max_len=sessions.MAX_SUMMARY_CHARS)
                    if summary and summary != messages.FALLBACK_EMPTY:
                        session.rolling_summary = summary[: sessions.MAX_SUMMARY_CHARS]
                        state.metrics["compactions"] += 1
                    else:
                        session.reset_happened = True
                        state.metrics["compaction_failures"] += 1
                except LlmError:
                    session.reset_happened = True
                    state.metrics["compaction_failures"] += 1
                session.turns = rest
                session.epoch += 1
                state.store.commit(session)
        except Exception:  # noqa: BLE001 - la compaction ne casse jamais le chat
            log.exception("compactage échoué pour %s", session.session_id)
        finally:
            state.compacting.discard(session.session_id)

    asyncio.create_task(_run())


def _record_turn(
    state: AppState, session: Session, request_id: str, player_name: str,
    usage: dict, elapsed: float, hits,
) -> None:
    """Métriques cache/latence — jamais le texte des messages."""
    metrics = state.metrics
    metrics["turns"] += 1
    prompt_tokens = usage.get("prompt_tokens") or 0
    cached = usage.get("cached_tokens")
    metrics["prompt_tokens_total"] += prompt_tokens
    if cached is None:
        metrics["cache_metrics_missing"] += 1
    else:
        metrics["cached_tokens_total"] += cached
        if cached > 0:
            metrics["cache_hits"] += 1
    if usage.get("prompt_ms") is not None:
        metrics["prompt_eval_ms"] = (metrics["prompt_eval_ms"] + [round(float(usage["prompt_ms"]), 1)])[-200:]
    metrics["total_ms"] = (metrics["total_ms"] + [round(elapsed * 1000, 1)])[-200:]
    log.info(
        "chat id=%s session=%s epoch=%s tours=%s joueur=%s sources=%s slot=%s résumé=%s "
        "prompt=%s cached=%s prompt_ms=%s total=%.2fs",
        request_id or "-",
        __import__("hashlib").sha1(session.session_id.encode("utf-8")).hexdigest()[:8],
        session.epoch, len(session.turns), player_name, len(hits),
        state.cfg.llm_main_slot, bool(session.rolling_summary),
        prompt_tokens, cached, usage.get("prompt_ms"), elapsed,
    )


if __name__ == "__main__":
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run("app.main:app", host="0.0.0.0", port=load_config().port, workers=1)
