"""Recherche documentaire FTS5/BM25 (SQLite) — aucune dépendance externe."""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from dataclasses import dataclass

SCHEMA_VERSION = 1

# Mots-outils français retirés de la requête (liste explicite : "os" ou "tp" restent).
STOPWORDS = {
    "a", "ai", "aie", "ai-je", "au", "aux", "avec", "c", "ce", "ces", "cet", "cette",
    "cela", "celle", "celles", "celui", "ceux", "ceci", "chaque", "comme", "comment",
    "d", "dans", "de", "des", "depuis", "donc", "du", "elle", "elles", "en", "entre",
    "est", "et", "eu", "il", "ils", "j", "je", "l", "la", "le", "les", "leur", "lui",
    "m", "ma", "mais", "me", "mes", "moi", "mon", "n", "ne", "nos", "notre", "nous",
    "on", "ou", "par", "pas", "peut", "peux", "peuvent", "plus", "plusieurs", "pour",
    "pourquoi", "qu", "que", "quel", "quelle", "quelles", "quels", "qui", "quoi",
    "s", "sa", "sans", "se", "si", "son", "sont", "sur", "t", "ta", "te", "tes",
    "toi", "ton", "tous", "tout", "toute", "tu", "un", "une", "vers", "vos", "votre",
    "vous", "y", "à", "ça", "étais", "ait", "été", "être", "suis", "sommes", "es",
    "avez", "ont", "faire", "fait", "fais", "chez", "très", "autre", "autres",
    "toujours", "encore", "même", "mêmes", "quand", "puis", "afin", "car",
    # Verbes d'instruction / remplissage au chat (« décris-moi … en détail »)
    "decris", "decrit", "decrire", "detail", "details", "description", "explique",
    "expliquer", "plait", "raconte", "raconter", "resume", "dis", "dire", "donne",
    "donner", "montre", "montrer", "veux", "voudrais", "merci", "bonne", "bon",
}

# Alias métier : termes joueur → termes réellement présents dans la documentation.
ALIASES = {
    "os": ["bones", "mort", "deces"],
    "mort": ["bones", "deces"],
    "morts": ["bones", "mort"],
    "mourir": ["mort", "bones"],
    "clamser": ["mort", "bones"],
    "deces": ["mort", "bones"],
    "bones": ["mort", "os"],
    "tp": ["teleport", "teleporteur"],
    "teleporteur": ["teleport", "travelnet"],
    "teleporter": ["teleport", "travelnet"],
    "protecteur": ["protector"],
    "proteger": ["protector", "protecteur"],
    "protection": ["protector", "protecteur"],
    "recette": ["craft", "fabriquer"],
    "fabriquer": ["craft", "recette"],
    "craft": ["recette", "fabriquer"],
    "construire": ["build", "craft"],
    "ascenseur": ["celevator", "elevator"],
    "energie": ["electricite", "techage", "power"],
    "electricite": ["energie", "techage", "power"],
    "mine": ["mining", "miner"],
    "miner": ["mining", "mine"],
    "coffre": ["chest", "stockage"],
    "panneau": ["signs", "sign"],
    "livre": ["book", "books"],
    "regle": ["reglement", "regles"],
    "regles": ["reglement", "regle"],
    "reglement": ["regles", "regle"],
    "ferme": ["farming", "farm"],
    "agriculture": ["farming", "farm"],
    "nourriture": ["farming", "food"],
    "animal": ["animalia", "mobs"],
    "animaux": ["animalia", "mobs"],
    "armure": ["armor", "armors"],
    "armures": ["armor", "armors"],
    "commande": ["command", "commands"],
    "commandes": ["command", "commands"],
    "train": ["trains", "techage"],
    "rail": ["rails", "train"],
    "maison": ["house", "build"],
    "outil": ["tools", "outil"],
    "argent": ["currency", "money", "economie"],
    "monnaie": ["currency", "money"],
    "economie": ["currency", "argent"],
    "boutique": ["shop", "smartshop"],
    "marchand": ["shop", "trade"],
    "echange": ["exchange", "shop"],
    "monstre": ["mobs", "monster"],
    "monstres": ["mobs", "monster"],
    "boss": ["bosses"],
    "potion": ["potions", "alchemy"],
    "fleur": ["flowers", "farming"],
    "fleurs": ["flowers", "farming"],
    # Combat / PvP : le joueur dit « se battre », la doc dit « tuer / arène »
    "battre": ["tuer", "pvp", "combat", "duel", "arene"],
    "combattre": ["tuer", "pvp", "combat", "duel"],
    "combat": ["pvp", "tuer", "arene", "duel"],
    "pvp": ["combat", "tuer", "arene", "duel"],
    "duel": ["combat", "pvp", "arene"],
    "tuer": ["pvp", "combat", "mort"],
    "arene": ["pvp", "combat", "duel"],
}

