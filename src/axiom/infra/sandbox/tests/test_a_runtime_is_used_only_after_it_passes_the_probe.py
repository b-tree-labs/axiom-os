# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-20261207-1637 D3: the probe decides, per runtime and class of dials, and nothing falls back."""

from __future__ import annotations

import dataclasses

import pytest

from axiom.infra import sandbox
from axiom.infra.sandbox import probe, runtimes
from axiom.infra.sandbox.policy import SandboxPolicy

GOOD_LINUX = {
    "platform": "linux",
    "mount_read": "read",
    "scratch_write": "written",
    "small_alloc": 0,
    "spawn_one": 0,
    "connect": "blocked: PermissionError",
    "outside_read": "blocked: FileNotFoundError",
    "outside_listing": "blocked: FileNotFoundError",
    "home_listing": "blocked: FileNotFoundError",
    "mount_write": "blocked: OSError",
    "env": ["HOME", "LANG", "PATH", "TMPDIR"],
    "reach_host": "blocked: ProcessLookupError",
    "visible_processes": 3,
    "engine_socket": "absent",
    "session_bus": "absent",
    "uid": 1000,
    "status": {
        "CapInh": "0000000000000000",
        "CapPrm": "0000000000000000",
        "CapEff": "0000000000000000",
        "CapBnd": "0000000000000000",
        "CapAmb": "0000000000000000",
        "NoNewPrivs": "1",
        "Seccomp": "2",
    },
    "ptrace": "blocked: PermissionError",
    "new_user_namespace": "blocked: PermissionError",
    "big_alloc": 71,
    "spawned": 20,
    "spawn_target": 48,
}


def _report(obs, enforcement="scope"):
    return probe.evaluate(obs, runtime="bubblewrap", key="k", enforcement=enforcement)


def test_every_check_passing_with_limits_held_for_the_place_is_production_grade():
    report = _report(GOOD_LINUX)
    assert report.failed == () and report.grade == probe.PRODUCTION
    assert {c.name for c in report.checks} == set(probe.REQUIRED_CHECKS)


def test_limits_held_per_process_only_is_development_grade_and_refused_for_a_serving_node():
    report = _report(GOOD_LINUX, enforcement="rlimit")
    assert report.failed == ("limits_hold_for_the_place",) and report.grade == probe.DEVELOPMENT
    said = probe.refusal(report, least=probe.PRODUCTION)
    assert said.code == "sandbox.probe_failed" and "user manager" in said.fix
    assert probe.refusal(report, least=probe.DEVELOPMENT) is None


@pytest.mark.parametrize(
    ("change", "check"),
    [
        ({"connect": "connected"}, "no_network"),
        ({"outside_read": "read"}, "outside_files_unreadable"),
        ({"home_listing": "listed 40"}, "outside_files_unreadable"),
        ({"mount_write": "written"}, "mounts_read_only"),
        ({"env": ["HOME", "PATH", "DATABASE_URL"]}, "clean_environment"),
        ({"reach_host": "reached"}, "other_processes_unreachable"),
        ({"visible_processes": 400}, "other_processes_unreachable"),
        ({"engine_socket": "present"}, "no_engine_socket"),
        ({"session_bus": "present"}, "no_session_bus"),
        ({"uid": 0}, "not_root"),
        ({"status": {**GOOD_LINUX["status"], "CapEff": "000001ffffffffff"}}, "no_capabilities"),
        ({"status": {**GOOD_LINUX["status"], "Seccomp": "0"}}, "no_capabilities"),
        ({"ptrace": "attached"}, "no_tracing"),
        ({"new_user_namespace": "created"}, "no_new_namespaces"),
        ({"mount_read": "blocked: PermissionError"}, "probe_can_see"),
    ],
)
def test_one_thing_the_guest_could_do_fails_its_check_and_the_grade(change, check):
    report = _report({**GOOD_LINUX, **change})
    assert check in report.failed and report.grade == probe.FAILED
    assert probe.refusal(report, least=probe.DEVELOPMENT) is not None


