# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Axiom's own node events, ``axiom.node_events`` (epic #2708; ADR-20261204-1902 D8).

The standing proof that timeline events are generic: the same record, contract and registry that
a consumer's operating modes use carry what happens TO a node, from records Axiom already keeps.

Every fixture is written by the real writer of the ledger it stands for (``swap._record`` for the
update log, ``boot_evidence._append`` for the boot ledger, ``windows._save`` for maintenance
windows, ``FileLedger`` for blue/green switch records, ``record_revert`` for the decision
ledger), so the shapes are the shapes a node holds. Nothing reads a developer's state or database.

Acceptance rows, each tagged on its test:

- NE-01  each event kind maps to its intended role
- NE-02  a restart a deploy or a maintenance window caused is not shown as a fault
- NE-03  the family meets the source contract, and events of one scope never overlap
- NE-04  events are scoped to the node's own site
- NE-05  a retired family still resolves
- NE-06  a family is shown by default; a hidden one resolves and is offered nowhere
- NE-07  an unknown kind falls back to notable under its raw name
- NE-08  nothing is shown that no ledger records
- NE-09  the family is registered from a declaration, owned by ``axiom``, never by chance
- NE-10  a revert of main is a fault; an ordinary landing is not an event
- NE-11  a maintenance window is an interval, open while it has no close
- NE-12  the events verb answers the family end to end, with no source registered by hand
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from axiom.extensions.builtins.charts import event_families as ef
from axiom.extensions.builtins.charts import node_events as ne
from axiom.extensions.builtins.charts import timeline_events as te
from axiom.extensions.builtins.node import windows
from axiom.extensions.builtins.release.lander import decisions as decisions_mod
from axiom.extensions.builtins.update import swap
from axiom.infra import boot_evidence
from axiom.infra.switchplan.ledger import FileLedger, new_record

SITE = "east-wing"
DAY = datetime(2026, 12, 3, tzinfo=UTC)


def at(hour: float) -> datetime:
    return DAY + timedelta(hours=hour)


@dataclass
class Node:
    """One node's state directory and update root, written only by the real writers."""

    state: Path
    update_root: Path

    def update(self, hour: float, status: str, to: str = "1.2.0", frm: str = "1.1.0", detail: str = "") -> None:
        self.update_root.mkdir(parents=True, exist_ok=True)
        line = asdict(swap.UpdateOutcome(status=status, from_version=frm, to_version=to, detail=detail,
                                         at=at(hour).isoformat()))
        with (self.update_root / "update-log.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")

    def boot(self, hour: float, *, after_clean: bool | None) -> None:
        path = boot_evidence.ledger_path()
        boot_evidence._append(path, {"event": "boot", "at": at(hour).isoformat(), "clean_shutdown": after_clean})
        boot_evidence._append(path, {"event": "start", "boot": at(hour).isoformat()})

    def clean_stop(self, hour: float) -> None:
        boot_evidence._append(boot_evidence.ledger_path(), {"event": "clean_stop", "at": at(hour).isoformat()})

    def window(self, wid: str, opened: float, expected_end: float, *, closed: float | None = None,
               scope=("deploy",), note: str = "", outcome: str = "") -> None:
        kept = windows.load(self.state)
        kept.append(windows.Window(window_id=wid, owner="@steward", scope=list(scope), opened=at(opened).timestamp(),
                                   expected_end=at(expected_end).timestamp(), note=note,
                                   closed=at(closed).timestamp() if closed is not None else 0.0,
                                   closed_by="@steward" if closed is not None else "", outcome=outcome))
        windows._save(self.state, kept, keep_closed_s=10 * 365 * 86400)

    def switch(self, hour: float, outcome: str, *, role: str = "serving") -> None:
        rec = new_record("slot", role)
        rec.state = {"outcome": outcome, "from": "blue", "to": "green"}
        rec.events = [{"step": f"outcome:{outcome}", "at": at(hour).isoformat(), "detail": ""}]
        rec.created_at = (at(hour) - timedelta(minutes=5)).isoformat()
        rec.updated_at = at(hour).isoformat()
        FileLedger(self.state / "switches" / "slot").save(rec)

    def decision(self, hour: float, *, revert: bool = True) -> None:
        store = decisions_mod.JsonlDecisionLedger(self.state)
        if revert:
            decision = type("D", (), {"repo": "example/repo", "subject": "Merge pull request #41 from x/y",
                                      "sha": "b" * 40, "failing_checks": ["Unit Shard 3"], "workflow": "CI",
                                      "author": "someone", "run_id": "991"})()
            decisions_mod.record_revert(store, decision, now=at(hour))
        else:
            store.append([decisions_mod.DecisionRecord(
                repo="example/repo", pr=42, head_sha="c" * 40, decision="land", reason_code="",
                decided_at=at(hour).isoformat(), id="land-1")])


