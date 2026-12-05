"""Construction de l'index RAG (SQLite FTS5) à partir du corpus doc_fr/.

Utilisable au build d'image (`python indexing/build_index.py <corpus> <db>`)
ou à la volée au démarrage du service (reconstruction : corpus ~177 fichiers).
"""

from __future__ import annotations

import hashlib
import html
import re
import sqlite3
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.rag import SCHEMA_VERSION  # noqa: E402

MAX_CHUNK_CHARS = 1200
TEXT_SUFFIXES = {".md", ".txt", ".xml", ".markdown", ".rst"}

_KEYWORDS_RE = re.compile(r"^KEYWORDS:\s*(.+)$", re.MULTILINE)
_PRIORITY_RE = re.compile(r"^PRIORITY:\s*(\d+)$", re.MULTILINE)
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")


@dataclass
class Doc:
    path: str          # chemin relatif dans le corpus (provenance affichée)
    title: str
    directory: str
    keywords: str
    priority: int | None
    content: str
    chunks: list[dict] = field(default_factory=list)


def _clean_text(text: str) -> str:
    return html.unescape(text or "").strip()


def _parse_headers(doc: Doc) -> None:
    match = _KEYWORDS_RE.search(doc.content)
    if match:
        doc.keywords = ", ".join(kw.strip() for kw in match.group(1).split(",") if kw.strip())
        doc.content = doc.content.replace(match.group(0), "").strip()
    match = _PRIORITY_RE.search(doc.content)
    if match:
        doc.priority = int(match.group(1))
        doc.content = doc.content.replace(match.group(0), "").strip()


def _split_sections(content: str) -> list[tuple[str, str]]:
    """Découpe en sections Markdown (titre de section conservé en métadonnée)."""
    sections: list[tuple[str, str]] = []
    current_title = ""
    buffer: list[str] = []
    for line in content.splitlines():
        heading = _HEADING_RE.match(line)
        if heading:
            if buffer and "".join(buffer).strip():
                sections.append((current_title, "\n".join(buffer).strip()))
            current_title = heading.group(2).strip()
            buffer = []
        else:
            buffer.append(line)
    if buffer and "".join(buffer).strip():
        sections.append((current_title, "\n".join(buffer).strip()))
    return sections or [("", content.strip())]


