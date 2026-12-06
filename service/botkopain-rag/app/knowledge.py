"""Évolution du bot : trous de connaissances détectés + connaissances ajoutées au vol.

Deux sources de signalement :
- le bot lui-même (aucun extrait, « je ne sais pas ») ;
- le joueur au tour suivant (« faux », « tu te trompes »… → la question précédente
  est enregistrée comme non satisfaite ; « merci, parfait » → la clôt).

Les connaissances ajoutées (`/bkremember`, texte ou URL compilée) sont indexées
FTS5 et remontées en tête des sources de jeu lors des recherches suivantes.
"""

from __future__ import annotations

import html
import logging
import re
import sqlite3
import time
import unicodedata
import urllib.request
from dataclasses import dataclass

log = logging.getLogger("botkopain-rag")

MAX_MISSING = 500
MAX_KNOWLEDGE_CHARS = 50000
MAX_FETCH_BYTES = 200_000
MAX_FETCH_TIMEOUT = 10

# Profils positifs (player_profiles) — cycle de vie DISTINCT des sessions.
PROFILE_MAX_PER_EXTRACTION = 3   # max 3 nouveaux éléments par extraction
PROFILE_MAX_PER_PLAYER = 30      # 20-30 éléments dédupliqués par joueur (plafond 30)
PROFILE_MAX_AGE_DAYS = 180       # rétention 180 jours glissants
PROFILE_ITEM_MAX_CHARS = 200

# Filtre déterministe « positif étayé » : on écarte tout trait sensible/diagnostic,
# secret, négatif ou spéculatif. Ce qui n'est pas explicitement exclu passe (le
# prompt d'extraction impose déjà le cadre positif). Le texte est apparié SANS
# diacritiques (é → e) : les motifs sont écrits sans accent.
_PROFILE_FORBIDDEN_RE = re.compile(
    r"\b("
    # sensible / diagnostic
    r"malade|maladie|cancer|diagnostic|diabet\w*|depress\w*|autis\w*|handicap\w*|allergie\w*|"
    r"sante|medecin|hopital|religio\w*|musulman\w*|catholique|juif|juive|athe\w*|"
    r"politiq\w*|vote|electio\w*|homosexuel\w*|bisexuel\w*|transgenre|sexe|sexuel\w*|genre|"
    r"nationalite|origine|ethnie|race|\bage\b|ans|ne en|anniversaire|adresse|telephone|portable|"
    # secrets
    r"mot de passe|password|passe[- ]?word|secret|clef|cle|token|jeton|"
    r"code|iban|carte bancaire|crypto|wallet|"
    # négatif
    r"deteste|hais|naime pas|aime pas|nul|nuls|pire|echoue|rate|colere|enerve|"
    r"triste|deprime|marre|plaint|conflit|dispute|"
    # spéculatif
    r"peut[- ]etre|sans doute|probablement|il parait|je crois|il semble|on dirait|"
    r"a mon avis|suppose"
    r")\b",
    re.IGNORECASE,
)
_PROFILE_SECRET_SHAPE_RE = re.compile(r"\d{3,}|\S+@\S+|\bhttps?://|\b\d{1,3}(?:\.\d{1,3}){3}\b")
_COMBINING_RE = re.compile(r"[\u0300-\u036f]")


def _fold(text: str) -> str:
    """Minuscules sans diacritiques (é → e) — appariement robuste du filtre."""
    folded = unicodedata.normalize("NFKD", text or "")
    return _COMBINING_RE.sub("", folded).lower()


def normalize_profile_text(text: str) -> str:
    return " ".join((text or "").lower().split())[:PROFILE_ITEM_MAX_CHARS]


def is_acceptable_profile_item(texte: str) -> bool:
    """Vrai si l'élément est du positif étayé, sans trait sensible/secret/négatif/spéculatif."""
    text = " ".join((texte or "").split())
    if len(text) < 8 or len(text) > PROFILE_ITEM_MAX_CHARS:
        return False
    if _PROFILE_FORBIDDEN_RE.search(_fold(text)):
        return False
    return not _PROFILE_SECRET_SHAPE_RE.search(text)