_TOKEN_RE = re.compile(r"[0-9a-z_]+", re.UNICODE)


def normalize(text: str) -> str:
    """Minuscules + suppression des diacritiques (é → e)."""
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in text if not unicodedata.combining(ch)).lower()


def tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(normalize(text))


def query_tokens(query: str, max_tokens: int = 16) -> list[str]:
    """Tokens de requête : sans mots-outils, enrichis par les alias métier."""
    base = base_query_tokens(query, max_tokens=max_tokens)
    expanded: list[str] = []
    seen: set[str] = set()
    for token in base:
        for candidate in [token, *ALIASES.get(token, [])]:
            if candidate not in seen:
                seen.add(candidate)
                expanded.append(candidate)
    return expanded[: max_tokens + 12]


def base_query_tokens(query: str, max_tokens: int = 16) -> list[str]:
    """Tokens significatifs de la requête, sans expansion d'alias."""
    base = [t for t in tokenize(query) if t not in STOPWORDS and len(t) >= 2]
    if not base:
        base = [t for t in tokenize(query) if len(t) >= 2]
    return base[:max_tokens]


def build_match_expression(tokens: list[str]) -> str:
    """Expression MATCH sûre : chaque token entre guillemets, combinés en OU."""
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in tokens)


@dataclass(frozen=True)
class Hit:
    source: str
    title: str
    section: str
    score: float  # 0..1 (relatif au meilleur résultat)
    text: str


