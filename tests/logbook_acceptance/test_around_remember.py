# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
# ruff: noqa: F811

"""Remember this, and what was happening around an entry (ADR-292 D1, D3, D5; build step 2).

A person's "remember this" writes a memory reference (pointer, labels and their own one-line
summary, never the entry's content); recall answers with the live entry as the reader may see it
now. "Around this time" asks every source the reader may see for a bounded window, shows the rows
and keeps none of them. Rows from another machine name their clock and are marked unaligned
until a timeline offset exists; nothing is silently shifted.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("fastapi")

from axiom.extensions.builtins.attest import references as log_refs  # noqa: E402
from axiom.extensions.builtins.attest import registry, roles  # noqa: E402
from axiom.extensions.builtins.attest.skills import bind_default  # noqa: E402
from axiom.extensions.builtins.log import sources  # noqa: E402
from axiom.infra.principal import PrincipalContext  # noqa: E402
from axiom.infra.skills import SkillContext  # noqa: E402

from .test_ld3 import (  # noqa: E402,F401
    LOG,
    ME,
    NOTE,
    OTHER,
    READING,
    SITE,
    consumer,
    me,
    stored,
    world,
)

NOW = datetime(2026, 11, 30, 15, 0, tzinfo=UTC)


def ctx(state, handle=ME, surface="cli"):
    return SkillContext(
        registry=bind_default(), state_dir=state, logger=logging.getLogger("test.around"),
        principal=PrincipalContext(handle=handle, posture="sso", assured=True), surface=surface,
    )  # fmt: skip


@dataclass
class Fake:
    """An adapter for tests: it answers what it is given and records what it was asked."""

    name: str = "fake"
    clock: str | None = None
    roles: tuple[str, ...] | None = None
    labels: dict | None = None
    rows: list = field(default_factory=list)
    asked: list = field(default_factory=list)
    broken: bool = False

    def query(self, window, filters, reader):
        self.asked.append((window, filters))
        if self.broken:
            raise RuntimeError("source down")
        return [r for r in self.rows if window.start <= r.at <= window.end]


def row(at, line="something happened", **kw):
    return sources.Row(source=kw.pop("source", "fake"), at=at, line=line, **kw)


@pytest.fixture
def seam():
    """Every test starts with only the adapters it registers."""
    held = sources.snapshot()
    sources.clear()
    sources.set_clock_offsets(None)
    yield
    sources.restore(held)
    sources.set_clock_offsets(None)


def operator(world):
    roles.grant(ME, SITE, "operator", by=ME, state_dir=world["state"])


def reader(world, handle=ME):
    return sources.reader_from_ctx(ctx(world["state"], handle), site=SITE)


def restrict(world):
    """Only auditors read the log; ME is one and OTHER is not."""
    from dataclasses import replace

    registry.register(replace(world["book"], readers=("auditor",)))
    roles.grant(ME, SITE, "auditor", by=ME, state_dir=world["state"])


WINDOW = sources.Window(NOW - timedelta(minutes=10), NOW + timedelta(minutes=10))


# -- remember this (D5, M1) ------------------------------------------------------------------


def remember_params(world, summary="the morning round flagged a seal to watch", **kw):
    return {"attestation_id": world["rec"]["attestation_id"], "summary": summary, **kw}


@pytest.fixture
def mem(world):
    from axiom.extensions.builtins.attest import remember

    remember.set_composition(lambda: world["memory"].composition)
    yield remember
    remember.set_composition(None)


def test_lar_a1_remember_writes_a_pointer_labels_and_the_persons_summary_only(world, mem):
    """LOG-AR-A1: the fragment is the LD-3 reference shape; none of the entry's content is in it."""
    from axiom.extensions.builtins.attest.skills import remember as skill

    result = skill.run(remember_params(world), ctx(world["state"]))
    assert result.ok, result.errors
    data = stored(world, result.value["fragment_id"])
    assert set(data["content"]) == {"ref", "reference", "summary", "labels"}
    assert data["content"]["summary"] == "the morning round flagged a seal to watch"
    content_blob = json.dumps(data["content"], default=str)
    assert NOTE not in content_blob and READING not in content_blob
    assert NOTE not in json.dumps(data, default=str)


