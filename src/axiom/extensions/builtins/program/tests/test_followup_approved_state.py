# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``approved`` is a stored state of a follow-up (ADR-298, amending ADR-196 D1/D3).

Unit layer: SQLite for both stores, an injected clock. Covers the transition, the
approver and time, idempotence, the refusals, the reports that group by state,
the fire and the sweep, the expand-only migration's backfill, and the CLI/MCP faces.
"""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa

from axiom.extensions.builtins.program import followup_engine as engine
from axiom.extensions.builtins.program import followup_model as fm
from axiom.extensions.builtins.program import followup_store as store
from axiom.extensions.builtins.program import skills
from axiom.extensions.builtins.schedule import store as pulse_store
from axiom.extensions.builtins.schedule.db_models import ScheduleDefinition
from axiom.infra.skill_dispatch import MCP_SURFACE
from axiom.infra.skills import SkillRegistry

from .conftest import ME, NOW, OTHER

MIGRATION = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "0002_followup_approved_state.py"


def _approve(world, fid, surface="cli", **extra):
    return world.call("followup_mark", surface=surface, id=fid, mark="approved", **extra)


# ---- the transition ----------------------------------------------------------


def test_approved_is_a_state_in_the_model():
    assert "approved" in fm.STATES and "approved" in fm.OWED
    assert "approved" not in fm.ACTIVE and "approved" not in fm.TERMINAL


@pytest.mark.parametrize("start", ["open", "due", "snoozed", "acknowledged", "expired"])
def test_marking_approved_stores_the_state_the_approver_and_the_time(world, start):
    fid = world.call("followup_add", what="drop the old table once approved", due="2h").value["id"]
    store.update(fid, state=start)
    world.clock["now"] = NOW + timedelta(minutes=5)
    r = _approve(world, fid, note="plan approved")
    assert r.ok, r.errors
    assert r.value["state"] == "approved"
    assert r.value["approved_by"] == ME and r.value["approved_at"] == "2026-10-20T12:05:00Z"
    row = store.get(fid)
    assert (row["state"], row["approved_by"]) == ("approved", ME)
    assert row["approved_at"] == NOW + timedelta(minutes=5)
    assert [e["kind"] for e in store.events(fid, kind="approved")] == ["approved"]


def test_approving_stops_the_reminders_and_cancels_the_clock(world):
    fid = world.call("followup_add", what="x", due="2h").value["id"]
    sid = store.get(fid)["schedule_id"]
    _approve(world, fid)
    row = store.get(fid)
    assert row["schedule_id"] is None and row["next_action_at"] is None
    with pulse_store.session_scope() as s:
        assert s.get(ScheduleDefinition, sid).state == "cancelled"


def test_marking_approved_twice_changes_nothing(world):
    fid = world.call("followup_add", what="x", due="2h", shared_with=[OTHER]).value["id"]
    first = _approve(world, fid)
    world.clock["now"] = NOW + timedelta(hours=1)
    second = _approve(world, fid, surface=MCP_SURFACE)
    assert second.ok and second.actions_taken == ["already approved"]
    assert second.value["approved_by"] == first.value["approved_by"] == ME
    assert second.value["approved_at"] == first.value["approved_at"]
    assert len(store.events(fid, kind="approved")) == 1


def test_a_done_followup_cannot_be_approved(world):
    fid = world.call("followup_add", what="x", due="2h").value["id"]
    world.call("followup_done", id=fid, note="finished")
    r = _approve(world, fid)
    assert not r.ok and "already done" in r.errors[0]
    assert store.get(fid)["state"] == "done" and store.get(fid)["approved_by"] is None


def test_an_approved_followup_closes_with_done_and_keeps_its_approver(world):
    fid = world.call("followup_add", what="x", due="2h").value["id"]
    _approve(world, fid)
    r = world.call("followup_done", id=fid, note="applied")
    assert r.ok and r.value["state"] == "done" and r.value["approved_by"] == ME


def test_an_approved_followup_cannot_be_snoozed_and_ack_is_a_no_op(world):
    fid = world.call("followup_add", what="x", due="2h").value["id"]
    _approve(world, fid)
    snooze = world.call("followup_snooze", id=fid, by="24h")
    assert not snooze.ok and "approved" in snooze.errors[0] and "Fix:" in snooze.errors[0]
    ack = world.call("followup_ack", id=fid)
    assert ack.ok and ack.actions_taken == ["already approved"]
    assert store.get(fid)["state"] == "approved"


def test_an_unknown_mark_is_still_refused(world):
    fid = world.call("followup_add", what="x", due="2h").value["id"]
    assert not world.call("followup_mark", id=fid, mark="rejected").ok


# ---- the reports group by state ------------------------------------------------


def test_owed_and_list_group_approved_items_by_state(world):
    a = world.call("followup_add", what="waiting", due="48h").value["id"]
    b = world.call("followup_add", what="approved, not applied", due="1h").value["id"]
    _approve(world, b)
    world.clock["now"] = NOW + timedelta(hours=3)  # b is past due with nothing delivered
    out = world.call("followup_owed").value
    assert [x["id"] for x in out["approved"]] == [b], "approved is answered, so never missed"
    assert out["missed"] == [] and [x["id"] for x in out["open"]] == [a]
    assert "1 approved" in out["summary"] and out["total"] == 2
    listed = world.call("followup_list", state="approved").value
    assert [x["id"] for x in listed["followups"]] == [b]


def test_an_approved_item_is_marked_stalled_after_a_week_and_stays_owed(world):
    fid = world.call("followup_add", what="x", due="2h").value["id"]
    _approve(world, fid)
    assert world.call("followup_show", id=fid).value["stalled"] is False
    world.clock["now"] = NOW + timedelta(days=8)
    v = world.call("followup_show", id=fid).value
    assert v["stalled"] is True and v["state"] == "approved"
    assert [x["id"] for x in world.call("followup_owed").value["approved"]] == [fid]


# ---- the clock leaves an approved item alone -------------------------------------


def test_fire_does_nothing_for_an_approved_followup(world):
    fid = world.call("followup_add", what="x", due="2h").value["id"]
    _approve(world, fid)
    out = engine.fire(fid, registry=None, state_dir=None, now=NOW + timedelta(hours=2),
                      sender=lambda *a: pytest.fail("an approved follow-up must not send"))
    assert out == {"outcome": "nothing_to_do", "state": "approved"}


def test_the_sweep_never_expires_or_rearms_an_approved_followup(world):
    fid = world.call("followup_add", what="x", due="2h").value["id"]
    _approve(world, fid)
    out = engine.sweep(now=NOW + timedelta(days=30))
    assert out["quiet"] is True
    assert store.get(fid)["state"] == "approved"


# ---- the expand-only migration and its backfill ---------------------------------


def _migration():
    spec = importlib.util.spec_from_file_location("program_migration_0002", MIGRATION)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_migration_only_expands():
    mod = _migration()
    assert mod.revision == "0002" and mod.down_revision == "0001"
    text = MIGRATION.read_text(encoding="utf-8")
    assert "drop_column" not in text.split("def downgrade")[0]


def test_backfill_moves_followups_with_an_approved_event_into_the_state(world):
    t = NOW
    open_fid = world.call("followup_add", what="approved in the journal only", due="2h").value["id"]
    done_fid = world.call("followup_add", what="approved then closed", due="2h").value["id"]
    plain = world.call("followup_add", what="never approved", due="2h").value["id"]
    store.add_event(open_fid, "approved", OTHER, now=t + timedelta(minutes=1), dedup_key=f"{open_fid}:approved")
    store.add_event(done_fid, "approved", OTHER, now=t + timedelta(minutes=2), dedup_key=f"{done_fid}:approved")
    store.update(done_fid, state="done", closed_by=ME, closed_at=t + timedelta(minutes=3))
    with store.session_scope() as s:
        conn = s.connection()
        changed = _migration().backfill(conn, schema=None)
        s.commit()
    assert changed == 2
    o, d, p = store.get(open_fid), store.get(done_fid), store.get(plain)
    assert (o["state"], o["approved_by"], o["approved_at"]) == ("approved", OTHER, t + timedelta(minutes=1))
    assert (d["state"], d["approved_by"], d["approved_at"]) == ("done", OTHER, t + timedelta(minutes=2))
    assert (p["state"], p["approved_by"]) == ("open", None)
    with store.session_scope() as s:
        again = _migration().backfill(s.connection(), schema=None)
        s.commit()
    assert again == 0, "the backfill is idempotent"


def test_the_migration_widens_the_state_check_in_its_own_schema():
    text = MIGRATION.read_text(encoding="utf-8")
    assert "'approved'" in text and "ck_followup_state" in text
    assert "schema=SCHEMA" in text


# ---- the CLI and MCP faces --------------------------------------------------------


def test_the_cli_has_an_approve_verb_that_marks_approved():
    from axiom.extensions.builtins.program import cli

    args = cli._parser().parse_args(["followup", "approve", "--id", "fu-1", "--note", "plan approved"])
    assert args.capability == "program.followup_mark" and args.mark == "approved"
    assert args.id == "fu-1" and args.note == "plan approved"


def test_the_cli_state_filter_lists_approved():
    from axiom.extensions.builtins.program import cli

    help_text = cli._parser()._subparsers._group_actions[0].choices["followup"].format_help()
    assert "approve" in help_text


def test_mark_is_reachable_from_the_cli_and_mcp_surfaces(world):
    registry = SkillRegistry()
    skills.bind(registry)
    spec = registry.spec("program.followup_mark")
    assert {"cli", "mcp"} <= set(spec.surfaces)
    fid = world.call("followup_add", what="x", due="2h").value["id"]
    r = _approve(world, fid, surface=MCP_SURFACE)
    assert r.ok and r.value["state"] == "approved"


def test_the_mcp_tool_name_is_stable():
    pytest.importorskip("mcp")
    from axiom.extensions.builtins.mcp.skill_tools import mcp_tool_name

    assert mcp_tool_name("program.followup_mark") == "axiom_program__followup_mark"


def test_approved_at_is_utc_aware_when_read_back(world):
    fid = world.call("followup_add", what="x", due="2h").value["id"]
    _approve(world, fid)
    assert store.get(fid)["approved_at"].tzinfo is not None
    assert store.get(fid)["approved_at"] == datetime(2026, 10, 20, 12, 0, tzinfo=UTC)


def test_the_sqlite_table_has_the_new_columns(world):
    with store.session_scope() as s:
        cols = {c["name"] for c in sa.inspect(s.connection()).get_columns("followup")}
    assert {"approved_by", "approved_at"} <= cols