def _chunk_paragraphs(text: str) -> list[str]:
    """Regroupe les paragraphes jusqu'à MAX_CHUNK_CHARS ; coupe grosses phrases proprement."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks: list[str] = []
    current = ""
    for para in paragraphs:
        while len(para) > MAX_CHUNK_CHARS:
            if current:
                chunks.append(current)
                current = ""
            cut = para.rfind(". ", 0, MAX_CHUNK_CHARS)
            cut = cut + 1 if cut >= int(MAX_CHUNK_CHARS * 0.5) else para.rfind(" ", 0, MAX_CHUNK_CHARS)
            cut = cut if cut > 0 else MAX_CHUNK_CHARS
            chunks.append(para[:cut].strip())
            para = para[cut:].strip()
        if not para:
            continue
        if current and len(current) + len(para) + 2 > MAX_CHUNK_CHARS:
            chunks.append(current)
            current = para
        else:
            current = f"{current}\n\n{para}" if current else para
    if current:
        chunks.append(current)
    return chunks


def _iter_books(rel_path: str, raw: str) -> list[Doc]:
    """Fichiers de livres Luanti (books.xml) : un document par livre, provenance conservée."""
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return []
    docs: list[Doc] = []
    for book in root.iter("book"):
        title = (book.findtext("title") or "livre sans titre").strip()
        author = (book.findtext("author") or "inconnu").strip()
        text = _clean_text(book.findtext("text") or "")
        if not text:
            continue
        docs.append(
            Doc(
                path=f"{rel_path}#livre:{title}",
                title=f"Livre « {title} » (par {author})",
                directory=str(Path(rel_path).parent),
                keywords=f"livre book {title} {author}",
                priority=None,
                content=text,
            )
        )
    return docs


def iter_documents(corpus_dir: Path) -> list[Doc]:
    docs: list[Doc] = []
    for path in sorted(corpus_dir.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        rel_path = str(path.relative_to(corpus_dir.parent))
        raw = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix.lower() == ".xml" and "<book" in raw[:4000]:
            book_docs = _iter_books(rel_path, raw)
            docs.extend(book_docs)
            continue
        doc = Doc(
            path=rel_path,
            title=path.stem,
            directory=str(path.parent.relative_to(corpus_dir.parent)),
            keywords="",
            priority=None,
            content=_clean_text(raw),
        )
        _parse_headers(doc)
        if doc.content:
            docs.append(doc)
    return docs


def chunk_documents(docs: list[Doc]) -> int:
    total = 0
    for doc in docs:
        for section_title, section_text in _split_sections(doc.content):
            for idx, text in enumerate(_chunk_paragraphs(section_text)):
                doc.chunks.append({"section": section_title, "idx": idx, "content": text})
                total += 1
    return total


def corpus_fingerprint(corpus_dir: Path) -> tuple[str, int]:
    """Empreinte stable du corpus : hash SHA-256 du contenu trié + nombre de fichiers."""
    digest = hashlib.sha256()
    count = 0
    for path in sorted(corpus_dir.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        digest.update(str(path.relative_to(corpus_dir)).encode("utf-8"))
        digest.update(path.read_bytes())
        count += 1
    return digest.hexdigest(), count


def build_index(corpus_dir: Path, db_path: Path, manifest_path: Path | None = None) -> dict:
    """Construit la base SQLite FTS5 et son manifeste. Retourne le manifeste."""
    started = time.time()
    corpus_dir = Path(corpus_dir)
    docs = iter_documents(corpus_dir)
    chunk_total = chunk_documents(docs)
    fingerprint, file_count = corpus_fingerprint(corpus_dir)

    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    db = sqlite3.connect(str(db_path))
    try:
        db.executescript(
            """
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE docs(
                id INTEGER PRIMARY KEY, path TEXT, title TEXT, directory TEXT,
                keywords TEXT, priority INTEGER
            );
            CREATE TABLE chunks(
                id INTEGER PRIMARY KEY, doc_id INTEGER NOT NULL, section TEXT,
                idx INTEGER, content TEXT
            );
            CREATE VIRTUAL TABLE chunks_fts USING fts5(
                content, keywords, title, path, section,
                tokenize="unicode61 remove_diacritics 2"
            );
            """
        )
        chunk_rows: list[tuple[int, str]] = []
        for doc in docs:
            cursor = db.execute(
                "INSERT INTO docs(path, title, directory, keywords, priority) VALUES (?, ?, ?, ?, ?)",
                (doc.path, doc.title, doc.directory, doc.keywords, doc.priority),
            )
            doc_id = cursor.lastrowid
            for chunk in doc.chunks:
                cursor = db.execute(
                    "INSERT INTO chunks(doc_id, section, idx, content) VALUES (?, ?, ?, ?)",
                    (doc_id, chunk["section"], chunk["idx"], chunk["content"]),
                )
                db.execute(
                    "INSERT INTO chunks_fts(rowid, content, keywords, title, path, section) VALUES (?, ?, ?, ?, ?, ?)",
                    (cursor.lastrowid, chunk["content"], doc.keywords, doc.title, doc.path, chunk["section"]),
                )
                chunk_rows.append((cursor.lastrowid, chunk["content"]))
        db.execute("INSERT INTO meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        db.execute("INSERT INTO meta(key, value) VALUES ('corpus_sha256', ?)", (fingerprint,))

        # --- Vecteurs sémantiques (recherche hybride) : facultatif, jamais bloquant ---
        embeddings_label = "none"
        try:
            from app.embed import Embedder

            embedder = Embedder()
            import sqlite_vec

            db.enable_load_extension(True)
            db.load_extension(sqlite_vec.loadable_path())
            db.execute(
                f"CREATE VIRTUAL TABLE chunk_vec USING vec0(embedding float[{embedder.dim}])"
            )
            texts = [text for _cid, text in chunk_rows]
            for start in range(0, len(texts), 32):
                batch = texts[start : start + 32]
                for offset, vector in enumerate(embedder.embed_documents(batch)):
                    rowid = chunk_rows[start + offset][0]
                    db.execute(
                        "INSERT INTO chunk_vec(rowid, embedding) VALUES (?, ?)",
                        (rowid, sqlite_vec.serialize_float32(vector)),
                    )
            embeddings_label = f"{embedder.model_name}:{embedder.dim}"
            db.execute("INSERT INTO meta(key, value) VALUES ('embeddings', ?)", (embeddings_label,))
        except Exception as exc:  # noqa: BLE001 - lexical seul si FastEmbed indisponible
            print(f"[build_index] embeddings indisponibles ({exc}) — index lexical seul", file=sys.stderr)
        db.commit()
    finally:
        db.close()

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "generator": "indexing/build_index.py",
        "corpus_sha256": fingerprint,
        "files": file_count,
        "documents": len(docs),
        "chunks": chunk_total,
        "embeddings": locals().get("embeddings_label", "none"),
        "build_seconds": round(time.time() - started, 3),
    }
    manifest_path = Path(manifest_path) if manifest_path else db_path.parent / "manifest.json"
    manifest_path.write_text(
        __import__("json").dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def ensure_index(corpus_dir: Path, index_path: Path, mode: str = "auto") -> tuple[Path, dict | None]:
    """Index prêt à l'emploi ; reconstruit à la volée si besoin (mode auto|always|never).

    Retourne (chemin de la base effectivement utilisée, manifeste de construction ou None).
    Si le chemin demandé n'est pas inscriptible (rootfs lecture seule), repli sur /tmp.
    """
    mode = (mode or "auto").lower()
    manifest_path = Path(index_path).parent / "manifest.json"
    existing: dict | None = None
    if manifest_path.exists():
        try:
            import json

            existing = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = None

    needs_build = mode == "always" or not Path(index_path).exists()
    if mode == "auto" and not needs_build:
        try:
            fingerprint, _ = corpus_fingerprint(Path(corpus_dir))
            needs_build = not existing or existing.get("corpus_sha256") != fingerprint
        except OSError:
            needs_build = False
    if mode == "never":
        needs_build = False
    if not needs_build:
        return Path(index_path), None

    target = Path(index_path)
    if not _is_writable(target.parent):
        target = Path("/tmp") / f"botkopain-rag-{int(time.time())}" / "rag.sqlite"
    manifest = build_index(Path(corpus_dir), target)
    return target, manifest


def _is_writable(directory: Path) -> bool:
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / ".write-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("usage: build_index.py <corpus_dir> <db_path> [manifest_path]", file=sys.stderr)
        sys.exit(2)
    manifest = build_index(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]) if len(sys.argv) > 3 else None)
    print(manifest)
