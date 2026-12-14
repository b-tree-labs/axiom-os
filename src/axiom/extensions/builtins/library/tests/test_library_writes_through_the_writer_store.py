# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The library writes through the writers' store and searches through the readers'.

A node whose serving role may only SELECT keeps that role in ``rag.database_url`` and
names the owner role in ``rag.write_database_vault``. The library opened the read
path for indexing, so every upload was blocked as "read-only role" even after the
vault entry was set, and its remedy told people to put the owner role in
``rag.database_url``, which every reader then uses.

Acceptance rows (tagged in each test):

- WRT-A1: an upload is indexed through the writers' store (``resolve_write_url``),
  opened with its schema ensured; the read-only read path is never opened to write.
- WRT-A2: search opens the read path (``resolve_store_url``) with no schema change.
- WRT-A3: a ``rag.write_database_vault`` entry that gives no usable URL blocks the
  index with that reason; the upload still lands, and no other store is opened.
- WRT-A4: re-indexing (``reindex``, ``index_blocked``) follows the same rule, and
  indexes once the writers' store works, with no restart.
- WRT-A5: the remedy for a read-only role, and for no store at all, names
  ``rag.write_database_vault`` and ``axi vault set`` (the value from stdin), and
  never tells anyone to give ``rag.database_url`` the role that owns the tables.
"""

from __future__ import annotations

import re

import pytest

from axiom.extensions.builtins.library import pipeline
from axiom.extensions.builtins.library import store as lib_store
from axiom.extensions.builtins.library.tests.test_library_upload import ALICE, _up
from axiom.rag import store_factory
from axiom.rag.store_factory import StoreUrl, WriteUrlUnavailable

API = "/api/v1/library"
READER = "postgresql://reader@db.example/rag"
OWNER = "postgresql://owner@db.example/rag"
VAULT_REASON = (
    "rag.write_database_vault='rag-owner' names no entry in the vault: store the owner role's "
    "postgresql:// URL with `axi vault set rag-owner` (it reads the value from stdin), or clear "
    "rag.write_database_vault to use rag.write_database_url."
)


class _Store:
    """A store at ``url``: the reader's role refuses a schema change; each call opens the test's SQLite."""

    def __init__(self, url, ensure_schema, open_rag):
        self._url, self._ensure, self._open = url, ensure_schema, open_rag

    def connect(self):
        if self._url == READER and self._ensure:
            from axiom.rag.store import _schema_refused

            raise _schema_refused(PermissionError("permission denied for table chunks"))

    def __getattr__(self, name):
        # A connection per call: SQLite connections are bound to their thread.
        return getattr(self._open(), name)


@pytest.fixture
def stores(library, monkeypatch, tmp_path):
    """The real resolution path: read role read-only, writers' URL from the vault setting."""
    opened: list[tuple[str, bool]] = []
    writer = {"url": StoreUrl(OWNER, "rag.write_database_vault setting (vault entry 'rag-owner')")}

    def configured():
        value = writer["url"]
        if isinstance(value, Exception):
            raise value
        return value

    real_create = store_factory.create_store

    def open_rag():
        # The library fixture's SQLite store, opened past the stand-in below.
        s = real_create(f"sqlite:///{tmp_path / 'rag.db'}")
        s.connect()
        return s

    def create(url, *, ensure_schema=True):
        opened.append((url, ensure_schema))
        return _Store(url, ensure_schema, open_rag)

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("AXIOM_RAG_DSN", raising=False)
    monkeypatch.setattr(store_factory, "resolve_store_url", lambda **kw: StoreUrl(READER, "rag.database_url setting"))
    monkeypatch.setattr(store_factory, "configured_write_url", configured)
    monkeypatch.setattr(store_factory, "create_store", create)
    lib_store.set_rag_store(None)
    yield {"opened": opened, "writer": writer}
    lib_store.set_rag_store(None)


