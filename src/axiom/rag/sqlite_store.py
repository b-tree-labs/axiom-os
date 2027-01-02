# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""SQLite + FTS5 + sqlite-vec storage for RAG chunks.

Drop-in replacement for RAGStore when PostgreSQL is not available.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .chunker import Chunk
from .store import (
    ALL_CORPORA,
    CORPUS_INTERNAL,
    EMBEDDING_MODEL_TABLE,
    EmbeddingModelMismatch,
    SearchResult,
    check_access_labels,
    mismatch_message,
)

log = logging.getLogger(__name__)

# Seconds a connection waits for another writer before "database is locked".
_LOCK_WAIT_S = 30.0
# The schema block is idempotent, so a lock the busy timeout cannot clear (a connection whose
# snapshot another thread has moved past is refused at once, however long the timeout) is
# retried a few times. A lock that never clears still raises.
_SCHEMA_ATTEMPTS = 8
_SCHEMA_RETRY_PAUSE_S = 0.05
# One thread at a time sets up a given file's schema. Threads in one process are the common
# case (concurrent uploads); other processes are covered by the retry.
_SCHEMA_LOCKS: dict[str, threading.Lock] = {}
_SCHEMA_LOCKS_GUARD = threading.Lock()


def _schema_lock(path: str) -> threading.Lock:
    key = str(Path(path).resolve())
    with _SCHEMA_LOCKS_GUARD:
        return _SCHEMA_LOCKS.setdefault(key, threading.Lock())

_SCHEMA_SQL = """\
CREATE TABLE IF NOT EXISTS documents (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source_path     TEXT NOT NULL,
    corpus          TEXT NOT NULL DEFAULT 'rag-internal',
    source_type     TEXT NOT NULL DEFAULT 'markdown',
    title           TEXT NOT NULL DEFAULT '',
    checksum        TEXT NOT NULL DEFAULT '',
    content_hash    TEXT NOT NULL DEFAULT '',
    chunk_count     INTEGER NOT NULL DEFAULT 0,
    owner           TEXT,
    data_source     TEXT NOT NULL DEFAULT 'local',
    sync_id         TEXT NOT NULL DEFAULT '',
    corpus_generation INTEGER NOT NULL DEFAULT 1,
    graph_extracted_at TEXT,
    first_indexed   TEXT NOT NULL DEFAULT '',
    last_indexed    TEXT NOT NULL DEFAULT '',
    access_tier          TEXT NOT NULL DEFAULT 'public',
    classification       TEXT NOT NULL DEFAULT 'unclassified',
    allowed_nationalities TEXT,  -- JSON array; NULL = unrestricted
    source_url      TEXT,          -- ADR-091: origin system's shareable link
    source_ref_id   TEXT,          -- ADR-091: origin system's stable id
    parser          TEXT,          -- JSON object: the extractor(s) and versions
    labelled_by     TEXT,          -- ADR-20261202-2240: a rule id or a person
    labelled_at     TEXT,
    UNIQUE (source_path, corpus)
);

CREATE INDEX IF NOT EXISTS idx_documents_content_hash
    ON documents (content_hash);

CREATE TABLE IF NOT EXISTS chunks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source_path     TEXT NOT NULL,
    source_title    TEXT NOT NULL DEFAULT '',
    source_type     TEXT NOT NULL DEFAULT 'markdown',
    chunk_text      TEXT NOT NULL,
    chunk_index     INTEGER NOT NULL DEFAULT 0,
    start_line      INTEGER NOT NULL DEFAULT 1,
    corpus          TEXT NOT NULL DEFAULT 'rag-internal',
    owner           TEXT,
    team            TEXT,
    checksum        TEXT NOT NULL DEFAULT '',
    chunking_tier   TEXT NOT NULL DEFAULT 'fixed',
    corpus_generation INTEGER NOT NULL DEFAULT 1,
    indexed_at      TEXT NOT NULL DEFAULT '',
    updated_at      TEXT NOT NULL DEFAULT '',
    access_tier          TEXT NOT NULL DEFAULT 'public',
    classification       TEXT NOT NULL DEFAULT 'unclassified',
    cognitive_type        TEXT,  -- ADR-069: MIRIX type of a projected fragment (NULL for ingested docs)
    fragment_ref          TEXT,  -- ADR-069: source MemoryFragment id (NULL for ingested docs)
    allowed_nationalities TEXT  -- JSON array; NULL = unrestricted
);

CREATE INDEX IF NOT EXISTS idx_chunks_source_path ON chunks (source_path);
CREATE INDEX IF NOT EXISTS idx_chunks_corpus ON chunks (corpus);
CREATE INDEX IF NOT EXISTS idx_chunks_generation ON chunks (corpus, corpus_generation);

-- P0.2: the embedding model each corpus generation declared, as rag_corpus_embedding_model on PG.
CREATE TABLE IF NOT EXISTS rag_corpus_embedding_model (
    corpus            TEXT NOT NULL,
    corpus_generation INTEGER NOT NULL,
    embedding_model   TEXT NOT NULL,
    declared_at       TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (corpus, corpus_generation)
);
"""

