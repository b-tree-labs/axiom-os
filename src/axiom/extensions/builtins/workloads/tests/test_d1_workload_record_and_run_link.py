# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-297 D1 and ADR-276 rule 5: the workload record, its states, and its link to a run."""

from __future__ import annotations

import dataclasses
import inspect
from datetime import UTC, datetime

import pytest

from axiom.agents.runs import RunState, new_run_id
from axiom.extensions.builtins.agents.a2a.vocabulary import (
    PrincipalRef,
    TaskState,
    WorkOffer,
    parse_principal,
)
from axiom.extensions.builtins.workloads import (
    REASON_HELD,
    REASON_QUEUED,
    RUN_STATE_TO_TASK_STATE,
    TRANSITIONS,
    IllegalWorkloadTransition,
    Workload,
    admit,
    advance,
    new_workload,
    offer_key,
    reject,
    same_offer,
    with_reason,
)
from axiom.extensions.builtins.workloads import record as record_module

OWNER = parse_principal("@pat:example-org")
STEWARD = parse_principal("@rivet:example-org")
OFFER = WorkOffer(to="@rivet:example-org", title="build", body="build the app", tier="write")


def _new(**kw):
    args = dict(
        offer=OFFER,
        kind="build.job",
        owner=OWNER,
        origin="node-a",
        idempotency_key="key-1",
        inputs={"repository": "example-org/app"},
    )
    args.update(kw)
    return new_workload(**args)


def test_d1_the_record_reuses_the_a2a_vocabulary_and_redefines_none_of_it():
    w = _new()
    assert isinstance(w.offer, WorkOffer)
    assert isinstance(w.owner, PrincipalRef)
    assert isinstance(w.state, TaskState)
    for name in ("WorkOffer", "TaskState", "PrincipalRef"):
        defined_here = [
            obj
            for _, obj in inspect.getmembers(record_module, inspect.isclass)
            if obj.__name__ == name and obj.__module__ == record_module.__name__
        ]
        assert not defined_here, f"{name} is redefined in the workloads extension"


def test_d1_the_record_carries_rule_fives_fields_and_the_run_id():
    names = {f.name for f in dataclasses.fields(Workload)}
    assert {
        "id", "kind", "owner", "steward", "origin", "parent", "root", "idempotency_key",
        "state", "admission", "deadline", "priority", "inputs", "outputs", "run_id",
    } <= names


def test_d1_the_record_is_frozen_and_changes_by_replace():
    w = _new()
    with pytest.raises(dataclasses.FrozenInstanceError):
        w.priority = 9  # type: ignore[misc]
    with pytest.raises(TypeError):
        w.inputs["repository"] = "example-org/other"  # type: ignore[index]
    assert dataclasses.replace(w, priority=9).priority == 9
    assert w.priority == 0


def test_d1_ids_are_generated_never_supplied():
    assert "id" not in inspect.signature(new_workload).parameters
    with pytest.raises(TypeError):
        _new(id="wl_mine")
    a, b = _new(), _new()
    assert a.id != b.id and a.id.startswith("wl_")


def test_d1_a_new_workload_is_submitted_with_no_steward_and_no_run():
    w = _new()
    assert w.state is TaskState.SUBMITTED
    assert w.steward is None and w.run_id is None and w.admission is None
    assert w.parent is None and w.root == w.id


def test_d1_a_child_names_its_parent_and_the_root():
    root = _new()
    child = _new(parent=root, idempotency_key="key-2")
    grandchild = _new(parent=child, idempotency_key="key-3")
    assert child.parent == root.id and child.root == root.id
    assert grandchild.parent == child.id and grandchild.root == root.id


def test_d1_origin_and_idempotency_key_identify_an_offer():
    a = _new()
    again = _new()  # the same offer delivered twice
    other_key = _new(idempotency_key="key-9")
    other_node = _new(origin="node-b")
    assert offer_key(a) == ("node-a", "key-1")
    assert same_offer(a, again) and a.id != again.id
    assert not same_offer(a, other_key)
    assert not same_offer(a, other_node)
    with pytest.raises(ValueError):
        _new(idempotency_key="")
    with pytest.raises(ValueError):
        _new(origin="")


def test_d1_admission_creates_the_link_to_a_run():
    run_id = new_run_id()
    w = admit(_new(), steward=STEWARD, admission="receipt-1", run_id=run_id)
    assert w.state is TaskState.WORKING
    assert w.steward == STEWARD and w.admission == "receipt-1" and w.run_id == run_id