# Signalement par le joueur (au tour suivant) — déterministe et testable
_NEGATIVE_RE = re.compile(
    r"\b(faux|fausse|incorrect|incorrecte|n.importe quoi|pas du tout|tu te trompes|"
    r"c.est pas (ça|ca)|ça (ne )?marche pas|ca (ne )?marche pas|ne marche pas|"
    r"c.est raté|totalement faux|hors[- ]sujet|c.est n.imp)\b",
    re.IGNORECASE,
)
_POSITIVE_RE = re.compile(
    r"\b(merci|parfait|parfaite|exact|exacte|c.est (bon|juste)|ça marche|ca marche|"
    r"impeccable|nickel|juste ça|c.good)\b",
    re.IGNORECASE,
)

# « Je ne sais pas » du bot = trou de connaissance auto-détecté
_UNSATISFACTORY_RE = re.compile(
    r"(pas cette information|je ne sais pas|je l'ignore|ne peux pas t'aider|pas dans la documentation|"
    r"je ne (le )?trouve pas|je ne connais pas|aucune idée|je ne vois pas de|"
    r"n.existe pas|aucune trace|pas moyen|impossible (de|à) (trouver|dire))",
    re.IGNORECASE,
)


@dataclass
class MissingItem:
    id: int
    question: str
    reason: str
    count: int
    first_seen: float
    last_seen: float


def normalize_question(question: str) -> str:
    return " ".join((question or "").lower().split())[:300]


def strip_html(raw: str) -> tuple[str, str]:
    """(titre, texte) d'une page HTML — balises retirées, scripts/styles ignorés."""
    title = ""
    match = re.search(r"<title[^>]*>(.*?)</title>", raw, re.IGNORECASE | re.DOTALL)
    if match:
        title = " ".join(html.unescape(match.group(1)).split())
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    return title, " ".join(html.unescape(text).split())


def classify_feedback(message: str) -> str | None:
    """'negative' | 'positive' | None selon la réaction du joueur."""
    if _NEGATIVE_RE.search(message or ""):
        return "negative"
    if _POSITIVE_RE.search(message or ""):
        return "positive"
    return None


def is_unsatisfactory(reply: str) -> bool:
    """Vrai si la réponse du bot avoue un trou de connaissance (« je ne sais pas »)."""
    return bool(_UNSATISFACTORY_RE.search(reply or ""))