@pytest.fixture
def node(tmp_path, monkeypatch) -> Node:
    state = tmp_path / "state"
    root = tmp_path / "update"
    state.mkdir()
    monkeypatch.setenv("AXI_STATE_DIR", str(state))
    monkeypatch.setenv("AXIOM_SITE", SITE)
    monkeypatch.setenv("AXIOM_UPDATE_ROOT", str(root))
    monkeypatch.delenv("AXIOM_DB_URL", raising=False)
    monkeypatch.delenv("AXI_BOOT_LEDGER", raising=False)
    # The node's own database is not this test's: the decision ledger is read from its file store.
    monkeypatch.setattr(ne, "_decision_ledger", lambda state_dir: decisions_mod.JsonlDecisionLedger(state_dir))
    return Node(state, root)


def family() -> ef.EventFamily:
    return next(f for f in ef.core_families() if f.id == ne.FAMILY_ID)


def read(start: float = 0, end: float = 24, site: str = SITE) -> list[dict]:
    return list(ne.read_node_events(site, at(start), at(end), principal="@steward"))


def kinds(rows: list[dict]) -> list[str]:
    return [r["kind"] for r in sorted(rows, key=lambda r: r["start_at"])]


def events_of(rows: list[dict]) -> list[te.TimelineEvent]:
    return [te.event_from_row(r, family()) for r in rows]


# ---------------------------------------------------------------------------
# NE-01: each kind maps to the intended role.
# ---------------------------------------------------------------------------

INTENDED = {
    "update_applied": "transition",
    "update_rolled_back": "fault",
    "update_not_applied": "notable",
    "slot_switched": "transition",
    "slot_rolled_back": "fault",
    "slot_refused": "notable",
    "restart_planned": "transition",
    "restart_after_unclean_stop": "fault",
    "node_boot": "notable",
    "service_stopped_planned": "transition",
    "service_stopped": "notable",
    "maintenance_window": "notable",
    "main_reverted": "fault",
}


@pytest.mark.acceptance("NE-01")
@pytest.mark.parametrize("kind,role", sorted(INTENDED.items()))
def test_each_kind_maps_to_its_intended_role(kind: str, role: str) -> None:
    fam = family()
    assert fam.roles[kind] == role
    assert fam.role_of(kind) == role


@pytest.mark.acceptance("NE-01")
def test_the_declaration_maps_exactly_the_kinds_the_sources_produce() -> None:
    assert set(family().roles) == set(INTENDED) == set(ne.KINDS)
    assert all(family().notes[k] for k in INTENDED), "every kind carries a one-sentence hover note"


@pytest.mark.acceptance("NE-01")
def test_each_ledger_entry_becomes_the_kind_and_role_it_is(node: Node) -> None:
    node.update(1, "updated")
    node.update(2, "rolled_back", detail="smoke failed")
    node.update(3, "rejected_before_switch", detail="checks failed")
    node.switch(4, "switched")
    node.switch(5, "rolled_back")
    node.switch(6, "refused")
    node.boot(7, after_clean=False)
    node.boot(8, after_clean=True)
    node.clean_stop(9)
    node.window("w1", 10, 11, closed=10.5)
    node.decision(12)
    got = {e.kind: e.role for e in events_of(read())}
    assert got == {"update_applied": "transition", "update_rolled_back": "fault", "update_not_applied": "notable",
                   "slot_switched": "transition", "slot_rolled_back": "fault", "slot_refused": "notable",
                   "restart_after_unclean_stop": "fault", "node_boot": "notable", "service_stopped": "notable",
                   "maintenance_window": "notable", "main_reverted": "fault"}