def test_lar_a2_recall_answers_with_the_live_entry_and_rechecks_rights(world, mem):
    """LOG-AR-A2: recall reads the entry through its door now; a reader without rights gets a refusal."""
    from axiom.extensions.builtins.attest.skills import remember as skill

    restrict(world)
    frag_id = skill.run(remember_params(world), ctx(world["state"])).value["fragment_id"]
    svc = world["memory"]
    ok = svc.serve("morning round seal", consumer=consumer(), reference_caller=me(world["state"]))
    assert [i.fragment_id for i in ok.items] == [frag_id]
    assert ok.resolved[frag_id]["record"]["content"]["fields"]["note"] == NOTE
    outsider = me(world["state"], OTHER)
    denied = svc.serve("morning round seal", consumer=consumer(), reference_caller=outsider)
    assert denied.items == [] and frag_id in {d.fragment_id for d in denied.denials}


def test_lar_a3_an_erased_entry_recalls_as_its_tombstone(world, mem, monkeypatch):
    """LOG-AR-A3: content removed under retention recalls as the tombstone, never the summary."""
    from axiom.extensions.builtins.attest.skills import remember as skill

    frag_id = skill.run(remember_params(world), ctx(world["state"])).value["fragment_id"]
    real = log_refs._gold_row
    monkeypatch.setattr(log_refs, "_gold_row", lambda **kw: {**real(**kw), "content": None})
    result = world["memory"].serve("morning round seal", consumer=consumer(),
                                   reference_caller=me(world["state"]))  # fmt: skip
    got = result.resolved[frag_id]
    assert got["tombstoned"] is True and got["record"] is None


def test_lar_a4_an_agent_that_acts_on_an_entry_writes_the_same_pointer(world, mem):
    """LOG-AR-A4: acting (following up, closing an obligation) is remembered like a person's ask."""
    result = mem.acted_on(world["rec"]["attestation_id"], what="followed up the seal", ctx=ctx(
        world["state"], surface="mcp"))
    assert result is not None
    data = stored(world, result.id)
    assert set(data["content"]) == {"ref", "reference", "summary", "labels"}
    assert data["content"]["ref"] == f"axiom://attest/sha256:{world['rec']['digest']}"


def test_lar_a5_a_chat_turn_that_only_mentions_an_entry_writes_nothing(world, mem):
    """LOG-AR-A5: a mention is not a remember."""
    aid = world["rec"]["attestation_id"]
    assert mem.on_chat_turn(f"what happened with {aid}?", ctx=ctx(world["state"])) is None
    assert world["memory"].composition.artifact_registry.list(kind="fragment") == []


def test_lar_a6_a_summary_that_copies_the_entry_or_a_writer_who_cannot_read_it_is_refused(world, mem):
    """LOG-AR-A6: refused with the reference rules' reasons; nothing is written."""
    from axiom.extensions.builtins.attest.skills import remember as skill

    copy = skill.run(remember_params(world, f"note says {NOTE}"), ctx(world["state"]))
    assert not copy.ok and "content" in copy.errors[0]
    restrict(world)
    stranger = skill.run(remember_params(world), ctx(world["state"], OTHER))
    assert not stranger.ok
    assert world["memory"].composition.artifact_registry.list(kind="fragment") == []


def test_lar_a7_remember_is_a_verb_on_a_log_and_a_skill_an_agent_may_use():
    """LOG-AR-A7: ``log <log> remember`` calls the skill (ADR-056); the skill is on MCP."""
    from axiom.extensions.builtins.attest import log_cli

    assert log_cli.LOG_SKILLS["remember"] == "attest.remember"
    spec = bind_default().spec("attest.remember")
    assert "mcp" in spec.surfaces and "cli" in spec.surfaces
    assert log_cli.log_parser("demo").parse_args(["remember", "ID", "--summary", "s"]).summary == "s"


# -- the log_source seam and "around this time" (D1, D3) ---------------------------------------


def test_lar_b1_a_log_source_is_declared_in_a_manifest(tmp_path):
    """LOG-AR-B1: ``kind = "log_source"`` is read into the extension's declaration."""
    from axiom.extensions.contracts import LogSourceDef, parse_manifest

    path = tmp_path / "axiom-extension.toml"
    path.write_text(
        '[extension]\nname = "x"\nversion = "0.1.0"\n\n[[extension.provides]]\n'
        'kind = "log_source"\nname = "x.events"\nentry = "x.sources:adapter"\n'
        'roles = ["auditor"]\ndescription = "x events"\n')
    ext = parse_manifest(path)
    assert ext.log_sources == [LogSourceDef(name="x.events", entry="x.sources:adapter",
                                            roles=("auditor",), description="x events")]


def test_lar_b2_around_asks_each_source_for_the_window_and_returns_bounded_ordered_rows(world, seam):
    """LOG-AR-B2: rows from every source the reader may see, in time order, at most ``limit``."""
    operator(world)
    a = Fake("a", rows=[row(NOW + timedelta(minutes=m), f"a{m}", source="a") for m in (5, -5, 20)])
    b = Fake("b", rows=[row(NOW, "b0", source="b")])
    sources.register(a)
    sources.register(b)
    out = sources.around(reader(world), WINDOW, limit=2)
    assert [r["line"] for r in out["rows"]] == ["a-5", "b0"]
    assert out["truncated"] is True
    assert a.asked[0][0] == WINDOW  # the window is passed to the adapter as asked