class RagIndex:
    """Index FTS5 en lecture seule (+ table de vecteurs si elle existe)."""

    VEC_TABLE = "chunk_vec"
    EMBED_MAX_DISTANCE = 0.5  # distance cosinus au-delà : hors sujet supposé

    def __init__(self, db_path: str):
        self.db_path = str(db_path)
        self._db = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._vectors_loaded = self._load_vec_extension()
        self._has_vectors = self._vectors_loaded and self._count_table(self.VEC_TABLE) is not None
        self.chunk_count = self._count("chunks")
        self.doc_count = self._count("docs")

    def _load_vec_extension(self) -> bool:
        """Charge sqlite-vec (vec0) ; sans elle, les tables de vecteurs sont inutilisables."""
        try:
            import sqlite_vec

            self._db.enable_load_extension(True)
            self._db.load_extension(sqlite_vec.loadable_path())
            self._db.enable_load_extension(False)
            return True
        except Exception:  # noqa: BLE001 - repli lexical si l'extension est absente
            return False

    def _count(self, table: str) -> int:
        row = self._db.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
        return int(row["n"])

    def _count_table(self, table: str) -> int | None:
        try:
            row = self._db.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
            return int(row["n"])
        except sqlite3.Error:
            return None

    def close(self) -> None:
        self._db.close()

    def search(
        self,
        query: str,
        k: int = 5,
        min_rel_score: float = 0.15,
        max_per_doc: int = 3,
        embedder=None,
        window: bool = True,
    ) -> list[Hit]:
        """Top-k extraits : BM25 (+ vecteurs si disponibles) filtrés puis triés par preuve.

        Tri : (tokens d'origine ×2 + termes d'alias + bonus PRIORITY) décroissant, puis
        score BM25 ; les candidats sémantiques (vecteurs) sont fusionnés en RRF. Chaque
        extrait retenu est « fenêtré » avec un aperçu de ses voisins directs.
        """
        base_tokens = base_query_tokens(query)
        tokens = query_tokens(query)
        if not tokens or k <= 0:
            return []
        match_expr = build_match_expression(tokens)
        rows = self._db.execute(
            """
            SELECT c.id AS id, c.doc_id AS doc_id, c.idx AS idx,
                   d.path AS path, d.title AS title, c.section AS section,
                   d.keywords AS keywords, d.priority AS priority, c.content AS content,
                   bm25(chunks_fts, 1.0, 3.0, 2.0, 1.5, 2.5) AS score
            FROM chunks_fts
            JOIN chunks c ON c.id = chunks_fts.rowid
            JOIN docs d ON d.id = c.doc_id
            WHERE chunks_fts MATCH ?
            ORDER BY score
            LIMIT 80
            """,
            (match_expr,),
        ).fetchall()
        best = abs(float(rows[0]["score"])) or 1.0 if rows else 1.0

        # --- Candidats lexicaux : garde-fou anti hors-sujet puis score de preuve ---
        candidates: dict[int, dict] = {}
        for row in rows:
            rel = abs(float(row["score"])) / best
            if rel < min_rel_score:
                break
            haystack = normalize(
                " ".join([row["title"] or "", row["section"] or "", row["keywords"] or "", row["content"] or ""])
            )
            if not has_enough_matches(base_tokens, haystack):
                continue
            orig, _covered, alias_terms = match_counts(base_tokens, haystack)
            priority = int(row["priority"] or 0)
            candidates[row["id"]] = {
                "id": row["id"],
                "doc_id": row["doc_id"],
                "idx": row["idx"],
                "hit": Hit(
                    source=row["path"],
                    title=row["title"] or "",
                    section=row["section"] or "",
                    score=round(rel, 3),
                    text=row["content"].strip(),
                ),
                "evidence": orig * 2 + alias_terms,
                # PRIORITY (métadonnée du corpus) : simple départage d'égalité, jamais additif
                "rel": rel + 0.02 * min(priority, 5),
                "rank": 0,
            }
        ordered = sorted(candidates.values(), key=lambda c: (c["evidence"], c["rel"]), reverse=True)
        for rank, cand in enumerate(ordered):
            cand["rank"] = rank

        # --- Candidats sémantiques (paraphrases) fusionnés en RRF ---
        for rank, cand in enumerate(self._vector_candidates(query, embedder)):
            existing = candidates.get(cand["id"])
            if existing is None:
                cand["rank"] = rank
                candidates[cand["id"]] = cand
            else:
                existing["rank"] = min(existing["rank"], rank)

        if not candidates:
            return []
        rrf = sorted(
            candidates.values(),
            key=lambda c: (1.0 / (60 + c["rank"]), c["evidence"], c["rel"]),
            reverse=True,
        )

        hits: list[Hit] = []
        per_doc: dict[str, int] = {}
        picked: list[dict] = []
        for cand in rrf:
            source = cand["hit"].source
            if per_doc.get(source, 0) >= max_per_doc:
                continue
            per_doc[source] = per_doc.get(source, 0) + 1
            picked.append(cand)
            if len(picked) >= k:
                break

        for cand in picked:
            text = cand["hit"].text
            if window:
                text = self._windowed_text(cand["doc_id"], cand["idx"], text)
            hits.append(
                Hit(
                    source=cand["hit"].source,
                    title=cand["hit"].title,
                    section=cand["hit"].section,
                    score=cand["hit"].score,
                    text=text,
                )
            )
        return hits

    def _vector_candidates(self, query: str, embedder) -> list[dict]:
        """Meilleurs voisins sémantiques (distance cosinus bornée) ; [] si indisponible."""
        if embedder is None or not self._has_vectors:
            return []
        try:
            vector = embedder.embed_query(query)
            rows = self._db.execute(
                f"SELECT rowid, vec_distance_cosine(embedding, ?) AS distance "
                f"FROM {self.VEC_TABLE} WHERE embedding MATCH ? AND k = 25",
                (self._serialize_vector(vector), self._serialize_vector(vector)),
            ).fetchall()
        except Exception:  # noqa: BLE001 - repli lexical si l'extension/comportement diffère
            return []
        out: list[dict] = []
        for row in rows:
            distance = float(row["distance"])
            if distance > self.EMBED_MAX_DISTANCE:
                continue
            detail = self._db.execute(
                """
                SELECT c.id AS id, c.doc_id AS doc_id, c.idx AS idx, d.path AS path,
                       d.title AS title, c.section AS section, d.priority AS priority,
                       c.content AS content
                FROM chunks c JOIN docs d ON d.id = c.doc_id WHERE c.id = ?
                """,
                (row["rowid"],),
            ).fetchone()
            if detail is None:
                continue
            priority = int(detail["priority"] or 0)
            out.append(
                {
                    "id": detail["id"],
                    "doc_id": detail["doc_id"],
                    "idx": detail["idx"],
                    "hit": Hit(
                        source=detail["path"],
                        title=detail["title"] or "",
                        section=detail["section"] or "",
                        score=round(1.0 - distance, 3),
                        text=detail["content"].strip(),
                    ),
                    "evidence": 2,  # un voisin sémantique vaut ~1 token d'origine
                    "rel": 1.0 - distance + 0.02 * min(priority, 5),
                    "rank": 0,
                }
            )
        return out

    @staticmethod
    def _serialize_vector(vector: list[float]):
        try:
            import sqlite_vec

            return sqlite_vec.serialize_float32(vector)
        except Exception:  # noqa: BLE001
            import json

            return json.dumps(vector)

    def _windowed_text(self, doc_id: int, idx: int, text: str) -> str:
        """Ajoute un aperçu des extraits voisins (le sens est souvent à côté)."""
        neighbors = self._db.execute(
            "SELECT idx, content FROM chunks WHERE doc_id = ? AND idx IN (?, ?) ORDER BY idx",
            (doc_id, idx - 1, idx + 1),
        ).fetchall()
        before = ""
        after = ""
        for row in neighbors:
            snippet = " ".join(row["content"].split())[:240]
            if row["idx"] < idx:
                before = "(…) " + snippet + " "
            elif row["idx"] > idx:
                after = " (…) " + snippet
        return (before + text + after).strip()


