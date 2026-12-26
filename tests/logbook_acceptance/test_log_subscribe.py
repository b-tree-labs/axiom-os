# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Log subscriptions (ADR-292 D6, build step 5).

An extension declares ``kind = "log_subscription"``; the platform calls its skill for each new
entry the extension may read, in order, at least once, from a cursor it keeps, reading through
the log's door with the one access check for the extension's identity.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("fastapi")

from axiom.extensions.builtins.attest import registry  # noqa: E402
from axiom.extensions.builtins.attest import roles as roles_mod  # noqa: E402
from axiom.extensions.builtins.attest import subscriptions as subs  # noqa: E402
from axiom.extensions.builtins.attest.tests.test_signing import SITE  # noqa: E402
from axiom.infra.skills import SkillResult  # noqa: E402

from .test_plain import PLAIN, SIGNED, logs, parse, world, write  # noqa: E402,F401

EXT = "@watcher:site-a"
T0 = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


class Lease:
    """A lease that is held (or not): the schedule's LeaseManager, without a database."""

    def __init__(self, held=True):
        self.held = held

    def try_acquire(self, now):
        return object() if self.held else None

    def maybe_renew(self, now):
        pass


class Subscriber:
    """The extension's skill: records what it is called with; can be made to fail."""

    def __init__(self):
        self.calls: list[dict] = []
        self.fail = False

    def __call__(self, sub, payload):
        self.calls.append(payload)
        if self.fail:
            return SkillResult(ok=False, errors=["downstream is down"])
        return SkillResult(ok=True)

    @property
    def seqs(self):
        return [c["seq"] for c in self.calls]


def block(**kw):
    return {"kind": "log_subscription", "id": "watch", "logs": [PLAIN], "skill": "watcher.on_entry", **kw}


@pytest.fixture
def sub(world, logs):  # noqa: F811
    """One subscription to the plain log; the extension's identity may read it."""
    roles_mod.grant(EXT, SITE, "operator", by="@admin:site-a", state_dir=world["state"])
    s = subs.parse("watcher", block(identity=EXT))
    subs.register(s)
    yield s
    subs.reset()


def service(fake, *, lease=None, **kw):
    return subs.SubscriptionService(lease=lease or Lease(), deliver=fake, **kw)


# -- the declaration ----------------------------------------------------------------------------


@pytest.mark.acceptance("LOG-WS-C1")
def test_ws_c1_a_block_parses_with_defaults():
    s = subs.parse("watcher", block())
    assert (s.id, s.logs, s.skill, s.identity, s.start) == (
        "watcher.watch", (PLAIN,), "watcher.on_entry", "@watcher", "now")


@pytest.mark.acceptance("LOG-WS-C1")
@pytest.mark.parametrize("bad,why", [
    ({"id": "Bad Id"}, "id"), ({"logs": []}, "logs"), ({"logs": "notes"}, "logs"),
    ({"skill": "nodot"}, "skill"), ({"start": "never"}, "start"), ({"identity": "watcher"}, "identity"),
])  # fmt: skip
def test_ws_c1_a_malformed_block_is_refused_naming_what_is_wrong(bad, why):
    with pytest.raises(subs.SubscriptionError, match=why):
        subs.parse("watcher", block(**bad))


@pytest.mark.acceptance("LOG-WS-C1")
def test_ws_c1_discovery_reads_the_manifest(tmp_path, world, logs):  # noqa: F811
    ext = tmp_path / "ext" / "watcher"
    ext.mkdir(parents=True)
    (ext / "axiom-extension.toml").write_text(
        '[extension]\nname = "watcher"\n\n[[extension.provides]]\nkind = "log_subscription"\n'
        f'id = "watch"\nlogs = ["{PLAIN}"]\nskill = "watcher.on_entry"\n')
    (found,) = subs.manifest_subscriptions(ext / "axiom-extension.toml")
    assert found.id == "watcher.watch"
    subs.register(found)
    assert [s.id for s in subs.all_subscriptions()] == ["watcher.watch"]
    subs.reset()


# -- delivery -----------------------------------------------------------------------------------