def test_d1_admitted_and_queued_is_submitted_with_a_reason_not_a_new_state():
    w = admit(_new(), steward=STEWARD, admission="receipt-1", run_id=new_run_id(), queued=True)
    assert w.state is TaskState.SUBMITTED and w.reason == REASON_QUEUED and w.run_id
    assert advance(w, TaskState.WORKING).reason == ""


def test_d1_held_for_a_person_is_submitted_with_a_reason_not_a_new_state():
    w = with_reason(_new(), REASON_HELD)
    assert w.state is TaskState.SUBMITTED and w.reason == REASON_HELD
    assert {s.value for s in TaskState} == {
        "submitted", "working", "input-required", "auth-required",
        "completed", "failed", "canceled", "rejected",
    }
    with pytest.raises(IllegalWorkloadTransition):
        with_reason(_new(), "waiting")  # not one of the two reasons
    working = admit(_new(), steward=STEWARD, admission="r", run_id=new_run_id())
    with pytest.raises(IllegalWorkloadTransition):
        with_reason(working, REASON_HELD)  # only a submitted workload is held or queued


def test_d1_admission_needs_a_steward_a_receipt_and_a_generated_run_id():
    for bad in (
        dict(steward=None, admission="r", run_id=new_run_id()),
        dict(steward=STEWARD, admission="", run_id=new_run_id()),
        dict(steward=STEWARD, admission="r", run_id=""),
        dict(steward=STEWARD, admission="r", run_id="my-own-id"),
    ):
        with pytest.raises(IllegalWorkloadTransition):
            admit(_new(), **bad)
    admitted = admit(_new(), steward=STEWARD, admission="r", run_id=new_run_id())
    with pytest.raises(IllegalWorkloadTransition):
        admit(admitted, steward=STEWARD, admission="r", run_id=new_run_id())


def test_d1_a_refused_workload_never_has_a_run():
    refused = reject(_new(), "above the target's classification ceiling")
    assert refused.state is TaskState.REJECTED and refused.run_id is None
    assert refused.reason == "above the target's classification ceiling"
    with pytest.raises(IllegalWorkloadTransition):
        reject(_new(), "")  # a refusal names its reason
    queued = admit(_new(), steward=STEWARD, admission="r", run_id=new_run_id(), queued=True)
    with pytest.raises(IllegalWorkloadTransition):
        reject(queued, "too late")  # it has a run: cancel or fail it instead
    with pytest.raises(IllegalWorkloadTransition):
        advance(queued, TaskState.REJECTED, reason="too late")
    with pytest.raises(IllegalWorkloadTransition):
        admit(refused, steward=STEWARD, admission="r", run_id=new_run_id())


def test_d1_the_transition_table_covers_every_state_and_terminal_states_go_nowhere():
    assert set(TRANSITIONS) == set(TaskState)
    for state in TaskState:
        assert (TRANSITIONS[state] == frozenset()) == state.terminal
        assert state not in TRANSITIONS[state]
    assert TRANSITIONS[TaskState.SUBMITTED] == {
        TaskState.WORKING, TaskState.REJECTED, TaskState.CANCELED, TaskState.FAILED,
    }
    assert TRANSITIONS[TaskState.WORKING] == {
        TaskState.INPUT_REQUIRED, TaskState.AUTH_REQUIRED,
        TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELED,
    }


def test_d1_illegal_moves_are_refused():
    w = _new()
    with pytest.raises(IllegalWorkloadTransition):
        advance(w, TaskState.COMPLETED)  # nothing completes without being admitted
    with pytest.raises(IllegalWorkloadTransition):
        advance(w, TaskState.WORKING)  # working only through admit(), which names the run
    done = advance(admit(w, steward=STEWARD, admission="r", run_id=new_run_id()), TaskState.COMPLETED)
    for state in TaskState:
        with pytest.raises(IllegalWorkloadTransition):
            advance(done, state)


def test_d1_every_run_state_has_one_workload_state():
    assert set(RUN_STATE_TO_TASK_STATE) == set(RunState)
    assert RUN_STATE_TO_TASK_STATE[RunState.CANCELLED] is TaskState.CANCELED
    assert RUN_STATE_TO_TASK_STATE[RunState.INPUT_NEEDED] is TaskState.INPUT_REQUIRED
    for run_state, task_state in RUN_STATE_TO_TASK_STATE.items():
        assert run_state.terminal == task_state.terminal


def test_d1_a_deadline_is_a_time_with_a_zone():
    assert _new(deadline=datetime(2030, 1, 1, tzinfo=UTC)).deadline.tzinfo is not None
    with pytest.raises(ValueError):
        _new(deadline=datetime(2030, 1, 1))
