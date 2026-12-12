# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-20261207-1637 slice 1: a real sandbox on whatever runtime this machine has.

These rows start real confined processes. They are skipped where the machine has no runtime
(a CI runner without bubblewrap), which is a gap the build order names: the Linux runtime
is proven on a machine that has it.
"""

from __future__ import annotations

import os
import textwrap

import pytest

from axiom.infra import sandbox
from axiom.infra.sandbox import probe, runtimes
from axiom.infra.sandbox.policy import Limits, Mount, SandboxPolicy

_AVAILABLE = [r for r in runtimes.known_runtimes() if r.unavailable() is None]
#: Set on the per-system CI lane: there, a machine with no runtime is a failure, not a skip.
_REQUIRED = os.environ.get("AXIOM_SANDBOX_REQUIRE_RUNTIME") == "1"
#: The grade the lane's system must reach (``production`` where limits hold for the place).
_EXPECT_GRADE = os.environ.get("AXIOM_SANDBOX_EXPECT_GRADE", "")
pytestmark = pytest.mark.skipif(
    not _AVAILABLE and not _REQUIRED, reason="no sandbox runtime on this machine"
)


def _lines(report):
    return "\n".join(
        f"{'ok  ' if c.passed else 'FAIL'} {c.name}: {c.observed}" for c in report.checks
    ) + (f"\nnote: {report.note}" if report.note else "")


def test_this_system_has_a_runtime():
    why = [r.unavailable().why for r in runtimes.known_runtimes() if r.unavailable() is not None]
    assert _AVAILABLE, f"no sandbox runtime on this system: {why}"


def test_this_system_reaches_the_grade_its_lane_expects(store):
    if not _EXPECT_GRADE:
        pytest.skip("no grade is expected outside the per-system lane")
    report = probe.ensure(_AVAILABLE[0], SandboxPolicy(), store)
    print(_lines(report))
    assert report.grade == _EXPECT_GRADE, _lines(report)


KIT = """
from axiom_guest import DerivedEvent, normalizer, transform

@normalizer("example/frame-v1")
def rows(record):
    if record.get("bad"):
        raise ValueError("no value")
    return [{"channel": "level", "value": record["v"] * 2}]

@transform("high", version="1", roles=("level",))
def derive(reader, start, end, state, params):
    got = reader.readings(reader.channels("level"), start, end)
    over = [t for t, v in zip(got["ts"], got["value"]) if v > 5]
    return [DerivedEvent(start=over[0], end=None, kind="high")], {"n": len(over)}

@transform("reach", version="1")
def reach(reader, start, end, state, params):
    return [], {"got": reader._channel.call("vault.read", {"name": "anything"})}

@transform("spin", version="1")
def spin(reader, start, end, state, params):
    while True:
        pass