@pytest.mark.acceptance("LOG-WS-C2")
def test_ws_c2_new_entries_arrive_in_order_with_the_entry_through_the_door(sub):
    fake = Subscriber()
    svc = service(fake)
    write(text="before the subscription")  # history: not new
    assert svc.tick(T0).delivered == 0
    for text in ("one", "two", "three"):
        write(text=text)
    report = svc.tick(T0)
    assert report.delivered == 3 and fake.seqs == [2, 3, 4]
    first = fake.calls[0]
    assert first["subscription"] == "watcher.watch" and first["logbook"] == PLAIN and first["site"] == SITE
    assert first["record"]["content"]["fields"]["text"] == "one"
    assert svc.tick(T0).delivered == 0  # nothing new: nothing delivered


@pytest.mark.acceptance("LOG-WS-C3")
def test_ws_c3_start_from_the_beginning_delivers_the_history_too(world, logs):  # noqa: F811
    roles_mod.grant(EXT, SITE, "operator", by="@admin:site-a", state_dir=world["state"])
    subs.register(subs.parse("watcher", block(identity=EXT, start="start")))
    write(text="old")
    fake = Subscriber()
    service(fake).tick(T0)
    assert fake.seqs == [1]
    subs.reset()


@pytest.mark.acceptance("LOG-WS-C4")
def test_ws_c4_the_cursor_is_kept_and_resumes_after_a_restart(sub):
    fake = Subscriber()
    service(fake).tick(T0)
    write(text="a")
    write(text="b")
    service(fake).tick(T0)
    write(text="c")
    restarted = Subscriber()
    service(restarted).tick(T0)  # a new process: nothing in memory
    assert fake.seqs == [1, 2] and restarted.seqs == [3]


@pytest.mark.acceptance("LOG-WS-C5")
def test_ws_c5_a_failing_subscriber_loses_nothing_reorders_nothing_and_backs_off(sub):
    fake = Subscriber()
    svc = service(fake, base_delay=10, max_delay=40)
    svc.tick(T0)
    for text in ("a", "b", "c"):
        write(text=text)
    fake.fail = True
    r = svc.tick(T0)
    assert (r.delivered, r.failed) == (0, 1) and fake.seqs == [1]  # stopped at the first
    # inside the wait: not called again, whatever the ticks
    for s in (1, 5, 9):
        assert svc.tick(T0 + timedelta(seconds=s)).backing_off == 1
    assert fake.seqs == [1]
    # the wait doubles: 10s, then 20s, then 40s, then no more than 40s
    waits = []
    at = T0
    for _ in range(4):
        at = at + timedelta(seconds=waits[-1] if waits else 10)
        svc.tick(at)
        row = subs.status(at)[0]
        waits.append((datetime.fromisoformat(row["next_attempt_at"]) - at).total_seconds())
    assert waits == [20, 40, 40, 40]
    assert set(fake.seqs) == {1}  # only ever the same entry: nothing later was tried
    # it recovers: everything arrives, in order, once
    fake.fail = False
    fake.calls.clear()
    at += timedelta(seconds=60)
    r = svc.tick(at)
    assert fake.seqs == [1, 2, 3] and r.delivered == 3 and subs.status(at)[0]["state"] == "ok"


@pytest.mark.acceptance("LOG-WS-C5")
def test_ws_c5_a_subscriber_that_raises_is_a_failure_not_a_crash(sub):
    def boom(_s, _p):
        raise RuntimeError("kaboom")

    svc = service(boom)
    svc.tick(T0)
    write(text="a")
    r = svc.tick(T0)
    assert r.failed == 1 and "kaboom" in r.errors[0]
    assert subs.status(T0)[0]["last_error"].startswith("RuntimeError")


