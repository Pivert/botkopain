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
    """Index FTS5 en lecture seule."""

    def __init__(self, db_path: str):
        self.db_path = str(db_path)
        self._db = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self.chunk_count = self._count("chunks")
        self.doc_count = self._count("docs")

    def _count(self, table: str) -> int:
        row = self._db.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
        return int(row["n"])

    def close(self) -> None:
        self._db.close()

    def search(self, query: str, k: int = 5, min_rel_score: float = 0.2, max_per_doc: int = 3) -> list[Hit]:
        """Top-k extraits : score relatif + garde-fou anti hors-sujet.

        Le garde-fou exige au moins 2 tokens de requête présents (1 seule pour une
        requête de 1-2 tokens) — un ratio proportionnel strict rejetait les requêtes
        en langage naturel dont la moitié des mots n'existe pas dans la doc.
        """
        base_tokens = base_query_tokens(query)
        tokens = query_tokens(query)
        if not tokens or k <= 0:
            return []
        match_expr = build_match_expression(tokens)
        rows = self._db.execute(
            """
            SELECT c.id AS id, d.path AS path, d.title AS title, c.section AS section,
                   d.keywords AS keywords, c.content AS content,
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
        if not rows:
            return []
        best = abs(float(rows[0]["score"])) or 1.0
        hits: list[Hit] = []
        per_doc: dict[str, int] = {}
        for row in rows:
            rel = abs(float(row["score"])) / best
            if rel < min_rel_score:
                break
            haystack = normalize(
                " ".join([row["title"] or "", row["section"] or "", row["keywords"] or "", row["content"] or ""])
            )
            if has_enough_matches(base_tokens, haystack):
                source = row["path"]
                if per_doc.get(source, 0) >= max_per_doc:
                    continue
                per_doc[source] = per_doc.get(source, 0) + 1
                hits.append(
                    Hit(
                        source=source,
                        title=row["title"] or "",
                        section=row["section"] or "",
                        score=round(rel, 3),
                        text=row["content"].strip(),
                    )
                )
                if len(hits) >= k:
                    break
        return hits


def count_matches(base_tokens: list[str], haystack: str) -> int:
    """Nombre de tokens de requête (alias compris) réellement présents dans le texte."""
    matched = 0
    for token in base_tokens:
        group = [token, *ALIASES.get(token, [])]
        for candidate in group:
            if re.search(rf"(?<![0-9a-z_]){re.escape(candidate)}(?![0-9a-z_])", haystack):
                matched += 1
                break
    return matched


def has_enough_matches(base_tokens: list[str], haystack: str) -> bool:
    """Garde-fou anti hors-sujet : ≥ 2 tokens présents, ou ≥ 1 s'il couvre ≥ ⅓ de la requête.

    Les requêtes du style « décris-moi le spawn en détail » n'ont qu'un mot-clé réel
    (le reste est du remplissage) ; à l'inverse, une requête dont presque tous les mots
    sont absents du corpus (« licornes violetnes dansent… la lune ») ne doit rien
    retourner sur le seul fait qu'un mot anodin y figure.
    """
    if not base_tokens:
        return False
    matched = count_matches(base_tokens, haystack)
    return matched >= 2 or matched * 3 >= len(base_tokens)
