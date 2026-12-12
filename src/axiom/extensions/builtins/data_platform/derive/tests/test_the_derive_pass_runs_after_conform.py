# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The derive pass runs after conform, in the same lane (ADR-20261207-1924 D4).

No second schedule: the conform-run skill calls it when the pass kept the
change feed. It never runs otherwise, and it never fails the conform pass.
"""

from __future__ import annotations

from axiom.extensions.builtins.data_platform.derive import runner
from axiom.extensions.builtins.data_platform.skills import conform_run
from axiom.infra.skills import SkillResult


def _calls(monkeypatch, outcome=None):
    seen: list[dict] = []

    def fake(**kw):
        seen.append(kw)
        if isinstance(outcome, Exception):
            raise outcome
        return {"ran": True, "feeds": []}

    monkeypatch.setattr(runner, "run_derive", fake)
    return seen


def test_a_pass_that_kept_the_change_feed_is_followed_by_a_derive_pass(monkeypatch, tmp_path):
    seen = _calls(monkeypatch)
    result = SkillResult(ok=True, value={})
    conform_run._derive_after({"change_feed": {"records": 1}}, result, "dsn://x", tmp_path)
    assert seen == [
        {"dsn": "dsn://x", "state_dir": tmp_path, "max_chunks": conform_run.DERIVE_CHUNKS_PER_PASS}
    ]
    assert result.value["derive"] == {"ran": True, "feeds": []}


def test_with_the_flag_off_nothing_runs(monkeypatch, tmp_path):
    seen = _calls(monkeypatch)
    result = SkillResult(ok=True, value={})
    conform_run._derive_after({"rows_changed": 5}, result, "dsn://x", tmp_path)
    assert seen == [] and "derive" not in result.value


def test_a_derive_pass_that_fails_is_reported_and_conform_still_succeeds(monkeypatch, tmp_path):
    _calls(monkeypatch, RuntimeError("no database"))
    result = SkillResult(ok=True, value={})
    conform_run._derive_after({"change_feed": {}}, result, "dsn://x", tmp_path)
    assert result.ok and result.value["derive"]["ran"] is False
    assert "no database" in result.value["derive"]["why"]


def test_the_chunk_budget_can_be_set_for_a_node(monkeypatch, tmp_path):
    seen = _calls(monkeypatch)
    monkeypatch.setenv(conform_run.DERIVE_CHUNKS_ENV, "7")
    conform_run._derive_after({"change_feed": {}}, SkillResult(ok=True, value={}), "d", tmp_path)
    assert seen[0]["max_chunks"] == 7