@pytest.mark.acceptance("LOG-WS-C6")
def test_ws_c6_an_identity_that_may_not_read_gets_nothing_and_the_cursor_holds(world, logs):  # noqa: F811
    registry.register(parse("restricted_notes", extra_head='readers = ["reviewer"]\n'))
    subs.register(subs.parse("watcher", block(identity="@nobody:site-a", logs=["restricted_notes"])))
    fake = Subscriber()
    svc = service(fake)
    svc.tick(T0)
    write(log="restricted_notes", text="secret")
    r = svc.tick(T0)
    assert fake.calls == [] and r.held == 1
    row = subs.status(T0)[0]
    assert row["state"] == "not permitted" and row["lag"] == 1
    # granted later: it gets what waited
    roles_mod.grant("@nobody:site-a", SITE, "operator", by="@admin:site-a", state_dir=world["state"])
    svc.tick(T0)
    assert fake.seqs == [1] and subs.status(T0)[0]["state"] == "ok"
    subs.reset()


@pytest.mark.acceptance("LOG-WS-C6")
def test_ws_c6_each_delivery_leaves_one_read_record_for_the_identity(sub):
    from axiom.infra import audit_trail
    from axiom.infra.paths import get_user_state_dir

    svc = service(Subscriber())
    svc.tick(T0)
    write(text="a")
    svc.tick(T0)
    reads = [r for r in audit_trail.read_chain(audit_trail.audit_path(get_user_state_dir()))
             if (r.get("access") or {}).get("door") == "attest.reference"]  # fmt: skip
    assert len(reads) == 1 and reads[0]["principal"] == EXT and reads[0]["outcome"] == "ok"


@pytest.mark.acceptance("LOG-WS-C7")
def test_ws_c7_a_pattern_names_many_logs_and_only_the_matching_ones(world, logs):  # noqa: F811
    registry.register(parse("plain_extra"))
    registry.register(parse("other_stuff"))
    roles_mod.grant(EXT, SITE, "operator", by="@admin:site-a", state_dir=world["state"])
    subs.register(subs.parse("watcher", block(identity=EXT, logs=["plain_*"])))
    fake = Subscriber()
    svc = service(fake)
    svc.tick(T0)
    write(text="a")
    write(log="plain_extra", text="b")
    write(log="other_stuff", text="c")
    svc.tick(T0)
    assert sorted(c["logbook"] for c in fake.calls) == ["plain_extra", PLAIN]
    subs.reset()


@pytest.mark.acceptance("LOG-WS-C8")
def test_ws_c8_only_the_lease_holder_delivers(sub):
    fake = Subscriber()
    service(fake).tick(T0)
    write(text="a")
    r = service(fake, lease=Lease(held=False)).tick(T0)
    assert r.skipped == "not-leader" and fake.calls == []
    assert service(fake).tick(T0).delivered == 1


@pytest.mark.acceptance("LOG-WS-C9")
def test_ws_c9_status_says_each_cursor_and_its_lag(sub):
    svc = service(Subscriber())
    svc.tick(T0)
    assert subs.status(T0)[0]["lag"] == 0
    write(text="a")
    write(text="b")
    (row,) = subs.status(T0)
    assert (row["subscription"], row["logbook"], row["site"]) == ("watcher.watch", PLAIN, SITE)
    assert (row["cursor"], row["head"], row["lag"], row["state"]) == (0, 2, 2, "behind")
    svc.tick(T0)
    (row,) = subs.status(T0)
    assert (row["cursor"], row["lag"], row["state"]) == (2, 0, "ok")


@pytest.mark.acceptance("LOG-WS-C10")
def test_ws_c10_a_new_entry_on_the_bus_wakes_the_service(sub):
    from axiom.infra.bus import get_default_eventbus

    svc = service(Subscriber())
    bus = get_default_eventbus()
    handle = svc.attach(bus)
    svc.tick(T0)
    assert svc.woken is False
    write(text="a")
    assert svc.woken is True
    bus.unsubscribe(handle)