# ---------------------------------------------------------------------------
# NE-02: a restart a deploy (or a maintenance window) caused is not an unplanned fault.
# ---------------------------------------------------------------------------


@pytest.mark.acceptance("NE-02")
def test_a_stop_and_boot_just_after_a_deploy_are_planned_not_a_fault(node: Node) -> None:
    node.update(10, "updated")
    node.clean_stop(10 + 1 / 60)
    node.boot(10 + 2 / 60, after_clean=True)
    rows = read()
    by_kind = {r["kind"]: r for r in rows}
    assert set(by_kind) == {"update_applied", "service_stopped_planned", "restart_planned"}
    assert {e.role for e in events_of(rows)} == {"transition"}
    assert by_kind["restart_planned"]["attributes"]["cause"] == "deploy"
    assert by_kind["restart_planned"]["attributes"]["cause_id"] == by_kind["update_applied"]["event_id"]


@pytest.mark.acceptance("NE-02")
def test_a_stop_before_the_deploy_record_is_written_is_still_the_deploys(node: Node) -> None:
    node.clean_stop(10)
    node.switch(10 + 1 / 60, "switched")  # the switch record lands just after the service stopped
    assert "service_stopped_planned" in kinds(read())


@pytest.mark.acceptance("NE-02")
def test_a_restart_inside_a_maintenance_window_is_planned(node: Node) -> None:
    node.window("w1", 8, 12, closed=11.5, note="database work")
    node.clean_stop(9)
    node.boot(9.1, after_clean=True)
    rows = read()
    planned = [r for r in rows if r["kind"] in ("service_stopped_planned", "restart_planned")]
    assert len(planned) == 2 and all(r["attributes"]["cause"] == "maintenance_window" for r in planned)
    assert "restart_after_unclean_stop" not in kinds(rows)


@pytest.mark.acceptance("NE-02")
def test_a_restart_with_no_deploy_and_no_window_after_an_unclean_stop_is_a_fault(node: Node) -> None:
    node.update(2, "updated")
    node.boot(20, after_clean=False)
    rows = read()
    (fault,) = [r for r in rows if r["kind"] == "restart_after_unclean_stop"]
    assert events_of([fault])[0].role == "fault" and "cause" not in fault["attributes"]


@pytest.mark.acceptance("NE-02")
def test_an_unclean_stop_stays_a_fault_even_inside_a_window(node: Node) -> None:
    """Evidence of an unclean stop is not explained away by a window that happened to be open."""
    node.window("w1", 8, 12, closed=11.5)
    node.boot(9, after_clean=False)
    (boot,) = [r for r in read() if r["kind"].startswith("restart") or r["kind"] == "node_boot"]
    assert boot["kind"] == "restart_after_unclean_stop"
    assert boot["attributes"]["during"] == "maintenance_window"


@pytest.mark.acceptance("NE-02")
def test_a_boot_with_no_earlier_record_to_judge_is_notable_not_a_fault(node: Node) -> None:
    node.boot(5, after_clean=None)
    (row,) = read()
    assert row["kind"] == "node_boot" and events_of([row])[0].role == "notable"


# ---------------------------------------------------------------------------
# NE-03: the contract, and no overlap within one scope, by a stated precedence.
# ---------------------------------------------------------------------------


@pytest.mark.acceptance("NE-03")
def test_the_view_meets_the_source_contract() -> None:
    assert te.contract_problems(ne.COLUMNS) == []
    te.check_contract(ne.COLUMNS, relation="gold.node_events")


@pytest.mark.acceptance("NE-03")
def test_every_row_carries_the_contract_columns_with_aware_times(node: Node) -> None:
    node.update(1, "updated")
    node.window("w1", 2, 4, closed=3)
    node.window("w2", 5, 6)  # still open
    node.boot(7, after_clean=False)
    for row in read():
        assert {c.name for c in te.CONTRACT if c.required} <= set(row), row
        assert row["start_at"].tzinfo is not None
        assert row["end_at"] is None or row["end_at"].tzinfo is not None
        assert isinstance(row["open"], bool) and row["site"] == SITE


