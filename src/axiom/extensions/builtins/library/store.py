# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Session and retrieval-store seams for the library (the receipts pattern).

Production binds ``axiom.infra.db.session_for('library')`` (ADR-052) and the
node's own retrieval store (``axiom.rag.store_factory``). Tests bind SQLite for
both; production never does (ADR-174). These two providers are the only
injection points, so every surface goes through the same ones.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any


def _default_provider() -> AbstractContextManager[Any]:
    from axiom.infra.db import session_for

    return session_for("library")


_provider: Callable[[], AbstractContextManager[Any]] = _default_provider


def set_provider(provider: Callable[[], AbstractContextManager[Any]]) -> None:
    """Bind the session provider (tests inject SQLite here)."""
    global _provider
    _provider = provider


def reset_provider() -> None:
    global _provider
    _provider = _default_provider


@contextlib.contextmanager
def session_scope() -> Iterator[Any]:
    """Yield a Session from the bound provider. Caller commits."""
    with _provider() as session:
        yield session


_rag_store: Any = None
_rag_read_store: Any = None
_rag_override: Callable[[], Any] | None = None


def set_rag_store(factory: Callable[[], Any] | None) -> None:
    """Bind the retrieval store (tests inject a SQLite store; ``None`` resets)."""
    global _rag_override, _rag_store, _rag_read_store
    _rag_override = factory
    _rag_store = None
    _rag_read_store = None


#: Why there is no store, said the same way everywhere an item's index is blocked.
NO_STORE = "no retrieval store configured on this install"
BOUND_ELSEWHERE = "this install is bound to a node, which indexes its uploads"
READ_ONLY = "retrieval store refused: read-only role"
UNREACHABLE = "retrieval store unreachable"
#: ``rag.write_database_vault`` names an entry that gives no usable URL; the writers fail closed.
WRITER_UNAVAILABLE = "the writers' retrieval store is unavailable"

#: How a node whose readers' role may only SELECT gives the library's writes the owner role, without
#: giving it to every reader. Said in every remedy that could otherwise read as "widen rag.database_url".
_WRITER_HOW = (
    "Store the postgresql:// URL of the role that owns the tables with `axi vault set <entry>` (it "
    "reads the value from stdin) and name that entry in rag.write_database_vault; keep "
    "rag.database_url on the readers' role."
)


@dataclass(frozen=True)
class StoreStatus:
    """The retrieval store, or why there is none and what fixes it."""

    store: Any = None
    reason: str = ""
    remedy: str = ""

    def blocked_reason(self) -> str:
        """One line for ``index_reason``: what is wrong, then the fix."""
        return f"{self.reason}. {self.remedy}".strip() if self.remedy else self.reason


def rag_store_status() -> StoreStatus:
    """The store the library WRITES through (index, reindex, relabel, removal), or why there is none.

    It opens the writers' store (``store_factory.resolve_write_url``: ``DATABASE_URL``, then
    ``rag.write_database_vault``, then ``rag.write_database_url``, then the read path), so a node
    whose readers' role may only SELECT still indexes its uploads. A vault setting that gives no
    usable URL blocks the index with its reason: never a crash, and never another store.

    No store is a real answer: the document still lands in bronze and the
    catalog, and its index is ``blocked`` with this reason, so a later index
    pass picks it up. A library that refused uploads because retrieval was down
    would lose the document to save a search index. A failed connection is
    never cached, so the store that starts working is used on the next call,
    with no restart. Search reads through :func:`rag_read_store` instead.
    """
    global _rag_store
    from axiom.rag.store import SchemaChangeRefused
    from axiom.rag.store_factory import WriteUrlUnavailable

    origin = "rag.database_url"
    try:
        if _rag_override is not None:
            store = _rag_override()
            if store is None:
                return StoreStatus(None, NO_STORE, _NO_STORE_REMEDY)
            return StoreStatus(store)
        if _rag_store is not None:
            return StoreStatus(_rag_store)
        from axiom.rag.store_factory import create_store, resolve_write_url

        resolved = resolve_write_url()
        url, origin = resolved.url, getattr(resolved, "origin", "") or origin
        if not url:
            return StoreStatus(None, NO_STORE, _NO_STORE_REMEDY)
        if url.startswith(("http://", "https://")):
            # A remote store is a bound install's: its uploads go to the node,
            # which indexes them there (see forward.py).
            return StoreStatus(None, BOUND_ELSEWHERE, "")
        store = create_store(url)
        store.connect()
    except WriteUrlUnavailable as exc:
        # One sentence naming the setting, the entry and the fix; never any part of the secret.
        return StoreStatus(None, WRITER_UNAVAILABLE, str(exc))
    except SchemaChangeRefused as exc:
        return StoreStatus(None, READ_ONLY, f"{exc} {_WRITER_HOW}")
    except Exception as exc:  # noqa: BLE001 - no store blocks the index, never the upload
        return StoreStatus(None, f"{UNREACHABLE} ({type(exc).__name__})",
                           f"Check the retrieval store is running and its URL (from {origin}) is right.")
    _rag_store = store
    return StoreStatus(store)


_NO_STORE_REMEDY = (
    "Set rag.write_database_vault (or DATABASE_URL for one run) for the library's writes, and "
    "rag.database_url for its readers. " + _WRITER_HOW
)


def rag_store() -> Any:
    """The store the library writes through, or ``None`` when this install has none (see :func:`rag_store_status`)."""
    return rag_store_status().store


def rag_read_store() -> Any:
    """The store the library SEARCHES through: the read path, opened with no schema change.

    ``store_factory.resolve_store_url`` (``DATABASE_URL``, ``AXIOM_RAG_DSN``, the serving mode, then
    ``rag.database_url``), as chat and the MCP primitive read, so a role that may only SELECT serves
    search. ``None`` when there is none or it cannot be reached; a failure is never cached.
    """
    global _rag_read_store
    try:
        if _rag_override is not None:
            return _rag_override()
        if _rag_read_store is not None:
            return _rag_read_store
        from axiom.rag.store_factory import create_store, resolve_store_url

        url = resolve_store_url().url
        if not url:
            return None
        store = create_store(url, ensure_schema=False)
        store.connect()
    except Exception:  # noqa: BLE001 - search with no store finds nothing, it does not fail
        return None
    _rag_read_store = store
    return store


__all__ = [
    "BOUND_ELSEWHERE",
    "NO_STORE",
    "READ_ONLY",
    "StoreStatus",
    "UNREACHABLE",
    "WRITER_UNAVAILABLE",
    "rag_read_store",
    "rag_store",
    "rag_store_status",
    "reset_provider",
    "session_scope",
    "set_provider",
    "set_rag_store",
]