class KnowledgeStore:
    """SQLite : missing_knowledge (trous) + knowledge (ajouts au vol, FTS5)."""

    def __init__(self, db_path):
        self.persistence_errors = 0
        self._db = sqlite3.connect(str(db_path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA busy_timeout = 3000")
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS missing_knowledge(
                id INTEGER PRIMARY KEY,
                question TEXT NOT NULL,
                question_norm TEXT NOT NULL UNIQUE,
                reason TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 1,
                first_seen REAL NOT NULL,
                last_seen REAL NOT NULL,
                resolved INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS knowledge(
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                source TEXT NOT NULL,
                author TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
                content, title, source,
                tokenize="unicode61 remove_diacritics 2"
            );
            CREATE TABLE IF NOT EXISTS player_profiles(
                id INTEGER PRIMARY KEY,
                player TEXT NOT NULL,
                text TEXT NOT NULL,
                text_norm TEXT NOT NULL,
                turn_id TEXT NOT NULL,
                item_date TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS player_profiles_dedup
                ON player_profiles(player, text_norm);
            CREATE INDEX IF NOT EXISTS player_profiles_player
                ON player_profiles(player, created_at);
            """
        )
        self._db.commit()

    # -- Trous de connaissances --
    def register_missing(self, question: str, reason: str) -> None:
        norm = normalize_question(question)
        if not norm:
            return
        now = time.time()
        try:
            self._db.execute(
                """
                INSERT INTO missing_knowledge(question, question_norm, reason, count, first_seen, last_seen)
                VALUES (?, ?, ?, 1, ?, ?)
                ON CONFLICT(question_norm) DO UPDATE SET
                    count = count + 1, last_seen = ?, resolved = 0
                """,
                (question[:500], norm, reason, now, now, now),
            )
            self._db.commit()
        except sqlite3.Error as exc:
            self.persistence_errors += 1
            log.warning("échec d'enregistrement missing_knowledge : %s", exc)

    def list_missing(self, limit: int = 50, include_resolved: bool = False) -> list[MissingItem]:
        sql = "SELECT * FROM missing_knowledge"
        if not include_resolved:
            sql += " WHERE resolved = 0"
        sql += " ORDER BY last_seen DESC LIMIT ?"
        rows = self._db.execute(sql, (limit,)).fetchall()
        return [
            MissingItem(
                id=r["id"], question=r["question"], reason=r["reason"],
                count=r["count"], first_seen=r["first_seen"], last_seen=r["last_seen"],
            )
            for r in rows
        ]

    def note_feedback(self, previous_question: str, user_message: str) -> str | None:
        """Réaction du joueur sur la réponse précédente → signalement/clôture."""
        verdict = classify_feedback(user_message)
        if verdict == "negative" and previous_question:
            self.register_missing(previous_question, "signalée insatisfaisante par le joueur")
            return "negative"
        return verdict

    # -- Connaissances ajoutées au vol --
    def add_text(self, text: str, author: str, title: str = "", source: str = "saisie directe") -> int | None:
        text = (text or "").strip()[:MAX_KNOWLEDGE_CHARS]
        if not text:
            return None
        title = (title or text[:60]).strip()
        try:
            cursor = self._db.execute(
                "INSERT INTO knowledge(title, source, author, content, created_at) VALUES (?, ?, ?, ?, ?)",
                (title, source, author, text, time.time()),
            )
            self._db.execute(
                "INSERT INTO knowledge_fts(rowid, content, title, source) VALUES (?, ?, ?, ?)",
                (cursor.lastrowid, text, title, source),
            )
            self._db.commit()
            return cursor.lastrowid
        except sqlite3.Error as exc:
            self.persistence_errors += 1
            log.warning("échec d'ajout de connaissance : %s", exc)
            return None

    def add_url(self, url: str, author: str) -> dict | None:
        """Compile une page externe en connaissance (titre + texte dépouillé)."""
        if not re.match(r"^https?://[^\s]+$", url or ""):
            return None
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "botkopain-rag/1.0"})
            with urllib.request.urlopen(request, timeout=MAX_FETCH_TIMEOUT) as response:  # noqa: S310
                raw = response.read(MAX_FETCH_BYTES).decode("utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001 - URL invalide/injoignable
            log.warning("compilation d'URL impossible (%s) : %s", url, exc)
            return None
        title, text = strip_html(raw)
        if not text:
            return None
        item_id = self.add_text(text, author, title=title or url, source=url)
        return {"id": item_id, "title": title or url, "source": url, "chars": len(text)}

    def search(self, query: str, k: int = 2) -> list[dict]:
        """Extraits de connaissances ajoutées au vol (rejoignent les sources de jeu)."""
        from .rag import base_query_tokens, build_match_expression

        tokens = base_query_tokens(query)
        if not tokens:
            return []
        try:
            rows = self._db.execute(
                """
                SELECT k.id AS id, k.title AS title, k.source AS source, k.author AS author,
                       k.content AS content, bm25(knowledge_fts, 1.0, 3.0, 1.5) AS score
                FROM knowledge_fts JOIN knowledge k ON k.id = knowledge_fts.rowid
                WHERE knowledge_fts MATCH ?
                ORDER BY score LIMIT ?
                """,
                (build_match_expression(tokens), k),
            ).fetchall()
        except sqlite3.Error:
            return []
        return [
            {
                "id": r["id"],
                "title": r["title"],
                "source": r["source"],
                "author": r["author"],
                "text": r["content"][:2000],
            }
            for r in rows
        ]

    def stats(self) -> dict:
        missing = self._db.execute(
            "SELECT COUNT(*) AS n FROM missing_knowledge WHERE resolved = 0"
        ).fetchone()["n"]
        knowledge = self._db.execute("SELECT COUNT(*) AS n FROM knowledge").fetchone()["n"]
        profiles = self._db.execute("SELECT COUNT(*) AS n FROM player_profiles").fetchone()["n"]
        return {
            "missing_open": missing,
            "knowledge_items": knowledge,
            "profile_items": profiles,
            "persistence_errors": self.persistence_errors,
        }

    # -- Profils positifs des joueurs (player_profiles) --
    def add_profile_items(self, player: str, items, turn_id: str, item_date: str, now: float | None = None) -> int:
        """Grave jusqu'à 3 éléments positifs par extraction ; plafond 30 par joueur.

        Chaque item est {texte, preuve_turn_id, date} ; le filtre « positif étayé »
        s'applique AU STOCKAGE (dernière barrière avant la mémoire). Les éléments
        sont dédupliqués (player, texte normalisé) et le joueur reste sous
        PROFILE_MAX_PER_PLAYER en écartant les plus anciens.
        """
        player = (player or "").strip()
        if not player:
            return 0
        added = 0
        now = time.time() if now is None else now
        try:
            for item in list(items or [])[:PROFILE_MAX_PER_EXTRACTION]:
                texte = " ".join(str(item.get("texte", "")).split())[:PROFILE_ITEM_MAX_CHARS] if isinstance(item, dict) else ""
                if not is_acceptable_profile_item(texte):
                    continue
                norm = normalize_profile_text(texte)
                cursor = self._db.execute(
                    """
                    INSERT OR IGNORE INTO player_profiles(player, text, text_norm, turn_id, item_date, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (player, texte, norm, str(turn_id or ""), str(item_date or ""), now),
                )
                added += cursor.rowcount
            self._trim_profile(player)
            self._db.commit()
        except sqlite3.Error as exc:
            self.persistence_errors += 1
            log.warning("échec d'ajout de profil : %s", exc)
            return 0
        return added

    def _trim_profile(self, player: str) -> None:
        """Plafond 20-30 éléments par joueur : écarte les plus anciens au-delà de 30."""
        self._db.execute(
            """
            DELETE FROM player_profiles WHERE player = ? AND id NOT IN (
                SELECT id FROM player_profiles WHERE player = ?
                ORDER BY created_at DESC, id DESC LIMIT ?
            )
            """,
            (player, player, PROFILE_MAX_PER_PLAYER),
        )

    def list_profile_items(self, player: str) -> list[dict]:
        """Éléments {texte, preuve_turn_id, date} du joueur (les plus récents d'abord)."""
        rows = self._db.execute(
            """
            SELECT text, turn_id, item_date, created_at FROM player_profiles
            WHERE player = ? ORDER BY created_at DESC, id DESC LIMIT ?
            """,
            ((player or "").strip(), PROFILE_MAX_PER_PLAYER),
        ).fetchall()
        return [
            {"texte": r["text"], "preuve_turn_id": r["turn_id"], "date": r["item_date"], "created_at": r["created_at"]}
            for r in rows
        ]

    def profile_count(self, player: str) -> int:
        row = self._db.execute(
            "SELECT COUNT(*) AS n FROM player_profiles WHERE player = ?", ((player or "").strip(),)
        ).fetchone()
        return int(row["n"])

    def purge_profile(self, player: str) -> int:
        """Commande d'oubli : purge immédiate et totale du profil d'un joueur."""
        player = (player or "").strip()
        if not player:
            return 0
        try:
            cursor = self._db.execute("DELETE FROM player_profiles WHERE player = ?", (player,))
            self._db.commit()
            return cursor.rowcount
        except sqlite3.Error as exc:
            self.persistence_errors += 1
            log.warning("échec de purge de profil : %s", exc)
            return 0

    def sweep_profiles(self, now: float | None = None) -> int:
        """Rétention 180 jours glissants : écarte les éléments plus vieux que la fenêtre."""
        now = time.time() if now is None else now
        cutoff = now - PROFILE_MAX_AGE_DAYS * 86400.0
        try:
            cursor = self._db.execute("DELETE FROM player_profiles WHERE created_at < ?", (cutoff,))
            self._db.commit()
            return cursor.rowcount
        except sqlite3.Error as exc:
            self.persistence_errors += 1
            log.warning("échec de purge par ancienneté : %s", exc)
            return 0