def _busy_node(node: Node) -> None:
    node.window("w1", 8, 14, closed=13)
    node.window("w2", 12, 16, scope=("storage",), closed=15)  # overlaps w1 in time
    node.update(9, "updated")
    node.clean_stop(9.05)
    node.boot(9.1, after_clean=True)
    node.switch(9.1, "switched")  # lands on the very stamp of the boot
    node.boot(10, after_clean=False)
    node.window("w3", 18, 19)  # open, no close


@pytest.mark.acceptance("NE-03")
def test_events_of_one_scope_never_overlap(node: Node) -> None:
    _busy_node(node)
    rows = read()
    assert te.overlaps(events_of(rows)) == []
    te.check_no_overlap(events_of(rows), family=ne.FAMILY_ID)


@pytest.mark.acceptance("NE-03")
def test_the_higher_precedence_event_keeps_its_instant_and_the_window_is_cut_around_it(node: Node) -> None:
    node.window("w1", 8, 12, closed=11)
    node.boot(9, after_clean=False)
    rows = read()
    window_pieces = sorted((r for r in rows if r["kind"] == "maintenance_window"), key=lambda r: r["start_at"])
    (boot,) = [r for r in rows if r["kind"] == "restart_after_unclean_stop"]
    assert boot["start_at"] == at(9)
    assert len(window_pieces) == 2
    assert window_pieces[0]["start_at"] == at(8) and window_pieces[0]["end_at"] == at(9)
    assert window_pieces[1]["start_at"] > at(9) and window_pieces[1]["end_at"] == at(11)
    assert {p["attributes"]["window_id"] for p in window_pieces} == {"w1"}


@pytest.mark.acceptance("NE-03")
def test_two_instants_on_one_stamp_are_ordered_by_role_and_neither_is_dropped(node: Node) -> None:
    node.boot(9, after_clean=False)  # fault
    node.switch(9, "switched")       # transition, same stamp
    rows = read()
    assert sorted(kinds(rows)) == ["restart_after_unclean_stop", "slot_switched"]
    first, second = sorted(rows, key=lambda r: r["start_at"])
    assert first["kind"] == "restart_after_unclean_stop" and first["start_at"] == at(9)
    assert second["attributes"]["recorded_at"] == at(9).isoformat()


@pytest.mark.acceptance("NE-03")
def test_a_later_window_overlapping_an_earlier_one_shows_only_the_rest(node: Node) -> None:
    node.window("early", 8, 12, closed=11)
    node.window("late", 10, 14, scope=("storage",), closed=13)
    pieces = sorted((r for r in read() if r["kind"] == "maintenance_window"), key=lambda r: r["start_at"])
    assert [(p["attributes"]["window_id"], p["start_at"], p["end_at"]) for p in pieces] == [
        ("early", at(8), at(11)), ("late", at(11), at(13))]


# ---------------------------------------------------------------------------
# NE-04: scoped to the node's own site.
# ---------------------------------------------------------------------------


@pytest.mark.acceptance("NE-04")
def test_every_event_is_scoped_to_the_nodes_site(node: Node) -> None:
    _busy_node(node)
    evs = events_of(read())
    assert evs and {e.scope.site for e in evs} == {SITE}


@pytest.mark.acceptance("NE-04")
def test_another_sites_window_gets_nothing_from_this_node(node: Node) -> None:
    node.update(1, "updated")
    assert read(site="west-wing") == []


@pytest.mark.acceptance("NE-04")
def test_a_node_that_does_not_know_its_site_claims_no_events(node: Node, monkeypatch) -> None:
    node.update(1, "updated")
    monkeypatch.delenv("AXIOM_SITE")
    assert read() == []


@pytest.mark.acceptance("NE-04")
def test_the_verb_refuses_a_site_the_family_does_not_apply_to(node: Node) -> None:
    reg = ef.Registry()
    reg.add(replace(family(), scope=ef.FamilyScope(site=SITE)))
    out = te.read_events({"site": "west-wing", "from": at(0).isoformat(), "to": at(24).isoformat(),
                          "families": [ne.FAMILY_ID]}, registry=reg)
    assert out["refused"] and "west-wing" in out["refused"]["reason"]


