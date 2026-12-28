# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A terminal's transcript is indexed through the writers' store, not the readers'.

The indexer opened ``rag.database_url`` to write. A node whose readers' role may
only SELECT names the owner role in ``rag.write_database_url`` (or a vault entry in
``rag.write_database_vault``), and every RAG writer must open that one.

- WRT-B1: with a writers' URL configured, the transcript lands in the writers' store
  and the readers' store is not written.
- WRT-B2: a ``rag.write_database_vault`` entry that gives no usable URL indexes
  nothing anywhere (writers fail closed), and the turn still answers.
"""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.chat.tests.test_rag_session_tenancy import (  # noqa: F401
    OPERATOR_SECRET,
    _no_classifier_on_this_machine,
    _seed_conversation,
    machine,
    mock_gateway,
    no_embeddings,
    terminal,
)
from axiom.rag.store_factory import WriteUrlUnavailable


def _holds(url: str, needle: str) -> bool:
    from axiom.rag.retriever import retrieve
    from axiom.rag.sqlite_store import SQLiteRAGStore

    store = SQLiteRAGStore(url)
    store.connect()
    try:
        hits = retrieve(store=store, query_text=needle, query_embedding=None, limit=8)
    finally:
        store.close()
    return any(needle in hit.chunk_text for hit in hits)


@pytest.fixture
def split(machine, monkeypatch):  # noqa: F811 - the imported fixture
    """``rag.database_url`` is the readers' store; ``rag.write_database_url`` the writers'."""
    from axiom.extensions.builtins.settings import store as settings_mod

    reader = f"sqlite:///{machine.root}/reader.db"
    values = {"rag.database_url": reader, "rag.write_database_url": machine.corpus_url}

    class _Settings:
        def get(self, key, default=None):
            return values.get(key, default)

    monkeypatch.setattr(settings_mod, "SettingsStore", _Settings)
    return {"reader": reader, "writer": machine.corpus_url}


def test_wrt_b1_the_transcript_lands_in_the_writers_store(machine, terminal, split):  # noqa: F811 - the imported fixtures
    terminal.session = _seed_conversation(machine, "operator", "@axi:operator", OPERATOR_SECRET)
    terminal.turn("Remind me what we agreed.", stream=False)
    assert _holds(split["writer"], OPERATOR_SECRET)
    assert not _holds(split["reader"], OPERATOR_SECRET)


def test_wrt_b2_an_unusable_vault_entry_indexes_nothing(machine, terminal, split, monkeypatch):  # noqa: F811 - the imported fixtures
    def _unavailable():
        raise WriteUrlUnavailable("rag.write_database_vault='rag-owner' names no entry in the vault")

    monkeypatch.setattr("axiom.rag.store_factory.configured_write_url", _unavailable)
    terminal.session = _seed_conversation(machine, "operator", "@axi:operator", OPERATOR_SECRET)
    terminal.turn("Remind me what we agreed.", stream=False)
    assert not _holds(split["writer"], OPERATOR_SECRET)
    assert not _holds(split["reader"], OPERATOR_SECRET)
