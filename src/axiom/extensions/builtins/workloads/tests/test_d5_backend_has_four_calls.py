# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-297 D5: an isolation backend is four calls, and a fake of it can be scripted."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime

import pytest

from axiom.agents.runs import RunHandle, RunState, new_run_id
from axiom.extensions.builtins.workloads import (
    Backend,
    BackendHandle,
    BackendState,
    FakeBackend,
    NotFinished,
    UnknownHandle,
)

NOW = datetime(2030, 1, 1, tzinfo=UTC)


def _run() -> RunHandle:
    return RunHandle(
        id=new_run_id(),
        capability="build.job",
        principal="@rivet:example-org",
        state=RunState.SUBMITTED,
        created_at=NOW,
        updated_at=NOW,
    )


def test_d5_the_interface_is_exactly_four_calls():
    public = sorted(n for n in vars(Backend) if not n.startswith("_"))
    assert public == ["cancel", "collect", "poll", "submit"]


def test_d5_backend_states_and_the_handle():
    assert {s.value for s in BackendState} == {
        "queued", "running", "finished", "failed", "cancelled", "lost",
    }
    assert {s for s in BackendState if s.terminal} == {
        BackendState.FINISHED, BackendState.FAILED, BackendState.CANCELLED,
    }
    names = {f.name for f in dataclasses.fields(BackendHandle)}
    assert names == {"backend", "job_id", "run_id"}
    # A backend never holds a credential: the handle has nowhere to put one.
    assert not names & {"token", "credential", "secret", "key"}


def test_d5_the_fake_satisfies_the_interface_and_a_stranger_does_not():
    assert isinstance(FakeBackend(), Backend)

    class OnlySubmits:
        def submit(self, run):
            return None

    assert not isinstance(OnlySubmits(), Backend)


def test_d5_the_fake_records_every_call_and_follows_its_script():
    fake = FakeBackend(
        script=[BackendState.QUEUED, BackendState.RUNNING, BackendState.FINISHED],
        outputs={"log": "pointer://logs/1"},
    )
    run = _run()
    handle = fake.submit(run)
    assert handle.run_id == run.id and handle.job_id and handle.backend == "fake"
    assert [fake.poll(handle) for _ in range(4)] == [
        BackendState.QUEUED, BackendState.RUNNING, BackendState.FINISHED, BackendState.FINISHED,
    ]
    assert fake.collect(handle) == {"log": "pointer://logs/1"}
    assert [c.name for c in fake.calls] == ["submit", "poll", "poll", "poll", "poll", "collect"]
    assert fake.calls[0].run_id == run.id


def test_d5_a_queue_is_not_a_failure_and_a_failure_is_one():
    fake = FakeBackend(script=[BackendState.QUEUED, BackendState.QUEUED, BackendState.FAILED])
    handle = fake.submit(_run())
    assert fake.poll(handle) is BackendState.QUEUED
    assert not fake.poll(handle).terminal
    assert fake.poll(handle) is BackendState.FAILED


def test_d5_a_lost_job_is_found_again_from_its_recorded_id_and_never_submitted_twice():
    fake = FakeBackend(
        script=[BackendState.RUNNING, BackendState.LOST, BackendState.RUNNING, BackendState.FINISHED]
    )
    run = _run()
    handle = fake.submit(run)
    assert fake.poll(handle) is BackendState.RUNNING
    assert fake.poll(handle) is BackendState.LOST
    # After a restart only the recorded ids remain.
    recorded = BackendHandle(backend=handle.backend, job_id=handle.job_id, run_id=handle.run_id)
    assert fake.poll(recorded) is BackendState.RUNNING
    assert fake.poll(recorded) is BackendState.FINISHED
    assert fake.submit(run) == handle  # the same run is the same job
    assert fake.submitted == 1


def test_d5_cancel_stops_a_job_and_leaves_a_finished_one_alone():
    fake = FakeBackend(script=[BackendState.RUNNING])
    handle = fake.submit(_run())
    fake.cancel(handle)
    assert fake.poll(handle) is BackendState.CANCELLED
    done = FakeBackend(script=[BackendState.FINISHED])
    finished = done.submit(_run())
    assert done.poll(finished) is BackendState.FINISHED
    done.cancel(finished)
    assert done.poll(finished) is BackendState.FINISHED


def test_d5_outputs_are_collected_only_from_a_finished_job():
    fake = FakeBackend(script=[BackendState.RUNNING, BackendState.FINISHED], outputs={"a": 1})
    handle = fake.submit(_run())
    fake.poll(handle)
    with pytest.raises(NotFinished):
        fake.collect(handle)
    fake.poll(handle)
    assert fake.collect(handle) == {"a": 1}


def test_d5_a_handle_the_backend_never_issued_is_refused():
    fake = FakeBackend()
    stranger = BackendHandle(backend="fake", job_id="fake-999", run_id=new_run_id())
    for call in (fake.poll, fake.cancel, fake.collect):
        with pytest.raises(UnknownHandle):
            call(stranger)


def test_d5_one_script_per_run_when_asked():
    fake = FakeBackend(script=[BackendState.RUNNING])
    slow, quick = _run(), _run()
    fake.script_for(quick.id, [BackendState.FINISHED])
    assert fake.poll(fake.submit(slow)) is BackendState.RUNNING
    assert fake.poll(fake.submit(quick)) is BackendState.FINISHED
