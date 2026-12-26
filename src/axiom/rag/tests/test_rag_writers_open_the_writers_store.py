# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The note indexer and the installer's index step write through the writers' store.

Both opened ``rag.database_url`` (the readers' store) to write. A node whose
readers' role may only SELECT names the owner role in ``rag.write_database_url``
or ``rag.write_database_vault``; every RAG writer opens that one, and an
unusable vault entry stops the write rather than reach another store.

- WRT-C1: a note is indexed into the writers' store.
- WRT-C2: an unusable vault entry indexes the note nowhere.
- WRT-C3: the installer's ``rag_index`` step opens the writers' store.
- WRT-C4: an unusable vault entry stops the step with the reason, opening nothing.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from axiom.rag.store_factory import WriteUrlUnavailable

READER = "postgresql://reader@db.example/rag"
OWNER = "postgresql://owner@db.example/rag"


@pytest.fixture
def opened(monkeypatch):
    """Settings with both roles, and a stand-in store that records the URL it was opened at."""
    from axiom.extensions.builtins.settings import store as settings_mod

    values = {"rag.database_url": READER, "rag.write_database_url": OWNER}

    class _Settings:
        def get(self, key, default=None):
            return values.get(key, default)

    monkeypatch.setattr(settings_mod, "SettingsStore", _Settings)
    seen: list[str] = []

    class _Store:
        def __init__(self, url, **kw):
            seen.append(url)

        def connect(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr("axiom.rag.store.RAGStore", _Store)
    monkeypatch.setattr("axiom.rag.ingest.ingest_file", lambda *a, **k: None)
    monkeypatch.setattr("axiom.rag.ingest.ingest_path", lambda *a, **k: None)
    return seen


def _unavailable(monkeypatch):
    def _raise():
        raise WriteUrlUnavailable("rag.write_database_vault='rag-owner' names no entry in the vault")

    monkeypatch.setattr("axiom.rag.store_factory.configured_write_url", _raise)


def _run_note_index(monkeypatch, tmp_path):
    from axiom.extensions.builtins.note import cli as note_cli

    class _Sync:
        def __init__(self, target, daemon=False):
            self._target = target

        def start(self):
            self._target()

    monkeypatch.setattr(note_cli, "threading", SimpleNamespace(Thread=_Sync))
    note = tmp_path / "note.md"
    note.write_text("a note\n")
    note_cli._index_file_background(note)


def test_wrt_c1_a_note_is_indexed_into_the_writers_store(opened, monkeypatch, tmp_path):
    _run_note_index(monkeypatch, tmp_path)
    assert opened == [OWNER]


def test_wrt_c2_an_unusable_vault_entry_indexes_the_note_nowhere(opened, monkeypatch, tmp_path):
    _unavailable(monkeypatch)
    _run_note_index(monkeypatch, tmp_path)
    assert opened == []


def _step(tmp_path):
    from axiom.extensions.builtins.install.installer import InstallStep

    (tmp_path / "docs").mkdir()
    return InstallStep(id="index", type="rag_index", paths=[str(tmp_path / "docs")])


def test_wrt_c3_the_install_index_step_opens_the_writers_store(opened, tmp_path):
    from axiom.extensions.builtins.install.installer import _run_rag_index

    assert _run_rag_index(_step(tmp_path)) is True
    assert opened == [OWNER]


def test_wrt_c4_an_unusable_vault_entry_stops_the_install_step(opened, monkeypatch, tmp_path, capsys):
    from axiom.extensions.builtins.install.installer import _run_rag_index

    _unavailable(monkeypatch)
    assert _run_rag_index(_step(tmp_path)) is False
    assert opened == []
    assert "names no entry in the vault" in capsys.readouterr().out