def _item(client, item_id):
    return client.get(f"{API}/items/{item_id}", headers=ALICE).json()


def _search(client, q):
    return [h["id"] for h in client.get(f"{API}/search", params={"q": q}, headers=ALICE).json()["results"]]


def test_wrt_a1_an_upload_indexes_through_the_writers_store(client, stores):
    item = _up(client, "notes.md", b"# Notes\n\nthe pump was serviced\n").json()["items"][0]
    assert item["index_status"] == "indexed", item
    assert (OWNER, True) in stores["opened"], stores["opened"]
    assert (READER, True) not in stores["opened"], stores["opened"]


def test_wrt_a2_search_reads_through_the_read_path(client, stores):
    item = _up(client, "notes.md", b"# Notes\n\nthe wombat pump was serviced\n").json()["items"][0]
    stores["opened"].clear()
    lib_store.set_rag_store(None)  # nothing cached: search opens its own store
    assert _search(client, "wombat") == [item["id"]]
    assert stores["opened"] == [(READER, False)], stores["opened"]


def test_wrt_a3_an_unusable_vault_entry_blocks_the_index_and_opens_nothing(client, stores):
    stores["writer"]["url"] = WriteUrlUnavailable(VAULT_REASON)
    r = _up(client, "notes.md", b"# Notes\n\nthe pump was serviced\n")
    assert r.is_success, r.text
    item = r.json()["items"][0]
    assert item["index_status"] == "blocked", item
    assert "rag.write_database_vault='rag-owner' names no entry in the vault" in item["index_reason"]
    assert not [u for u, _ in stores["opened"] if u in (READER, OWNER)], stores["opened"]


def test_wrt_a4_reindex_follows_the_writers_store(client, stores):
    stores["writer"]["url"] = WriteUrlUnavailable(VAULT_REASON)
    item = _up(client, "notes.md", b"# Notes\n\nthe numbat pump\n").json()["items"][0]
    assert item["index_status"] == "blocked"
    out = pipeline.index_blocked()
    assert out["indexed"] == 0 and "names no entry in the vault" in out["blocked"], out
    assert pipeline.reindex(item["id"]) and _item(client, item["id"])["index_status"] == "blocked"
    stores["writer"]["url"] = StoreUrl(OWNER, "rag.write_database_vault setting (vault entry 'rag-owner')")
    out = pipeline.index_blocked()
    assert out["indexed"] == 1, out
    assert _item(client, item["id"])["index_status"] == "indexed"
    assert (READER, True) not in stores["opened"], stores["opened"]


def _assert_safe_remedy(reason: str) -> None:
    assert "rag.write_database_vault" in reason, reason
    assert "axi vault set" in reason and "stdin" in reason, reason
    # Never: put the owner role in the readers' setting.
    assert not re.search(r"set rag\.database_url", reason, re.IGNORECASE), reason
    assert not re.search(r"rag\.database_url[^.]*owns the tables", reason), reason


def test_wrt_a5_a_read_only_role_names_the_vault_setting(client, stores):
    stores["writer"]["url"] = StoreUrl("", "")  # no writers' store: the read path, which refuses
    item = _up(client, "notes.md", b"# Notes\n\nthe pump was serviced\n").json()["items"][0]
    assert item["index_status"] == "blocked", item
    assert "read-only role" in item["index_reason"]
    _assert_safe_remedy(item["index_reason"])


def test_wrt_a5_no_store_names_the_vault_setting(client, stores, monkeypatch):
    stores["writer"]["url"] = StoreUrl("", "")
    monkeypatch.setattr(store_factory, "resolve_store_url", lambda **kw: StoreUrl("", ""))
    item = _up(client, "notes.md", b"# Notes\n\nthe pump was serviced\n").json()["items"][0]
    assert item["index_status"] == "blocked", item
    assert item["index_reason"].startswith("no retrieval store configured")
    _assert_safe_remedy(item["index_reason"])