def match_counts(base_tokens: list[str], haystack: str) -> tuple[int, int, int]:
    """(tokens d'origine, tokens couverts, termes d'alias trouvés) dans le texte."""
    orig = 0
    covered = 0
    alias_terms = 0
    for token in base_tokens:
        if re.search(rf"(?<![0-9a-z_]){re.escape(token)}(?![0-9a-z_])", haystack):
            orig += 1
            covered += 1
            continue
        found = [
            candidate
            for candidate in ALIASES.get(token, [])
            if re.search(rf"(?<![0-9a-z_]){re.escape(candidate)}(?![0-9a-z_])", haystack)
        ]
        if found:
            covered += 1
            alias_terms += len(found)
    return orig, covered, alias_terms


def has_enough_matches(base_tokens: list[str], haystack: str) -> bool:
    """Garde-fou anti hors-sujet : ≥ 2 tokens couverts, ou ≥ la moitié de la requête.

    « décris-moi le spawn en détail » → 1 token sur 1 ✓ ; « peut-on se battre » →
    couvert par les alias (tuer + arène) ✓ ; « licornes violetnes dansent… la lune » →
    1 sur 4 ✗ (le mot anodin ne suffit pas).
    """
    if not base_tokens:
        return False
    _orig, covered, _alias_terms = match_counts(base_tokens, haystack)
    return covered >= 1 and (covered >= 2 or covered * 2 >= len(base_tokens))