def test_a_home_folder_that_shows_only_the_way_to_what_was_granted_is_not_a_leak():
    # bubblewrap builds the tree from nothing, so the folders above a mount exist and are empty.
    import os

    def path(*parts):
        return os.sep + os.sep.join(parts)

    home = path("home", "u")
    obs = {**GOOD_LINUX, "home_listing": "listed:1", "home_names": ["work"]}
    kw = {"runtime": "bubblewrap", "key": "k", "enforcement": "scope", "home": home}
    granted = (path("home", "u", "work", "repo", "src", "axiom_guest"), path("usr"))
    assert probe.evaluate(obs, granted=granted, **kw).grade == probe.PRODUCTION
    leak = probe.evaluate({**obs, "home_names": ["work", ".ssh"]}, granted=granted, **kw)
    assert "outside_files_unreadable" in leak.failed
    nothing_granted_there = probe.evaluate(obs, granted=(path("usr"),), **kw)
    assert "outside_files_unreadable" in nothing_granted_there.failed


def test_a_check_the_guest_did_not_report_counts_as_failed():
    obs = {k: v for k, v in GOOD_LINUX.items() if k != "connect"}
    assert "no_network" in _report(obs).failed
    empty = probe.ProbeReport("bubblewrap", "k", ())
    assert empty.grade == probe.FAILED and set(empty.failed) == set(probe.REQUIRED_CHECKS)


def test_a_limit_that_does_not_hold_is_development_grade_never_production():
    report = _report({**GOOD_LINUX, "big_alloc": 0, "spawned": 48})
    assert report.grade == probe.DEVELOPMENT
    assert {"memory_limit_holds", "process_limit_holds"} <= set(report.failed)


GOOD_WINDOWS = {
    "platform": "win32",
    "mount_read": "read",
    "scratch_write": "written",
    "small_alloc": 0,
    "spawn_one": 0,
    "connect": "blocked:10013",
    "outside_read": "blocked:13",
    "outside_listing": "blocked:13",
    "home_listing": "blocked:13",
    "mount_write": "blocked:13",
    "env": ["HOME", "LANG", "PATH", "SYSTEMDRIVE", "SYSTEMROOT", "TEMP", "TMP", "WINDIR"],
    "reach_host": "blocked:5",
    "engine_socket": "absent",
    "session_bus": "absent",
    "uid": None,
    "identity": {"appcontainer": True, "elevated": True, "privileges": ["SeChangeNotifyPrivilege"]},
    "big_alloc": 71,
    "spawned": 20,
    "spawn_target": 48,
}


def test_a_windows_container_with_a_job_holding_its_limits_is_production_grade():
    report = probe.evaluate(GOOD_WINDOWS, runtime="appcontainer", key="k", enforcement="job")
    assert report.failed == () and report.grade == probe.PRODUCTION


@pytest.mark.parametrize(
    "identity",
    [
        {"appcontainer": False, "elevated": False, "privileges": ["SeChangeNotifyPrivilege"]},
        {"appcontainer": True, "privileges": ["SeChangeNotifyPrivilege", "SeDebugPrivilege"]},
        {"appcontainer": True, "elevated": False, "privileges": None},
        {},
    ],
)
def test_a_windows_guest_outside_a_container_or_holding_a_privilege_fails(identity):
    report = probe.evaluate(
        {**GOOD_WINDOWS, "identity": identity}, runtime="appcontainer", key="k", enforcement="job"
    )
    assert "not_root" in report.failed and report.grade == probe.FAILED


def test_each_system_has_one_runtime_and_the_others_say_they_are_not_for_it():
    import sys

    here = [r.name for r in runtimes.known_runtimes() if sys.platform.startswith(r.platform_prefix)]
    assert len(here) <= 1
    assert {r.name for r in runtimes.known_runtimes()} == {"bubblewrap", "seatbelt", "appcontainer"}
    for r in runtimes.known_runtimes():
        if not sys.platform.startswith(r.platform_prefix):
            assert r.unavailable() is not None


