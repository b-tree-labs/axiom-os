# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A one-shot backfill applies the labelling rules to what is already indexed (ADR-20261202-2240 D7).

- BF-1: the dry run reports counts (tighten, record a labeller, unchanged) by outcome, rule and corpus, and
  writes nothing.
- BF-2: apply writes the tightenings with their labeller and records the labeller on the rest; it never
  loosens, and a second run finds nothing to do.
- BF-3: the report names no path.
- BF-4: the ``data.label_backfill`` skill is dry run by default and the ``label-backfill`` verb reaches it.
"""

from __future__ import annotations

import json

import pytest

from axiom.llm import enclave, local_only, provenance
from axiom.rag import label_backfill
from axiom.rag.chunker import Chunk

EC = "export_controlled"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(local_only, "workspace_declared", lambda: False)
    cfg = tmp_path / "enclave.toml"
    cfg.write_text('[[label]]\nid = "secret-corpus"\ncorpus = "rag-secret"\ntier = "export_controlled"\n')
    monkeypatch.setenv("AXIOM_ENCLAVE_CONFIG", str(cfg))
    local_only.clear_process()
    provenance.reset_for_tests()
    enclave.reset_for_tests()
    yield
    enclave.reset_for_tests()


@pytest.fixture
def store(tmp_path):
    from axiom.rag.sqlite_store import SQLiteRAGStore

    s = SQLiteRAGStore(f"sqlite:///{tmp_path}/rag.db")
    s.connect()

    def put(path, corpus, **labels):
        s.upsert_chunks([Chunk(text=f"text of {path}", source_path=path, source_title=path, chunk_index=0, start_line=1)],
                        corpus=corpus, **labels)

    put("a/public.md", "rag-org")
    put("a/held.md", "rag-org", access_tier=EC, classification=EC, labelled_by="person:@rev:site")
    put("s/one.md", "rag-secret")
    put("s/two.md", "rag-secret")
    return s


def test_bf_1_the_dry_run_counts_and_writes_nothing(store):
    report = label_backfill.run(store)
    assert report["applied"] is False
    assert report["counts"] == {"tighten": 2, "record": 1, "unchanged": 1}
    assert report["by_rule"]["rule:node-rule:secret-corpus"] == 2
    assert report["by_rule"]["rule:default-public"] == 1
    assert report["by_corpus"]["rag-secret"]["tighten"] == 2
    assert store.document_labeller("s/one.md", "rag-secret")["access_tier"] == "public"
    assert store.document_labeller("a/public.md", "rag-org")["labelled_by"] is None


def test_bf_2_apply_tightens_records_and_never_loosens(store):
    report = label_backfill.run(store, apply=True)
    assert report["written"] == {"tightened": 2, "recorded": 1}
    one = store.document_labeller("s/one.md", "rag-secret")
    assert (one["access_tier"], one["labelled_by"]) == (EC, "rule:node-rule:secret-corpus")
    assert store.document_labeller("a/public.md", "rag-org")["labelled_by"] == "rule:default-public"
    held = store.document_labeller("a/held.md", "rag-org")
    assert (held["access_tier"], held["labelled_by"]) == (EC, "person:@rev:site")
    again = label_backfill.run(store)
    assert again["counts"] == {"tighten": 0, "record": 0, "unchanged": 4}


def test_bf_3_the_report_names_no_path(store):
    assert "public.md" not in json.dumps(label_backfill.run(store))


def test_bf_4_the_skill_is_dry_run_by_default_and_the_verb_reaches_it(store, monkeypatch):
    from axiom.extensions.builtins.data_platform import skills
    from axiom.extensions.builtins.data_platform.skills import label_backfill as skill

    monkeypatch.setattr(skill, "_open_store", lambda params: store)
    result = skill.run({}, None)
    assert result.ok and result.value["applied"] is False
    assert "dry run" in " ".join(result.actions_taken)
    assert skills._SKILLS["label_backfill"] is skill.run

    from axiom.extensions.builtins.data_platform.commands import cli

    parser = cli._parser()
    args = parser.parse_args(["label-backfill", "--corpus", "rag-secret"])
    assert args.verb == "label-backfill" and args.corpus == "rag-secret" and args.apply is False
