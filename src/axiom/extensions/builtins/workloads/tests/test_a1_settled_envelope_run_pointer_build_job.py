# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The three things slice A1 settles first: the offer envelope (ADR-297 D2), the run's
pointer back to its workload (D1), and the fields of ``build.job`` (D8)."""

from __future__ import annotations

import ast
import dataclasses
from datetime import timedelta
from pathlib import Path

import jsonschema
import pytest

import axiom.extensions.builtins.workloads as workloads
from axiom.agents.runs import RunHandle, RunManager, RunState
from axiom.extensions.builtins.agents.a2a import vocabulary
from axiom.extensions.builtins.agents.a2a.vocabulary import WorkOffer
from axiom.extensions.builtins.workloads import (
    ENVELOPE_TYPE,
    ENVELOPE_VERSION,
    EnvelopeError,
    OfferEnvelope,
    body_digest,
    canonical_body,
    declared_kinds,
    envelope_from_document,
    envelope_to_document,
    offer_from_text,
    offer_to_body,
    run_factory,
)
from axiom.extensions.builtins.workloads.envelope import thaw

from .a1_support import BUILD_INPUTS, NOW, Bench, envelope, needs

ROOT = Path(workloads.__file__).parent


# ---- (a) the offer envelope -------------------------------------------------


def test_d2_the_envelope_carries_a_work_offer_and_what_rule_5_needs_beside_it():
    env = envelope(deadline=NOW + timedelta(hours=1), priority="normal")
    assert isinstance(env.offer, WorkOffer)
    names = {f.name for f in dataclasses.fields(OfferEnvelope)}
    assert {
        "offer", "kind", "inputs", "deadline", "priority", "idempotency_key", "origin", "owner", "needs",
    } <= names
    with pytest.raises(dataclasses.FrozenInstanceError):
        env.kind = "build.batch"  # type: ignore[misc]
    with pytest.raises(TypeError):
        env.inputs["repository"] = "example-org/other"  # type: ignore[index]


def test_d2_the_a2a_work_offer_is_not_changed():
    # Changing it needs an amendment to ADR-276; the envelope travels beside it.
    assert [f.name for f in dataclasses.fields(vocabulary.WorkOffer)] == [
        "to", "title", "body", "tier", "scope", "context_id",
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"origin": ""},
        {"idempotency_key": ""},
        {"kind": ""},
        {"priority": "urgent"},
        {"deadline": NOW.replace(tzinfo=None)},
        {"owner": "@pat:example-org"},
    ],
)
def test_d2_a_malformed_envelope_is_refused_when_it_is_made(change):
    with pytest.raises(EnvelopeError):
        envelope(**change)
    envelope()  # the negative control: the same envelope without the change is made


def test_d2_the_envelope_rides_the_offer_body_as_a_typed_versioned_document():
    env = envelope(deadline=NOW + timedelta(hours=1))
    doc = envelope_to_document(env)
    assert doc["type"] == ENVELOPE_TYPE and doc["version"] == ENVELOPE_VERSION
    assert envelope_from_document(doc) == env
    body = offer_to_body(env)
    # As the in-memory provider delivers an offer: the title, a blank line, the body.
    assert offer_from_text(f"{env.offer.title}\n\n{body}") == env
    assert offer_from_text(body) == env


@pytest.mark.parametrize(
    "text",
    ["please build this", '{"type": "something.else", "version": 1}', '{"type": "%s", "version": 99}' % ENVELOPE_TYPE],
)
def test_d2_text_that_is_not_an_envelope_of_a_known_version_is_refused(text):
    with pytest.raises(EnvelopeError):
        offer_from_text(text)


def test_rule5_the_canonical_body_ignores_key_order_and_changes_with_content():
    a = envelope(inputs=dict(BUILD_INPUTS))
    b = envelope(inputs=dict(reversed(list(BUILD_INPUTS.items()))))
    assert canonical_body(a) == canonical_body(b) and body_digest(a) == body_digest(b)
    c = envelope(inputs={**BUILD_INPUTS, "job": "lint"})
    assert body_digest(c) != body_digest(a)
    assert body_digest(envelope(needs=needs(reach=workloads.Reach.SITE))) != body_digest(a)


# ---- (b) the run's pointer back ---------------------------------------------


def test_d1_the_run_record_has_an_optional_workload_id_that_defaults_to_none():
    field = {f.name: f for f in dataclasses.fields(RunHandle)}["workload_id"]
    assert field.default is None
    handle = RunHandle(
        id="run_x", capability="c", principal="@pat:example-org", state=RunState.SUBMITTED,
        created_at=NOW, updated_at=NOW,
    )
    assert handle.workload_id is None and handle.to_dict()["workload_id"] is None


def test_d1_admission_writes_each_record_s_id_on_the_other():
    bench = Bench()
    result = bench.admit(envelope())
    run = bench.runs.get(result.workload.run_id)
    assert run is not None and run.workload_id == result.workload.id
    assert bench.store.by_run(run.id).workload.id == result.workload.id


def test_d1_a_run_made_for_a_workload_is_not_agent_backed_and_needs_no_token():
    manager = RunManager()
    bench = Bench()
    workload = bench.admit(envelope()).workload
    run = run_factory(manager)(workload)
    assert run.workload_id == workload.id and run.capability == "build.job" and run.budget is None
    # The negative control: an agent-backed run with no token is still refused.
    assert not manager.submit("some.skill", principal="@pat:example-org").ok


# ---- (c) build.job ----------------------------------------------------------


def test_d8_build_job_inputs_are_what_a_forge_s_queued_job_carries():
    job = declared_kinds().get("build.job")
    assert set(job.input_schema["required"]) == {
        "repository", "repository_private", "run_id", "job_id", "job", "head_sha",
        "head_repository", "fork", "labels",
    }
    assert {"run_attempt", "size"} <= set(job.input_schema["properties"])
    jsonschema.validate(dict(BUILD_INPUTS), thaw(job.input_schema))
    for missing in ("run_id", "head_repository", "fork", "labels"):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({k: v for k, v in BUILD_INPUTS.items() if k != missing}, thaw(job.input_schema))
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**BUILD_INPUTS, "commit": "abc"}, thaw(job.input_schema))


def test_d8_build_job_outputs_name_the_conclusion_and_the_runner_that_took_the_job():
    job = declared_kinds().get("build.job")
    assert set(job.output_schema["required"]) == {"conclusion", "runner_name"}
    jsonschema.validate({"conclusion": "success", "runner_name": "runner-1"}, thaw(job.output_schema))
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"conclusion": "green", "runner_name": "runner-1"}, thaw(job.output_schema))


# ---- what A1 is --------------------------------------------------------------

#: The modules that decide. They stay pure: no process, connection, clock, file or database.
DECISION_MODULES = ("admission", "afford", "envelope", "joins", "queue", "receipts", "store")
FORBIDDEN = {
    "subprocess", "socket", "http", "urllib", "requests", "httpx", "asyncio", "threading",
    "multiprocessing", "sqlite3", "sqlalchemy", "os", "shutil", "pathlib", "time",
}


def test_a1_the_modules_that_decide_import_nothing_that_acts():
    for name in DECISION_MODULES:
        tree = ast.parse((ROOT / f"{name}.py").read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            for imported in names:
                assert imported.split(".")[0] not in FORBIDDEN, f"{name}.py imports {imported}"


def test_a1_the_spec_records_what_was_settled():
    spec = (ROOT / "docs" / "spec.md").read_text()
    assert "## Settled in A1" in spec
    for topic in ("offer envelope", "pointer back", "`build.job`"):
        assert topic in spec