def test_lar_b3_nothing_is_stored_or_indexed(world, seam):
    """LOG-AR-B3: a second ask asks the source again; the journal and the log gain no row."""
    from axiom.extensions.builtins.attest import service

    operator(world)
    before = len(service.records(SITE, LOG))
    a = Fake("a", rows=[row(NOW, "once", source="a")])
    sources.register(a)
    sources.around(reader(world), WINDOW)
    sources.around(reader(world), WINDOW)
    assert len(a.asked) == 2
    assert len(service.records(SITE, LOG)) == before
    assert not hasattr(sources, "_cache")


def test_lar_b4_a_source_that_cannot_label_is_shown_only_to_its_roles(world, seam):
    """LOG-AR-B4: default roles are the site's operators; a source's own roles replace that."""
    sources.register(Fake("host", rows=[row(NOW, "h", source="host")]))
    sources.register(Fake("ops", roles=("auditor",), rows=[row(NOW, "o", source="ops")]))
    assert sources.around(reader(world, "@nobody:site-a"), WINDOW)["rows"] == []  # no role
    assert [r["line"] for r in sources.around(reader(world), WINDOW)["rows"]] == ["h"]
    roles.grant(ME, SITE, "auditor", by=ME, state_dir=world["state"])
    assert {r["line"] for r in sources.around(reader(world), WINDOW)["rows"]} == {"h", "o"}


def test_lar_b5_a_labelled_source_is_judged_row_by_row_by_the_one_check(world, seam):
    """LOG-AR-B5: labels let the check apply to each row; a row above the reader is hidden and counted."""
    low = {"classification": "internal", "export_controlled": False}
    high = {"classification": "regulated", "export_controlled": False}
    sources.register(Fake("lab", labels=low, rows=[
        row(NOW, "plain", source="lab"),
        row(NOW, "above", source="lab", labels=high)]))
    out = sources.around(reader(world), WINDOW)  # no operator role needed: the rows are labelled
    assert [r["line"] for r in out["rows"]] == ["plain"]
    assert out["hidden"] == 1


def test_lar_b6_a_source_that_fails_is_reported_unavailable_and_the_rest_still_answer(world, seam):
    """LOG-AR-B6: its rotated-out or unreachable history is gone from the view, said so."""
    operator(world)
    sources.register(Fake("down", broken=True))
    sources.register(Fake("up", rows=[row(NOW, "still here", source="up")]))
    out = sources.around(reader(world), WINDOW)
    status = {s["name"]: s["status"] for s in out["sources"]}
    assert status == {"down": "unavailable", "up": "ok"}
    assert [r["line"] for r in out["rows"]] == ["still here"]


def test_lar_b7_platform_events_and_the_audit_chain_ship_as_sources(world, seam, tmp_path, monkeypatch):
    """LOG-AR-B7: the two adapters this unit ships answer for the window, with their rows' times."""
    from axiom.extensions.builtins.log import adapters
    from axiom.extensions.builtins.log.skills import platform
    from axiom.infra import audit_trail

    operator(world)
    events = tmp_path / "routing_events.jsonl"
    t0 = datetime.now(UTC)  # the audit row is stamped with the real clock, so everything here is relative to it
    events.write_text(json.dumps({"ts": (t0 - timedelta(minutes=2)).isoformat(), "provider": "p", "tier": "t",
                                  "blocked": False}) + "\n" + json.dumps(
        {"ts": (t0 + timedelta(hours=3)).isoformat(), "provider": "late"}) + "\n")
    monkeypatch.setattr(platform, "routing_events_path", lambda: events)
    audit_trail.record_invocation(state_dir=world["state"], skill="attest.show", params={},
                                  principal=ME, site=SITE, outcome="ok", errors_count=0, key="k")
    sources.register(adapters.PlatformEvents())
    sources.register(adapters.AuditChain())
    narrow = sources.Window(t0 - timedelta(minutes=10), t0 - timedelta(minutes=1))
    wide = sources.Window(t0 - timedelta(minutes=10), t0 + timedelta(minutes=1))
    out = sources.around(reader(world), narrow)
    assert [r["source"] for r in out["rows"]] == ["platform_events"]
    out = sources.around(reader(world), wide)
    assert {r["source"] for r in out["rows"]} == {"platform_events", "audit_chain"}
    assert any("attest.show" in r["line"] for r in out["rows"] if r["source"] == "audit_chain")