# ---------------------------------------------------------------------------
# NE-05, NE-06: lifecycle and visibility.
# ---------------------------------------------------------------------------


@pytest.mark.acceptance("NE-05")
def test_a_retired_family_still_resolves_and_still_reads(node: Node) -> None:
    node.update(1, "updated")
    reg = ef.Registry()
    reg.add(replace(family(), state="retired", retired_at="2026-12-05T00:00:00+00:00", retired_by="@steward"))
    assert reg.get(ne.FAMILY_ID).state == "retired"
    assert reg.offered(SITE) == []
    out = te.read_events({"site": SITE, "from": at(0).isoformat(), "to": at(24).isoformat(),
                          "families": [ne.FAMILY_ID]}, registry=reg)
    assert out["refused"] is None and [i["kind"] for i in out["items"]] == ["update_applied"]


@pytest.mark.acceptance("NE-06")
def test_the_family_is_shown_by_default_and_offered_in_the_layer_menu() -> None:
    fam = family()
    assert fam.visibility == "shown" and fam.state == "active"
    reg = ef.Registry()
    reg.add(fam)
    assert [f.id for f in reg.offered(SITE)] == [ne.FAMILY_ID]


@pytest.mark.acceptance("NE-06")
def test_a_hidden_family_resolves_by_id_and_is_offered_nowhere() -> None:
    reg = ef.Registry()
    reg.add(replace(family(), visibility="hidden"))
    assert reg.get(ne.FAMILY_ID) is not None and reg.offered(SITE) == []


# ---------------------------------------------------------------------------
# NE-07, NE-08: unknown kinds and nothing invented.
# ---------------------------------------------------------------------------


@pytest.mark.acceptance("NE-07")
def test_an_unknown_kind_is_notable_under_its_raw_name() -> None:
    row = {"event_id": "x1", "site": SITE, "start_at": at(1), "end_at": None, "open": False, "kind": "disk_swapped"}
    ev = te.event_from_row(row, family())
    assert ev.role == "notable" and ev.label == "disk_swapped"


@pytest.mark.acceptance("NE-07")
def test_an_update_status_the_ledger_has_not_seen_before_is_shown_not_hidden(node: Node) -> None:
    node.update(1, "quarantined", detail="a status a later release adds")
    (row,) = read()
    assert row["kind"] == "update_quarantined" and row["attributes"]["status"] == "quarantined"
    assert events_of([row])[0].role == "notable" and events_of([row])[0].label == "update_quarantined"


@pytest.mark.acceptance("NE-08")
def test_a_node_with_no_ledgers_has_no_events(node: Node) -> None:
    assert read() == []


@pytest.mark.acceptance("NE-08")
def test_an_unchanged_update_and_a_landing_are_ordinary_and_omitted(node: Node) -> None:
    node.update(1, "unchanged", to="1.1.0")
    node.decision(2, revert=False)
    assert read() == []


@pytest.mark.acceptance("NE-08")
def test_a_node_with_no_update_root_shows_no_deploys(node: Node, monkeypatch) -> None:
    node.update(1, "updated")
    monkeypatch.delenv("AXIOM_UPDATE_ROOT")
    assert read() == []


@pytest.mark.acceptance("NE-08")
def test_a_record_with_a_time_that_has_no_offset_is_left_out_not_guessed(node: Node, caplog) -> None:
    node.update_root.mkdir(parents=True)
    (node.update_root / "update-log.jsonl").write_text(json.dumps(
        {"status": "updated", "from_version": "1", "to_version": "2", "detail": "", "at": "2026-12-03T01:00:00"}) + "\n")
    node.update(2, "updated")
    rows = read()
    assert [r["start_at"] for r in rows] == [at(2)]
    assert "no offset" in caplog.text


@pytest.mark.acceptance("NE-08")
def test_a_torn_last_line_does_not_hide_the_rest(node: Node) -> None:
    node.update(1, "updated")
    with (node.update_root / "update-log.jsonl").open("a") as f:
        f.write('{"status": "upd')
    assert kinds(read()) == ["update_applied"]