"""

SPAN = {"start": "2026-01-01T00:00:00+00:00", "end": "2026-01-02T00:00:00+00:00"}
SERVED = {
    "reader.roles": lambda: {"level": ["tank.level"]},
    "reader.readings": lambda channels, start, end: {
        "ts": ["2026-01-01T00:00:00+00:00", "2026-01-01T00:00:01+00:00"],
        "channel": channels * 2,
        "value": [1.0, 9.0],
    },
}


@pytest.fixture(scope="module")
def store():
    return probe.ProbeStore()


@pytest.fixture
def kit(tmp_path):
    folder = tmp_path / "kit"
    folder.mkdir()
    (folder / "kit.py").write_text(textwrap.dedent(KIT))
    return os.path.realpath(folder)


def _open(kit, store, **limits):
    policy = SandboxPolicy(
        limits=Limits(**{"wall_clock_seconds": 30, **limits}), mounts=(Mount("kit", kit),)
    )
    return sandbox.open_session(
        policy,
        [os.path.join(kit, "kit.py")],
        offered=SERVED,
        least=sandbox.DEVELOPMENT,
        store=store,
    )


def test_the_runtime_on_this_machine_confines_files_network_and_environment(store):
    report = probe.ensure(_AVAILABLE[0], SandboxPolicy(), store)
    confinement = set(probe.REQUIRED_CHECKS) - set(probe.LIMIT_CHECKS)
    assert not (set(report.failed) & confinement), _lines(report)
    assert report.grade in (probe.PRODUCTION, probe.DEVELOPMENT)


def _loosened(runtime):
    """The runtime with one wall taken down, and the check that must then fail."""
    if runtime.name == "seatbelt":

        class Loose(runtimes.Seatbelt):
            name = "seatbelt-loose"

            def profile(self, policy, scratch):
                return super().profile(policy, scratch) + "(allow network*)\n"

        return Loose(), "no_network"
    if runtime.name == "bubblewrap":

        class Loose(runtimes.Bubblewrap):
            name = "bubblewrap-loose"

            def confine(self, policy, inner, env, place, scratch):
                argv, extra = super().confine(policy, inner, env, place, scratch)
                return [a for a in argv if a != "--unshare-net"], extra

        return Loose(), "no_network"

    from axiom.infra.sandbox.windows import AppContainer

    class Loose(AppContainer):
        name = "appcontainer-loose"
        mount_rights = "M"

    return Loose(), "mounts_read_only"


def test_a_loosened_runtime_fails_its_check_and_is_refused():
    # The negative control: if the probe passed a runtime with a wall down, a pass would mean nothing.
    loose, check = _loosened(_AVAILABLE[0])
    report = probe.run_probe(loose)
    assert check in report.failed and report.grade == probe.FAILED, _lines(report)
    with pytest.raises(sandbox.SandboxRefused, match=check):
        sandbox.select_runtime(
            SandboxPolicy(),
            least=sandbox.DEVELOPMENT,
            candidates=[loose],
            store=probe.ProbeStore(),
        )


def test_a_kit_normalizes_and_derives_inside_the_sandbox(kit, store):
    with _open(kit, store) as session:
        assert session.guest["normalizers"] == ["example/frame-v1"]
        got = session.call(
            "normalize", {"ref": "example/frame-v1", "records": [{"v": 2}, {"bad": 1}]}
        )
        assert got["results"] == [
            {"rows": [{"channel": "level", "value": 4}]},
            {"error": "ValueError: no value"},
        ]
        derived = session.call("derive", {"name": "high", **SPAN})
        assert derived["state"] == {"n": 1} and derived["events"][0]["end"] is None


def test_a_guest_that_asks_for_something_not_offered_is_told_no_and_the_session_goes_on(kit, store):
    with _open(kit, store) as session:
        with pytest.raises(sandbox.GuestFailed, match="vault.read"):
            session.call("derive", {"name": "reach", **SPAN})
        assert session.call("guest.describe")["normalizers"] == ["example/frame-v1"]


def test_a_guest_that_never_answers_is_ended_by_the_wall_clock_and_its_place_removed(kit, store):
    session = _open(kit, store, wall_clock_seconds=3)
    place, proc = session.child.place, session.child.proc
    with pytest.raises(sandbox.SessionEnded) as ended:
        session.call("derive", {"name": "spin", **SPAN})
    assert ended.value.reason == "wall_clock"
    assert proc.poll() is not None, "the child is dead"
    assert not place.exists(), "its place is gone"
    with pytest.raises(sandbox.SessionEnded, match="closed"):
        session.call("guest.describe")


def test_a_reply_the_node_refuses_ends_the_session(kit, store):
    session = _open(kit, store)

    def shape(result):
        raise ValueError("rows must carry a ts")

    with pytest.raises(sandbox.SessionEnded) as ended:
        session.call("normalize", {"ref": "example/frame-v1", "records": [{"v": 1}]}, check=shape)
    assert ended.value.reason == "reply_refused" and session.child.proc.poll() is not None


def test_closing_a_session_ends_the_child_and_removes_its_place(kit, store):
    session = _open(kit, store)
    place, proc = session.child.place, session.child.proc
    session.close()
    assert proc.poll() is not None and not place.exists()


def test_a_module_outside_the_policys_mounts_is_refused(kit, store, tmp_path):
    stray = tmp_path / "stray.py"
    stray.write_text("x = 1\n")
    policy = SandboxPolicy(mounts=(Mount("kit", kit),))
    with pytest.raises(sandbox.SandboxRefused, match="not inside a mount"):
        sandbox.open_session(policy, [str(stray)], least=sandbox.DEVELOPMENT, store=store)


def test_a_dial_no_runtime_enforces_yet_is_refused_not_ignored(kit, store):
    policy = SandboxPolicy(mounts=(Mount("kit", kit),), egress=("example.org",))
    with pytest.raises(sandbox.SandboxRefused, match="no runtime enforces yet"):
        sandbox.open_session(policy, least=sandbox.DEVELOPMENT, store=store)


def test_a_development_grade_runtime_is_refused_for_a_node_that_serves_others(kit, store):
    report = probe.ensure(_AVAILABLE[0], SandboxPolicy(), store)
    if report.grade == probe.PRODUCTION:
        pytest.skip("this machine holds limits for the place")
    with pytest.raises(sandbox.SandboxRefused, match="production grade"):
        sandbox.open_session(SandboxPolicy(mounts=(Mount("kit", kit),)), store=store)


def test_places_left_by_a_node_process_that_is_gone_are_swept(tmp_path):
    dead = tmp_path / f"{runtimes.PLACE_PREFIX}999999-abc"
    mine = tmp_path / f"{runtimes.PLACE_PREFIX}{os.getpid()}-abc"
    dead.mkdir()
    mine.mkdir()
    assert runtimes.sweep(str(tmp_path)) == [dead.name]
    assert not dead.exists() and mine.exists()