_FTS_SQL = """\
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    chunk_text,
    content='chunks',
    content_rowid='id',
    tokenize='porter unicode61'
);
"""

_ACCESS_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("access_tier", "TEXT NOT NULL DEFAULT 'public'", "public"),
    ("classification", "TEXT NOT NULL DEFAULT 'unclassified'", "unclassified"),
    ("allowed_nationalities", "TEXT", None),
)


# ADR-069: chunks-only (NOT documents — mirrors the PG side, which adds these
# to chunks alone). Keeps the two backends in column parity.
_CHUNK_PROJECTION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("cognitive_type", "TEXT"),
    ("fragment_ref", "TEXT"),
)


def _migrate_access_columns(conn: sqlite3.Connection) -> None:
    """Idempotently add access-control columns to existing chunks/documents."""
    for table in ("chunks", "documents"):
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for name, ddl, _default in _ACCESS_COLUMNS:
            if name in existing:
                continue
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
    # ADR-069 projection columns: chunks only.
    chunk_cols = {row[1] for row in conn.execute("PRAGMA table_info(chunks)").fetchall()}
    for name, ddl in _CHUNK_PROJECTION_COLUMNS:
        if name not in chunk_cols:
            conn.execute(f"ALTER TABLE chunks ADD COLUMN {name} {ddl}")
    # ADR-091 shareable-URL provenance columns, and the parser record: documents only.
    # ``parser`` is a JSON object (JSONB on the PG side).
    doc_cols = {row[1] for row in conn.execute("PRAGMA table_info(documents)").fetchall()}
    for name in ("source_url", "source_ref_id", "parser", "labelled_by", "labelled_at"):
        if name not in doc_cols:
            conn.execute(f"ALTER TABLE documents ADD COLUMN {name} TEXT")
    conn.commit()


_FTS_TRIGGERS = """\
CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
    INSERT INTO chunks_fts(rowid, chunk_text) VALUES (new.id, new.chunk_text);
END;
CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, chunk_text) VALUES('delete', old.id, old.chunk_text);
END;
CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, chunk_text) VALUES('delete', old.id, old.chunk_text);
    INSERT INTO chunks_fts(rowid, chunk_text) VALUES (new.id, new.chunk_text);
END;
"""


def _col(row: object, key: str, default: Any) -> Any:
    """Read ``key`` from a sqlite3.Row, returning ``default`` when absent/NULL."""
    try:
        val = row[key]  # type: ignore[index]
    except (KeyError, IndexError, TypeError):
        return default
    return val if val is not None else default


def _sqlite_nats(raw: object) -> tuple[str, ...] | None:
    """Parse the SQLite ``allowed_nationalities`` JSON-array column (NULL =
    unrestricted) into a tuple, mirroring the Postgres TEXT[] shape."""
    if not raw:
        return None
    try:
        vals = json.loads(raw)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        return None
    return tuple(vals) if vals else None


def _json_object(raw: object) -> dict | None:
    """Parse a JSON-object column (``parser``; JSONB on the PG side): ``None`` when empty, damaged or not
    an object."""
    if not raw:
        return None
    try:
        value = json.loads(raw)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