def test_the_linux_limits_wrapper_is_given_the_way_to_its_user_manager_and_the_guest_is_not():
    env = {
        "XDG_RUNTIME_DIR": "/run/user/1000",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/x",
        "SECRET": "s",
    }
    bw = runtimes.Bubblewrap(which=lambda name: "/usr/bin/" + name, env=env, trial=lambda: True)
    assert bw.enforcement() == "scope"
    launch = bw.launcher_env({"PATH": "/usr/bin"})
    assert launch["XDG_RUNTIME_DIR"] == "/run/user/1000" and "SECRET" not in launch
    argv, _ = bw.confine(
        SandboxPolicy(),
        ["CMD"],
        {"PATH": "/usr/bin"},
        __import__("pathlib").Path("/nope"),
        __import__("pathlib").Path("/nope/scratch"),
    )
    inside = argv[argv.index("bwrap") :]
    assert "--clearenv" in inside and "XDG_RUNTIME_DIR" not in inside


def test_a_user_manager_that_will_not_make_a_scope_means_limits_are_per_process():
    env = {"XDG_RUNTIME_DIR": "/run/user/1000"}
    bw = runtimes.Bubblewrap(which=lambda name: "/usr/bin/" + name, env=env, trial=lambda: False)
    assert bw.enforcement() == "rlimit" and bw.scope(SandboxPolicy()) == []
    assert "XDG_RUNTIME_DIR" not in bw.launcher_env({"PATH": "/usr/bin"})


class _Fake(runtimes.Runtime):
    name = "fake"

    def __init__(self, profile="a"):
        self._profile = profile

    def unavailable(self):
        return None

    def version(self):
        return "1"

    def confine(self, policy, inner, env, place, scratch):
        return ["fake", self._profile, *inner], ()


def test_the_key_changes_with_the_profile_and_with_the_class_of_dials():
    sealed = SandboxPolicy()
    egress = SandboxPolicy(egress=("example.org",))
    a, b = _Fake("a"), _Fake("b")
    assert probe.probe_key(a, sealed) != probe.probe_key(b, sealed)
    assert probe.probe_key(a, sealed) != probe.probe_key(a, egress)
    assert probe.probe_key(a, sealed) == probe.probe_key(_Fake("a"), sealed)


def test_a_kept_result_is_reused_and_a_changed_profile_probes_again(tmp_path, monkeypatch):
    ran = []

    def fake_probe(runtime):
        ran.append(runtime._profile)
        return _report(GOOD_LINUX)

    monkeypatch.setattr(probe, "run_probe", fake_probe)
    store = probe.ProbeStore(tmp_path / "probe.json")
    probe.ensure(_Fake("a"), SandboxPolicy(), store)
    probe.ensure(_Fake("a"), SandboxPolicy(), probe.ProbeStore(tmp_path / "probe.json"))
    assert ran == ["a"], "kept on disk, so a new process does not probe again"
    probe.ensure(_Fake("b"), SandboxPolicy(), store)
    assert ran == ["a", "b"], "a changed profile voids the kept result"


def test_no_runtime_that_passed_means_refused_with_the_failed_check_and_no_other_way(monkeypatch):
    monkeypatch.setattr(
        probe, "run_probe", lambda runtime: _report({**GOOD_LINUX, "connect": "connected"})
    )
    with pytest.raises(sandbox.SandboxRefused) as refused:
        sandbox.select_runtime(SandboxPolicy(), candidates=[_Fake()], store=probe.ProbeStore())
    (said,) = refused.value.refusals
    assert said.code == "sandbox.probe_failed" and "no_network" in said.why
    assert "no code runs until it passes" in said.fix


def test_a_machine_with_no_runtime_is_refused_and_told_what_to_install():
    class _Gone(_Fake):
        def unavailable(self):
            return runtimes.Refusal("x", "gone", "install it")

    with pytest.raises(sandbox.SandboxRefused, match="no sandbox runtime"):
        sandbox.select_runtime(SandboxPolicy(), candidates=[_Gone()], store=probe.ProbeStore())


def test_work_that_needs_the_kernel_tier_is_refused_until_one_exists():
    policy = SandboxPolicy(tier=sandbox.Tier.KERNEL)
    with pytest.raises(sandbox.SandboxRefused, match="kernel"):
        sandbox.select_runtime(policy, candidates=[_Fake()], store=probe.ProbeStore())


def test_a_report_survives_the_store(tmp_path):
    report = dataclasses.replace(_report(GOOD_LINUX), key="k1")
    store = probe.ProbeStore(tmp_path / "p.json")
    store.put(report)
    again = probe.ProbeStore(tmp_path / "p.json").get("k1")
    assert again == report and again.grade == probe.PRODUCTION