@pytest.mark.acceptance("LOG-WS-C11")
def test_ws_c11_the_skill_is_called_through_the_chokepoint_as_the_identity(sub):
    from axiom.infra.skills import SkillSpec, default_registry

    got = []

    def on_entry(params, ctx=None):
        got.append((params["seq"], ctx.principal.handle, ctx.surface))
        return SkillResult(ok=True)

    reg = default_registry()
    if not reg.has("watcher.on_entry"):
        reg.register_skill(SkillSpec(name="watcher.on_entry", fn=on_entry, description="Take an entry.",
                                     inputs={"seq": "int"}, surfaces=("cli",), side_effects=False))
    svc = subs.SubscriptionService(lease=Lease())
    svc.tick(T0)
    write(text="a")
    r = svc.tick(T0)
    assert r.delivered == 1 and got == [(1, EXT, "schedule")]
    assert subs.SubscriptionExecutor(svc).run(subs.TICK_ACTION, None).startswith("log-subscriptions:")
    with pytest.raises(ValueError):
        subs.SubscriptionExecutor(svc).run("something.else", None)


@pytest.mark.acceptance("LOG-WS-C12")
def test_ws_c12_the_status_verb_prints_each_cursor_and_lag(sub, capsys):
    from axiom.extensions.builtins.attest import log_cli

    svc = service(Subscriber())
    svc.tick(T0)
    write(text="a")
    rc = log_cli.main(["subscriptions"])
    out = capsys.readouterr().out
    assert rc == 0 and "watcher.watch" in out and "0/1" in out and "behind" in out
    rc = log_cli.main(["subscriptions", "--json"])
    import json

    rows = json.loads(capsys.readouterr().out)["value"]["subscriptions"]
    assert rc == 0 and rows[0]["lag"] == 1 and rows[0]["identity"] == EXT


@pytest.mark.acceptance("LOG-WS-C13")
def test_ws_c13_ext_doctor_checks_a_declared_subscription(tmp_path):
    from axiom.cli.ext.commands.doctor import _check_log_subscriptions_declared as check

    def manifest(extra):
        d = tmp_path / extra.replace(" ", "")[:8]
        d.mkdir(exist_ok=True)
        (d / "axiom-extension.toml").write_text(
            '[extension]\nname = "watcher"\n\n[[extension.provides]]\nkind = "log_subscription"\n'
            f'id = "watch"\nlogs = ["a"]\n{extra}\n')
        return d

    (bad,) = check(manifest("# no skill"))
    assert not bad.ok and "skill" in bad.detail and "remediation" not in bad.detail and bad.remediation
    (good,) = check(manifest('skill = "watcher.on_entry"'))
    assert good.ok


@pytest.mark.acceptance("LOG-WS-C14")
def test_ws_c14_the_platform_runs_it_on_a_schedule(sub):
    """Nothing has to wire it: attest declares the tick on the schedule, its action is a registered
    skill (the schedule's executor runs an action by its skill name), and that skill delivers."""
    import tomllib
    from pathlib import Path

    from axiom.extensions.builtins.attest import skills as attest_skills
    from axiom.extensions.builtins.schedule.manifest import parse_manifest_block
    from axiom.infra.skills import SkillContext, SkillSpec, default_registry

    manifest = Path(subs.__file__).parent / "axiom-extension.toml"
    blocks = tomllib.loads(manifest.read_text())["extension"]["schedule"]
    (declared,) = [parse_manifest_block(b) for b in blocks if b["action"] == subs.TICK_ACTION]
    assert declared.cadence.interval.total_seconds() <= 60
    assert subs.TICK_ACTION in {s.name for s in attest_skills.SPECS}

    got = []

    def on_entry(params, ctx=None):
        got.append(params["seq"])
        return SkillResult(ok=True)

    reg = default_registry()
    if not reg.has("watcher.on_entry"):
        reg.register_skill(SkillSpec(name="watcher.on_entry", fn=on_entry, description="Take an entry.",
                                     inputs={"seq": "int"}, surfaces=("cli",), side_effects=False))
    (spec,) = [s for s in attest_skills.SPECS if s.name == subs.TICK_ACTION]
    ctx = SkillContext(registry=reg, state_dir=Path("."), logger=None)
    first = spec.fn({}, ctx)
    write(text="a")
    second = spec.fn({}, ctx)
    assert first.ok and second.ok
    assert second.value["delivered"] == 1 and second.value["failed"] == 0
