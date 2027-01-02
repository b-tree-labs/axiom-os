# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Operation ids on entries (ADR-292 D2, build step 1).

An entry records the ids of the operation that made it (``trace_id``, ``chain_id``,
``session_id``), where the operation has them, in the chained record, so the link verifies and
survives export. The audit chain gains ``trace_id``, so the three sources share one id. Every
shape gains the ids additively: a record made outside any operation carries none and verifies as
before.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from axiom.attest import verify as verify_lib  # noqa: E402
from axiom.attest.chain import verify_chain  # noqa: E402
from axiom.extensions.builtins.attest import service, signing  # noqa: E402
from axiom.extensions.builtins.attest.tests.test_signing import SITE, person  # noqa: E402
from axiom.infra import audit_trail, trace  # noqa: E402

from .test_plain import PLAIN, logs, world, write  # noqa: E402,F401


def test_op_a1_an_entry_written_in_an_operation_records_its_ids(world, logs):  # noqa: F811
    """LOG-OP-A1: trace, session and chain ids bound at write time are in the sealed record."""
    trace.set_trace("t-0123456789abcdef")
    with trace.session_scope("sess-1"), trace.chain_scope("chain-9"):
        rec = write()
    assert rec["operation"] == {
        "trace_id": "t-0123456789abcdef", "chain_id": "chain-9", "session_id": "sess-1",
    }  # fmt: skip
    trace.set_trace("")


def test_op_a2_an_entry_outside_any_operation_carries_none(world, logs):  # noqa: F811
    """LOG-OP-A2: nothing bound, nothing recorded; the record is as it always was."""
    trace.set_trace("")
    assert "operation" not in write()


def test_op_a3_only_the_ids_that_exist_are_recorded(world, logs):  # noqa: F811
    """LOG-OP-A3: a missing id is absent, never a placeholder such as ``no-trace``."""
    trace.set_trace("t-aaaaaaaaaaaaaaaa")
    rec = write()
    assert rec["operation"] == {"trace_id": "t-aaaaaaaaaaaaaaaa"}
    trace.set_trace("")


def test_op_a4_the_ids_are_covered_by_the_chain(world, logs):  # noqa: F811
    """LOG-OP-A4: a record with ids verifies, and an id changed afterwards breaks the chain."""
    trace.set_trace("t-bbbbbbbbbbbbbbbb")
    write()
    trace.set_trace("")
    assert verify_lib.chain(SITE, PLAIN).ok
    rows = [dict(r) for r in service.records(SITE, PLAIN)]
    keys = signing.public_keys()
    assert verify_chain(rows, keys).ok
    rows[-1] = {**rows[-1], "operation": {"trace_id": "t-other"}}
    assert not verify_chain(rows, keys).ok


def test_op_a5_a_supplement_records_its_own_operation(world, logs):  # noqa: F811
    """LOG-OP-A5: the correcting entry names the operation that made the correction."""
    first = write()
    trace.set_trace("t-cccccccccccccccc")
    sup = service.record_supplement(
        site_id=SITE, logbook=PLAIN, target=first["attestation_id"], reason="correction",
        content={"fields": {"text": "corrected"}}, by=person(),
    )  # fmt: skip
    trace.set_trace("")
    assert sup["operation"]["trace_id"] == "t-cccccccccccccccc"
    assert "operation" not in first


def test_op_a6_the_audit_chain_carries_the_trace_id(tmp_path):
    """LOG-OP-A6: an audited call inside a trace records ``trace_id``; one outside records none."""
    trace.set_trace("t-dddddddddddddddd")
    inside = audit_trail.record_invocation(
        state_dir=tmp_path, skill="x.y", params={}, principal="@a", site=None, outcome="ok",
        errors_count=0, key="k",
    )  # fmt: skip
    trace.set_trace("")
    outside = audit_trail.record_invocation(
        state_dir=tmp_path, skill="x.y", params={}, principal="@a", site=None, outcome="ok",
        errors_count=0, key="k",
    )  # fmt: skip
    assert inside["trace_id"] == "t-dddddddddddddddd"
    assert "trace_id" not in outside
    assert audit_trail.verify_chain(audit_trail.audit_path(tmp_path), key="k")


def test_op_a7_a_skill_run_by_the_dispatcher_binds_its_chain():
    """LOG-OP-A7: the chain id is bound for the skill's own body and unbound after."""
    assert trace.bound_chain() == ""
    with trace.chain_scope("c-1"):
        assert trace.bound_chain() == "c-1"
        assert trace.operation_ids().get("chain_id") == "c-1"
    assert trace.bound_chain() == ""