class SQLiteRAGStore:
    """SQLite/FTS5/sqlite-vec document store for RAG retrieval."""

    def __init__(self, database_url: str) -> None:
        if database_url.startswith("sqlite:///"):
            raw = database_url[len("sqlite:///") :]
        elif database_url.startswith("sqlite://"):
            raw = database_url[len("sqlite://") :]
        else:
            raw = database_url
        # `sqlite:///~/.axi/rag.db` must land in $HOME, not create a literal
        # `~` directory relative to the current working directory.
        self._db_path = str(Path(raw).expanduser())
        self._conn: sqlite3.Connection | None = None
        self._vec_available = False
        self._vec_table_created = False

    def connect(self) -> None:
        if self._conn is not None:
            return
        db_path = Path(self._db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)

        # Several threads open the same file at once (concurrent uploads), and each runs the
        # schema DDL. The default 5 s lock wait is too short under that load, and switching
        # the journal mode takes a write lock that is not needed once the file is in WAL, so
        # it is read first. CI failed on "database is locked" from this.
        self._conn = sqlite3.connect(str(db_path), timeout=_LOCK_WAIT_S)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(f"PRAGMA busy_timeout={int(_LOCK_WAIT_S * 1000)}")

        self._init_schema()

        try:
            import sqlite_vec

            self._conn.enable_load_extension(True)
            sqlite_vec.load(self._conn)
            self._conn.enable_load_extension(False)
            self._vec_available = True
        except Exception:
            self._vec_available = False

        self._conn.commit()
        log.info("SQLiteRAGStore connected at %s (vec=%s)", self._db_path, self._vec_available)

    def _init_schema(self) -> None:
        """Set WAL and create or upgrade the schema: one thread per file, retried on a lock that stays.

        The journal-mode switch is inside the lock too. On a fresh file every opener would
        otherwise read "not WAL" and switch at once; the switch needs an exclusive lock, and a
        connection that cannot get one may be refused at once instead of waiting (main went
        red on it, 2026-11-24).
        """
        assert self._conn is not None
        with _schema_lock(self._db_path):
            for attempt in range(1, _SCHEMA_ATTEMPTS + 1):
                try:
                    if str(self._conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
                        self._conn.execute("PRAGMA journal_mode=WAL")
                    self._conn.executescript(_SCHEMA_SQL)
                    _migrate_access_columns(self._conn)
                    self._conn.executescript(_FTS_SQL)
                    self._conn.executescript(_FTS_TRIGGERS)
                    return
                except sqlite3.OperationalError as exc:
                    if "locked" not in str(exc) or attempt == _SCHEMA_ATTEMPTS:
                        raise
                    self._conn.rollback()
                    time.sleep(_SCHEMA_RETRY_PAUSE_S * attempt)

    def _ensure_vec_table(self, dim: int) -> None:
        if not self._vec_available or self._vec_table_created:
            return
        assert self._conn is not None
        self._conn.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS chunks_vec USING vec0("
            f"  chunk_id INTEGER PRIMARY KEY, embedding float[{dim}])"
        )
        self._conn.commit()
        self._vec_table_created = True

    def close(self) -> None:
        if self._conn:
            self._conn.close()
            self._conn = None

    # -- write ----------------------------------------------------------------

    def upsert_chunks(
        self,
        chunks: list[Chunk],
        embeddings: list[list[float]] | None = None,
        checksum: str = "",
        content_hash: str = "",
        corpus: str = CORPUS_INTERNAL,
        owner: str | None = None,
        chunking_tier: str = "fixed",
        data_source: str = "local",
        sync_id: str = "",
        corpus_generation: int | None = None,
        cognitive_type: str | None = None,
        fragment_ref: str | None = None,
        source_url: str | None = None,
        source_ref_id: str | None = None,
        access_tier: str | None = None,
        classification: str | None = None,
        allowed_nationalities: tuple[str, ...] | list[str] | None = None,
        parser: dict | None = None,
        embedding_model: str | None = None,
        labelled_by: str | None = None,
    ) -> None:
        if not chunks:
            return
        assert self._conn is not None
        undeclared = access_tier is None and classification is None and allowed_nationalities is None
        source_path = chunks[0].source_path
        now = datetime.now(UTC).isoformat()
        if embeddings and embedding_model:
            # Declared once per corpus generation; another model is refused before anything is written.
            generation = int(corpus_generation) if corpus_generation is not None else 1
            self._conn.execute(
                f"INSERT OR IGNORE INTO {EMBEDDING_MODEL_TABLE}"
                " (corpus, corpus_generation, embedding_model, declared_at) VALUES (?, ?, ?, ?)",
                (corpus, generation, embedding_model, now),
            )
            row = self._conn.execute(
                f"SELECT embedding_model FROM {EMBEDDING_MODEL_TABLE} WHERE corpus = ? AND corpus_generation = ?",
                (corpus, generation),
            ).fetchone()
            if row and row[0] != embedding_model:
                self._conn.commit()
                raise EmbeddingModelMismatch(
                    mismatch_message(corpus, row[0], embedding_model, source_path, generation)
                )
        if access_tier is None and classification is None and allowed_nationalities is None:
            # Nothing declared: keep the document's labels (see RAGStore.upsert_chunks).
            row = self._conn.execute(
                "SELECT access_tier, classification, allowed_nationalities FROM documents"
                " WHERE source_path = ? AND corpus = ?",
                (source_path, corpus),
            ).fetchone()
            access_tier = row[0] if row else "public"
            classification = row[1] if row else "unclassified"
            nats_json = row[2] if row else None
        else:
            access_tier = access_tier or "public"
            classification = classification or "unclassified"
            nats = check_access_labels(access_tier, classification, allowed_nationalities)
            nats_json = json.dumps(nats) if nats is not None else None
        # Delete old chunks for this path+corpus
        old_ids = [
            row[0]
            for row in self._conn.execute(
                "SELECT id FROM chunks WHERE source_path = ? AND corpus = ?",
                (source_path, corpus),
            ).fetchall()
        ]
        self._conn.execute(
            "DELETE FROM chunks WHERE source_path = ? AND corpus = ?",
            (source_path, corpus),
        )
        if self._vec_available and self._vec_table_created and old_ids:
            for oid in old_ids:
                self._conn.execute("DELETE FROM chunks_vec WHERE chunk_id = ?", (oid,))

        if embeddings and len(embeddings) > 0:
            self._ensure_vec_table(len(embeddings[0]))

        for i, chunk in enumerate(chunks):
            cur = self._conn.execute(
                "INSERT INTO chunks (source_path, source_title, source_type, chunk_text,"
                " chunk_index, start_line, corpus, owner, checksum, chunking_tier,"
                " indexed_at, updated_at, cognitive_type, fragment_ref,"
                " access_tier, classification, allowed_nationalities)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    chunk.source_path,
                    chunk.source_title,
                    chunk.source_type,
                    chunk.text,
                    chunk.chunk_index,
                    chunk.start_line,
                    corpus,
                    owner,
                    checksum,
                    chunking_tier,
                    now,
                    now,
                    cognitive_type,
                    fragment_ref,
                    access_tier,
                    classification,
                    nats_json,
                ),
            )
            if embeddings and i < len(embeddings) and self._vec_available:
                chunk_id = cur.lastrowid
                emb_json = json.dumps(embeddings[i])
                self._conn.execute(
                    "INSERT INTO chunks_vec (chunk_id, embedding) VALUES (?, ?)",
                    (chunk_id, emb_json),
                )

        self._conn.execute(
            "INSERT INTO documents (source_path, corpus, source_type, title, checksum,"
            " content_hash, chunk_count, owner, data_source, sync_id,"
            " first_indexed, last_indexed, source_url, source_ref_id,"
            " access_tier, classification, allowed_nationalities, parser)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT (source_path, corpus) DO UPDATE SET"
            "   access_tier=excluded.access_tier, classification=excluded.classification,"
            "   allowed_nationalities=excluded.allowed_nationalities,"
            "   title=excluded.title, checksum=excluded.checksum,"
            "   content_hash=excluded.content_hash, chunk_count=excluded.chunk_count,"
            "   owner=excluded.owner, data_source=excluded.data_source,"
            "   sync_id=excluded.sync_id, last_indexed=excluded.last_indexed,"
            "   source_url=COALESCE(excluded.source_url, documents.source_url),"
            "   source_ref_id=COALESCE(excluded.source_ref_id, documents.source_ref_id),"
            "   parser=COALESCE(excluded.parser, documents.parser)",
            (
                source_path,
                corpus,
                chunks[0].source_type,
                chunks[0].source_title,
                checksum,
                content_hash,
                len(chunks),
                owner,
                data_source,
                sync_id,
                now,
                now,
                source_url,
                source_ref_id,
                access_tier,
                classification,
                nats_json,
                json.dumps(parser) if parser else None,
            ),
        )
        if labelled_by:
            # ADR-20261202-2240: a declaration records its labeller; a default fills only an empty one.
            self._conn.execute(
                "UPDATE documents SET labelled_by = ?, labelled_at = ? WHERE source_path = ? AND corpus = ?"
                + (" AND labelled_by IS NULL" if undeclared else ""),
                (labelled_by, now, source_path, corpus),
            )
        self._conn.commit()

    def declared_embedding_models(
        self, corpora: list[str] | None = None, *, corpus_generation: int | None = None
    ) -> dict[str, str]:
        """The embedding model each corpus declared (this store serves generation 1). Read-only."""
        assert self._conn is not None
        sql = f"SELECT corpus, embedding_model FROM {EMBEDDING_MODEL_TABLE} WHERE corpus_generation = ?"
        params: list = [int(corpus_generation) if corpus_generation is not None else 1]
        rows = self._conn.execute(sql, params).fetchall()
        wanted = None if corpora is None else set(corpora)
        return {r[0]: r[1] for r in rows if wanted is None or r[0] in wanted}

    def delete_document(self, path: str, corpus: str = CORPUS_INTERNAL) -> None:
        assert self._conn is not None
        self._conn.execute(
            "DELETE FROM chunks WHERE source_path = ? AND corpus = ?", (path, corpus)
        )
        self._conn.execute(
            "DELETE FROM documents WHERE source_path = ? AND corpus = ?", (path, corpus)
        )
        self._conn.commit()

    def set_document_classification(
        self, path: str, classification: str, corpus: str = CORPUS_INTERNAL, *, labelled_by: str | None = None
    ) -> int:
        """Stamp the export-control label on every chunk of *path* in *corpus* (MVP-06-A1)."""
        assert self._conn is not None
        cur = self._conn.execute(
            "UPDATE chunks SET classification = ? WHERE source_path = ? AND corpus = ?",
            (classification, path, corpus),
        )
        n = cur.rowcount or 0
        self._conn.execute(
            "UPDATE documents SET classification = ? WHERE source_path = ? AND corpus = ?",
            (classification, path, corpus),
        )
        if labelled_by:
            self._record_labeller(path, corpus, labelled_by)
        self._conn.commit()
        return int(n)

    def delete_corpus(self, corpus: str) -> int:
        assert self._conn is not None
        row = self._conn.execute(
            "SELECT count(*) FROM chunks WHERE corpus = ?", (corpus,)
        ).fetchone()
        n = row[0] if row else 0
        self._conn.execute("DELETE FROM chunks WHERE corpus = ?", (corpus,))
        self._conn.execute("DELETE FROM documents WHERE corpus = ?", (corpus,))
        self._conn.commit()
        return n

    # -- read -----------------------------------------------------------------

    def document_labels(self, path: str, corpus: str) -> tuple[str, str] | None:
        assert self._conn is not None
        row = self._conn.execute(
            "SELECT access_tier, classification FROM documents WHERE source_path = ? AND corpus = ?",
            (path, corpus),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def set_document_labels(
        self, path: str, corpus: str, *, access_tier: str, classification: str, labelled_by: str | None = None
    ) -> int:
        assert self._conn is not None
        check_access_labels(access_tier, classification, None)
        n = self._conn.execute(
            "UPDATE chunks SET access_tier = ?, classification = ? WHERE source_path = ? AND corpus = ?",
            (access_tier, classification, path, corpus),
        ).rowcount
        self._conn.execute(
            "UPDATE documents SET access_tier = ?, classification = ? WHERE source_path = ? AND corpus = ?",
            (access_tier, classification, path, corpus),
        )
        if labelled_by:
            self._record_labeller(path, corpus, labelled_by)
        self._conn.commit()
        return int(n or 0)

    def _record_labeller(self, path: str, corpus: str, labelled_by: str) -> None:
        assert self._conn is not None
        self._conn.execute(
            "UPDATE documents SET labelled_by = ?, labelled_at = ? WHERE source_path = ? AND corpus = ?",
            (labelled_by, datetime.now(UTC).isoformat(), path, corpus),
        )

    def record_labeller(self, path: str, corpus: str, labelled_by: str) -> None:
        """Record who or what set a document's current labels, without changing them (ADR-20261202-2240)."""
        self._record_labeller(path, corpus, labelled_by)
        assert self._conn is not None
        self._conn.commit()

    def document_labeller(self, path: str, corpus: str) -> dict | None:
        """A document's labels and who set them (ADR-20261202-2240), or ``None`` when it is not indexed."""
        assert self._conn is not None
        row = self._conn.execute(
            "SELECT access_tier, classification, labelled_by, labelled_at FROM documents"
            " WHERE source_path = ? AND corpus = ?",
            (path, corpus),
        ).fetchone()
        if not row:
            return None
        return {"access_tier": row[0], "classification": row[1], "labelled_by": row[2], "labelled_at": row[3]}

    def documents_for_labelling(self, corpus: str | None = None) -> list[dict]:
        """Every document (or one corpus's) with its labels, labeller and data source, for the backfill."""
        assert self._conn is not None
        sql = ("SELECT source_path, corpus, data_source, access_tier, classification, labelled_by"
               " FROM documents")
        args: tuple = ()
        if corpus:
            sql += " WHERE corpus = ?"
            args = (corpus,)
        rows = self._conn.execute(sql + " ORDER BY corpus, source_path", args).fetchall()
        keys = ("source_path", "corpus", "data_source", "access_tier", "classification", "labelled_by")
        return [dict(zip(keys, r, strict=True)) for r in rows]

    def get_document(self, path: str, corpus: str = CORPUS_INTERNAL) -> dict | None:
        assert self._conn is not None
        row = self._conn.execute(
            "SELECT source_path, corpus, checksum, content_hash, chunk_count, last_indexed,"
            " source_url, source_ref_id, parser"
            " FROM documents WHERE source_path = ? AND corpus = ?",
            (path, corpus),
        ).fetchone()
        if not row:
            return None
        return {**dict(row), "parser": _json_object(row["parser"])}

    def document_parsers(self, corpus: str) -> dict[str, dict | None]:
        """Every document of ``corpus`` and its parser record (``None`` when none was
        recorded), so a re-index can tell which documents a new extractor changes."""
        assert self._conn is not None
        rows = self._conn.execute(
            "SELECT source_path, parser FROM documents WHERE corpus = ?", (corpus,)
        ).fetchall()
        return {r["source_path"]: _json_object(r["parser"]) for r in rows}

    def find_by_content_hash(self, content_hash: str) -> list[dict]:
        if not content_hash:
            return []
        assert self._conn is not None
        rows = self._conn.execute(
            "SELECT source_path, corpus, checksum, content_hash, chunk_count, last_indexed"
            " FROM documents WHERE content_hash = ?",
            (content_hash,),
        ).fetchall()
        return [dict(r) for r in rows]

    # -- search ---------------------------------------------------------------

    def search(
        self,
        query_embedding: list[float] | None = None,
        query_text: str = "",
        corpora: list[str] | None = None,
        limit: int = 5,
        chunking_tier: str | None = None,
        corpus_generation: int | None = None,
        tsquery: str | None = None,
    ) -> list[SearchResult]:
        """Vector search, with FTS5 as the fallback; the same signature as ``RAGStore.search``.

        ``tsquery`` is a Postgres ``to_tsquery`` expression (the precise identifier
        rankings of #1984). FTS5 has no equivalent, so a search that asks for one
        returns nothing here rather than repeating the broad ranking, which would
        count the same hits twice in the fusion.
        """
        if tsquery:
            return []
        if corpora is None:
            corpora = list(ALL_CORPORA)
        assert self._conn is not None

        placeholders = ",".join("?" for _ in corpora)
        tier_clause = ""
        tier_params: list = []
        if chunking_tier:
            tier_clause = " AND c.chunking_tier = ?"
            tier_params = [chunking_tier]

        results: list[SearchResult] = []

        # Vector search if we have embeddings + vec extension
        if query_embedding is not None and self._vec_available and self._vec_table_created:
            emb_json = json.dumps(query_embedding)
            vec_sql = (
                "SELECT c.source_path, c.source_title, c.chunk_text,"
                " c.chunk_index, c.corpus, c.id, v.distance,"
                " c.access_tier, c.classification, c.allowed_nationalities"
                " FROM chunks_vec v"
                " JOIN chunks c ON c.id = v.chunk_id"
                " WHERE v.embedding MATCH ? AND k = ?"
            )
            rows = self._conn.execute(vec_sql, [emb_json, limit * 3]).fetchall()

            # Post-filter by corpus and tier
            filtered = []
            for r in rows:
                if r["corpus"] not in corpora:
                    continue
                if chunking_tier:
                    # Need to check chunking_tier from chunks table
                    tier_row = self._conn.execute(
                        "SELECT chunking_tier FROM chunks WHERE id = ?", (r["id"],)
                    ).fetchone()
                    if tier_row and tier_row[0] != chunking_tier:
                        continue
                filtered.append(r)

            for r in filtered[:limit]:
                similarity = max(0.0, 1.0 - float(r["distance"]))
                results.append(
                    SearchResult(
                        source_path=r["source_path"],
                        source_title=r["source_title"],
                        chunk_text=r["chunk_text"],
                        chunk_index=r["chunk_index"],
                        similarity=similarity,
                        combined_score=similarity,
                        corpus=r["corpus"],
                        access_tier=_col(r, "access_tier", "public"),
                        classification=_col(r, "classification", "unclassified"),
                        allowed_nationalities=_sqlite_nats(_col(r, "allowed_nationalities", None)),
                    )
                )

        # Full-text search fallback
        if not results and query_text.strip():
            fts_sql = (
                f"SELECT c.source_path, c.source_title, c.chunk_text,"
                f" c.chunk_index, c.corpus, rank AS fts_rank,"
                f" c.access_tier, c.classification, c.allowed_nationalities"
                f" FROM chunks_fts f"
                f" JOIN chunks c ON c.id = f.rowid"
                f" WHERE chunks_fts MATCH ?"
                f"   AND c.corpus IN ({placeholders}){tier_clause}"
                f" ORDER BY rank"
                f" LIMIT ?"
            )
            try:
                rows = self._conn.execute(
                    fts_sql, [query_text, *corpora, *tier_params, limit]
                ).fetchall()
            except sqlite3.OperationalError:
                simple_q = " ".join(w for w in query_text.split() if w.isalnum())
                if simple_q:
                    rows = self._conn.execute(
                        fts_sql, [simple_q, *corpora, *tier_params, limit]
                    ).fetchall()
                else:
                    rows = []

            for r in rows:
                results.append(
                    SearchResult(
                        source_path=r["source_path"],
                        source_title=r["source_title"],
                        chunk_text=r["chunk_text"],
                        chunk_index=r["chunk_index"],
                        similarity=0.0,
                        combined_score=abs(float(r["fts_rank"])),
                        corpus=r["corpus"],
                        access_tier=_col(r, "access_tier", "public"),
                        classification=_col(r, "classification", "unclassified"),
                        allowed_nationalities=_sqlite_nats(_col(r, "allowed_nationalities", None)),
                    )
                )

        return results

    # -- stats ----------------------------------------------------------------

    def stats(self) -> dict:
        assert self._conn is not None
        total_docs = self._conn.execute("SELECT count(*) FROM documents").fetchone()[0]
        total_chunks = self._conn.execute("SELECT count(*) FROM chunks").fetchone()[0]

        by_corpus = {}
        for row in self._conn.execute(
            "SELECT corpus, count(*) AS n FROM chunks GROUP BY corpus"
        ).fetchall():
            by_corpus[row["corpus"]] = row["n"]

        docs_by_corpus = {}
        for row in self._conn.execute(
            "SELECT corpus, count(*) AS n FROM documents GROUP BY corpus"
        ).fetchall():
            docs_by_corpus[row["corpus"]] = row["n"]

        dup_row = self._conn.execute(
            "SELECT count(*) FROM ("
            "  SELECT content_hash FROM documents"
            "  WHERE content_hash != ''"
            "  GROUP BY content_hash HAVING count(*) > 1)"
        ).fetchone()
        dup_count = dup_row[0] if dup_row else 0

        return {
            "total_documents": total_docs,
            "total_chunks": total_chunks,
            "chunks_by_corpus": by_corpus,
            "documents_by_corpus": docs_by_corpus,
            "duplicate_content_groups": dup_count,
        }