@pytest.mark.acceptance("NE-08")
def test_only_what_touches_the_window_is_returned(node: Node) -> None:
    node.update(1, "updated")
    node.update(20, "updated", to="1.3.0", frm="1.2.0")
    assert [r["attributes"]["to_version"] for r in read(start=10, end=24)] == ["1.3.0"]


# ---------------------------------------------------------------------------
# NE-09: registration.
# ---------------------------------------------------------------------------


@pytest.mark.acceptance("NE-09")
def test_axiom_declares_its_family_and_owns_it() -> None:
    fam = family()
    assert (fam.id, fam.owner, fam.origin, fam.state, fam.visibility) == (
        "axiom.node_events", "axiom", "extension", "active", "shown")
    assert fam.source == "axiom.node_events" and fam.scope.site is None
    assert "Axiom" in fam.origin_words()


@pytest.mark.acceptance("NE-09")
def test_the_registry_a_node_loads_holds_it_once_beside_every_extension_family() -> None:
    reg = ef.load(None)
    assert reg.get("axiom.node_events") is not None
    assert [f.id for f in reg.all()].count("axiom.node_events") == 1


@pytest.mark.acceptance("NE-09")
def test_the_family_id_cannot_be_declared_again_by_anyone_else() -> None:
    reg = ef.Registry()
    reg.add(family())
    other = ef.EventFamily.from_mapping({"id": "axiom.node_events", "title": "Mine", "source": "mine.events"},
                                        origin="site", owner="axiom")
    with pytest.raises(ef.FamilyError, match="axiom.node_events"):
        reg.add(other)


@pytest.mark.acceptance("NE-09")
def test_the_charts_manifest_declaration_is_not_where_it_lives() -> None:
    """The family is the platform's, not the charts extension's: its id must not start with ``charts``."""
    import tomllib

    manifest = tomllib.loads((Path(te.__file__).parent / "axiom-extension.toml").read_text(encoding="utf-8"))
    assert "axiom.node_events" not in json.dumps(manifest.get("timeline_events", {}))


# ---------------------------------------------------------------------------
# NE-10, NE-11: reverts and windows.
# ---------------------------------------------------------------------------


@pytest.mark.acceptance("NE-10")
def test_a_revert_of_main_is_a_fault_naming_what_broke_it(node: Node) -> None:
    node.decision(12)
    (row,) = read()
    assert row["kind"] == "main_reverted" and events_of([row])[0].role == "fault"
    assert row["attributes"]["repo"] == "example/repo" and row["attributes"]["pr"] == 41
    assert "Unit Shard 3" in row["basis"]


@pytest.mark.acceptance("NE-11")
def test_a_closed_window_is_an_interval_and_an_open_one_is_still_running(node: Node) -> None:
    node.window("done", 2, 4, closed=3.5, note="disk swap", outcome="finished")
    node.window("live", 6, 7)  # overdue by any reading after hour 7, still not closed
    done, live = sorted(read(), key=lambda r: r["start_at"])
    assert (done["start_at"], done["end_at"], done["open"]) == (at(2), at(3.5), False)
    assert (live["start_at"], live["end_at"], live["open"]) == (at(6), None, True)
    assert done["attributes"]["outcome"] == "finished" and done["attributes"]["note"] == "disk swap"
    assert "expected end" in live["basis"]


# ---------------------------------------------------------------------------
# NE-12: the verb answers the family itself.
# ---------------------------------------------------------------------------


@pytest.mark.acceptance("NE-12")
def test_the_events_verb_answers_the_family_with_no_source_registered_by_hand(node: Node) -> None:
    _busy_node(node)
    reg = ef.load(None)
    out = te.read_events({"site": SITE, "from": at(0).isoformat(), "to": at(24).isoformat(),
                          "families": [ne.FAMILY_ID]}, registry=reg, principal="@steward")
    assert out["refused"] is None
    assert out["families"] == [{"id": "axiom.node_events", "title": family().title, "slot": 0}]
    assert {i["role"] for i in out["items"]} >= {"transition", "fault", "notable"}
    assert all(i["family"] == "axiom.node_events" for i in out["items"])
    assert any(i["note"] for i in out["items"])
