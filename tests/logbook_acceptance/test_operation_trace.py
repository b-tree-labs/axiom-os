# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""One operation's trail across the lanes, and ``log platform trace`` (ADR-292 D1, D2).

The journal row for an entry carries the operation's ids in its reference (ids only, never
content), the journal can be asked for the rows of one id, and ``log platform trace <id>`` says so
in one verb. Nothing is copied: the rows are references and the verb shows them.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from axiom.extensions.builtins.log import cli as platform_cli  # noqa: E402
from axiom.infra import trace  # noqa: E402

from .test_j1 import bus, caller, ctx, journal_db, live, rows, signed  # noqa: E402,F401


def test_op_b1_the_row_of_an_entry_carries_its_operation_ids(live, node_signer, journal_db):  # noqa: F811
    """LOG-OP-B1: ids from the record are in the journal row's reference, nothing else added."""
    trace.set_trace("t-1111111111111111")
    with trace.session_scope("sess-7"):
        signed(node_signer)
    trace.set_trace("")
    row = [r for r in rows(lanes=["attestations"]) if r["subject"].endswith(".signed")][0]
    assert row["ref"]["trace_id"] == "t-1111111111111111"
    assert row["ref"]["session_id"] == "sess-7"
    assert "chain_id" not in row["ref"]


def test_op_b2_the_journal_answers_for_one_operation(live, node_signer, journal_db):  # noqa: F811
    """LOG-OP-B2: asking for one id returns the rows that carry it and no others."""
    trace.set_trace("t-2222222222222222")
    signed(node_signer)
    trace.set_trace("t-3333333333333333")
    signed(node_signer)
    trace.set_trace("")
    mine = rows(operation="t-2222222222222222")
    assert [r["ref"]["trace_id"] for r in mine] == ["t-2222222222222222"]
    assert rows(operation="t-nothing") == []


def test_op_b3_log_platform_trace_is_a_verb_with_a_skill():
    """LOG-OP-B3: the verb is declared with its skill, as every platform verb is (ADR-056)."""
    assert platform_cli.SKILL_FOR_VERB["trace"] == "log.trace"
    parser = platform_cli.get_parser()
    assert parser.parse_args(["trace", "t-1"]).trace_id == "t-1"


def test_op_b4_the_trace_skill_returns_the_trail(live, node_signer, journal_db, tmp_path):  # noqa: F811
    """LOG-OP-B4: ``log.trace`` is the journal's rows for the id, newest first, with their links."""
    from axiom.extensions.builtins.log.skills import platform

    trace.set_trace("t-4444444444444444")
    signed(node_signer)
    trace.set_trace("")
    result = platform.trace({"trace_id": "t-4444444444444444"}, ctx(tmp_path))
    assert result.ok
    assert [r["ref"]["trace_id"] for r in result.value["rows"]] == ["t-4444444444444444"]
    assert result.value["rows"][0]["link"]


def test_op_b5_the_trace_skill_refuses_an_empty_id(tmp_path):
    """LOG-OP-B5: no id is a refusal that says what to give, never everything."""
    from axiom.extensions.builtins.log.skills import platform

    result = platform.trace({"trace_id": "  "}, None)
    assert not result.ok and "id" in result.errors[0]