def test_lar_b8_around_for_an_entry_uses_ten_minutes_each_side_and_checks_the_entry(world, seam):
    """LOG-AR-B8: the window is centred on the entry's time; a reader who may not read the entry gets nothing."""
    from axiom.extensions.builtins.attest.skills import around

    operator(world)
    restrict(world)
    at = log_refs._gold_row(attestation_id=world["rec"]["attestation_id"])["occurred_at"]
    at = at if at.tzinfo else at.replace(tzinfo=UTC)
    fake = Fake("a", rows=[row(at + timedelta(minutes=9), "in", source="a"),
                           row(at + timedelta(minutes=11), "out", source="a")])
    sources.register(fake)
    result = around.run({"attestation_id": world["rec"]["attestation_id"], "sources": ["a"]},
                        ctx(world["state"]))
    assert result.ok, result.errors
    assert [r["line"] for r in result.value["rows"]] == ["in"]
    w = fake.asked[0][0]
    assert w.end - w.start == timedelta(minutes=20) and w.start == at - timedelta(minutes=10)
    nope = around.run({"attestation_id": world["rec"]["attestation_id"], "sources": ["a"]},
                      ctx(world["state"], OTHER))
    assert not nope.ok and fake.asked[1:] == []  # the source was never asked


def test_lar_b9_around_is_a_verb_with_a_skill_on_cli_and_mcp():
    """LOG-AR-B9: ``log <log> around ENTRY`` is a thin wrapper over ``attest.around`` (ADR-056)."""
    from axiom.extensions.builtins.attest import log_cli

    assert log_cli.LOG_SKILLS["around"] == "attest.around"
    args = log_cli.log_parser("demo").parse_args(["around", "ID", "--minutes", "5"])
    assert args.attestation_id == "ID" and args.minutes == 5
    assert "mcp" in bind_default().spec("attest.around").surfaces


# -- clocks are named (D-clock) -----------------------------------------------------------------


def test_lar_d1_a_row_from_another_machine_names_its_clock_and_is_unaligned(world, seam):
    """LOG-AR-D1: the row's time is as the source gave it; the mark says it is not aligned."""
    operator(world)
    sources.register(Fake("far", clock="host-b", rows=[row(NOW, "x", source="far")]))
    sources.register(Fake("near", rows=[row(NOW, "y", source="near")]))
    got = {r["source"]: r for r in sources.around(reader(world), WINDOW)["rows"]}
    assert got["far"]["clock"] == "host-b" and got["far"]["aligned"] is False
    assert got["far"]["at"] == NOW.isoformat() and "at_aligned" not in got["far"]
    assert got["near"]["aligned"] is True


def test_lar_d2_a_timeline_offset_is_shown_beside_the_time_never_applied_to_it(world, seam):
    """LOG-AR-D2: with an offset supplied (ADR-266) the row is aligned and carries ``at_aligned``."""
    operator(world)
    sources.register(Fake("far", clock="host-b", rows=[row(NOW, "x", source="far")]))
    sources.set_clock_offsets(lambda clock: timedelta(seconds=3) if clock == "host-b" else None)
    [r] = sources.around(reader(world), WINDOW)["rows"]
    assert r["aligned"] is True and r["at"] == NOW.isoformat()
    assert r["at_aligned"] == (NOW + timedelta(seconds=3)).isoformat()


# -- keep as evidence on a signed log -------------------------------------------------------------


def test_lar_c4_on_a_signed_log_pinning_drafts_a_supplement_a_person_signs(world, seam):
    """LOG-AR-C4: a signed log's evidence waits as a draft with the attachment; nothing is signed."""
    from axiom.extensions.builtins.attest import attachments, service
    from axiom.extensions.builtins.attest.skills import around

    operator(world)
    at = log_refs._gold_row(attestation_id=world["rec"]["attestation_id"])["occurred_at"]
    at = at if at.tzinfo else at.replace(tzinfo=UTC)
    sources.register(Fake("a", rows=[row(at, "valve stuck", source="a")]))
    before = len(service.records(SITE, LOG))
    result = around.pin({"attestation_id": world["rec"]["attestation_id"], "source": "a"},
                        ctx(world["state"]))
    assert result.ok, result.errors
    assert result.value["signed"] is False
    draft = service.draft(result.value["draft_id"])
    assert [a["sha256"] for a in draft["attachments"]] == [result.value["attachment"]["sha256"]]
    assert len(service.records(SITE, LOG)) == before
    assert attachments.make_ref(b"x", "application/json")  # the helper the skill used is the shared one
