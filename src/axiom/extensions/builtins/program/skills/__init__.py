# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Program skills — invocable through the platform SkillRegistry (ADR-056).

Each skill is a plain function ``(params, ctx) -> SkillResult``, namespaced
under the extension's CLI noun: ``program.status``, ``program.render``,
``program.validate``. The CLI verbs are 1:1 thin wrappers; any agent or
harness reaches the identical surface through the registry.

Phase 1 of prd-program shipped the read tool (R1 partial), the renderer,
and the data-file validator over the one-file-per-program contract (R2).
Phase 2 projects the two reads — ``status`` and ``validate`` — onto the
composed MCP through this registry (ADR-073: ``surfaces`` opts in,
``side_effects=False`` makes them read-only tools) and adds the
data-file-only ``drift`` scope (R11). ``render`` writes files and stays on
the CLI.

Phase 3 adds the self-update core: ``sync`` reconciles the data file against
its source and appends the change log (a write, CLI + the scheduled clerk's
heartbeat, never an MCP tool), and ``changes`` answers "what changed since I
last looked" against a per-consumer watermark (a read tool — ``side_effects
=False`` — whose watermark advance is an explicit, opt-in write; see
``changes.py``). The remaining R1 verbs (collect, draft, post, priorities,
attach) arrive with the coordinator phases.
"""

from __future__ import annotations

from axiom.infra.skill_declarations import NextStep, Precondition, Ref
from axiom.infra.skills import SkillRegistry, SkillSpec, default_registry

from . import (
    changes,
    consolidate,
    followup_fire,
    followups,
    invitation,
    items,
    lanes,
    ownership,
    people,
    publish,
    render,
    restore,
    status,
    sync,
    validate,
)

_NAMESPACE = "program"

#: The reads: CLI, the composed MCP, and agent tools (ADR-073).
_READ = ("cli", "mcp", "agent_tool")
#: Writes on the node — never projected past the operator's shell (and the
#: scheduled clerk reaches ``sync`` through the ``cli`` heartbeat command).
#:
#: The mutation verbs (person/lane/item/invite/redeem) are CLI-only for the
#: same reason ``sync`` is: they write the node's authoritative state and must
#: not be reachable as an anonymous MCP tool. The in-body deputy/maintainer
#: gate is the data-driven authority check (ADR-114 is a transport gate and
#: cannot read the data file's deputy); ``surfaces=("cli",)`` is the structural
#: floor. A deployment that wants a mutation over MCP opts it in deliberately
#: by adding ``"mcp"`` here AND declaring ``allowed_principals`` — never
#: anonymous. See spec-program §"Read vs. write exposure".
_CLI_ONLY = ("cli",)
#: Follow-ups: the CLI, the composed MCP and agent tools (ADR-196).
_FOLLOWUP = ("cli", "mcp", "agent_tool")

#: verb → (function, description, inputs, side_effects, surfaces)
_SKILLS = {
    "status": (
        status.run,
        "One parameterized read over the program data file: items with "
        "owner, dates, proposed-or-committed status, percent, and links, "
        "scoped by person, lane, item, schedule, or priorities; or the "
        "drift scope — what the data file alone shows is inconsistent "
        "(unowned items, owners not in people, items with no tracker "
        "binding, empty lanes), labelled data-file-only. Answers only from "
        "the data file — absent is reported as absent, never invented.",
        {"scope": "str!", "key": "str", "fmt": "str", "data": "Path", "explain": "bool"},
        False,
        _READ,
    ),
    "render": (
        render.run,
        "Render the program data file to one static HTML status page in an "
        "output directory. Built-in template, stdlib only; every item id "
        "and every link in the file is present on the page.",
        {"data": "Path", "out": "Path"},
        True,
        _CLI_ONLY,
    ),
    "publish": (
        publish.run,
        "Publish the program to a wiki target: a Markdown status page and a "
        "Gantt PNG written into the wiki repository named in "
        "program.publish.wiki, through git with a one-push GitHub App token "
        "(contents:write on that repository only). Idempotent: no commit when "
        "nothing changed. dry_run renders into out and touches no repository.",
        {"data": "Path", "target": "str", "out": "Path", "dry_run": "bool"},
        True,
        _CLI_ONLY,
    ),
    "validate": (
        validate.run,
        "Check a program data file against the axiom.program/0.1 schema "
        "and report every defect at once, or the file's shape when it is "
        "valid, plus the taxonomy check: open items with no lane or several "
        "(lanes are lane:<slug> labels), epics with no program:<slug> label, "
        "tasks with no epic, bodies missing Owner:/Done when:, placeholder "
        "titles. strict makes taxonomy findings fail the check.",
        {"data": "Path", "strict": "bool"},
        False,
        _READ,
    ),
    "sync": (
        sync.run,
        "Reconcile the program data file against its source(s) and append one "
        "change-log entry per difference. Idempotent: a second run over an "
        "unchanged source logs nothing. source_kind selects the feeder (file "
        "= self-reconcile, gitlab, github, or all); a live feeder that cannot "
        "pass the connector-readiness ladder is skipped loudly, never treated "
        "as 'no changes'. Updates data.json only when a distinct source "
        "changed; reads only read-only sources and writes only the node's own "
        "state. CLI + the scheduled clerk's heartbeat; never an MCP tool.",
        {"data": "Path", "source": "Path", "source_kind": "str"},
        True,
        _CLI_ONLY,
    ),
    "changes": (
        changes.run,
        "What changed since this principal last looked: the change-log "
        "entries after the caller's watermark, with the same owner/dates/"
        "status/percent/links shape as status. Reporting is a read; "
        "advancing the watermark is a write that is the default only on the "
        "operator's CLI and otherwise requires an explicit advance — so the "
        "projected tool stays read-only. --since last (default) or an ISO "
        "timestamp; --peek reports without advancing.",
        {"principal": "str", "since": "str", "peek": "bool", "advance": "bool"},
        False,
        _READ,
    ),
    "ownership": (
        ownership.run,
        "The ownership of an item or lane over time: the current owner from "
        "the data file plus the timeline reconstructed from the change log — "
        "each span a principal with from/to timestamps and who set it. A past "
        "owner is reported accurately even after they leave the roster, "
        "because the timeline is the immutable log, not the current people[]. "
        "Read-only.",
        {"scope": "str!", "key": "str", "data": "Path"},
        False,
        _READ,
    ),
    # ---- the mutation surface (CLI-only; identity-gated in-body) ----------
    "person_add": (
        people.add,
        "Add a program member: a principal (@name:context) layered with a "
        "lane and optional role and accounts. Resolved through the directory "
        "seam when a provider is configured, else accepted as given. "
        "Deputy/maintainer-gated; appends a person_added change-log entry.",
        {"principal": "str!", "lane": "list[str]", "role": "str", "name": "str", "account": "list[str]", "drives": "str", "data": "Path"},
        True,
        _CLI_ONLY,
    ),
    "person_edit": (
        people.edit,
        "Edit a member's name, drives, or accounts (lane/role moves go through "
        "person reassign). Deputy/maintainer-gated; appends person_edited.",
        {"principal": "str!", "name": "str", "drives": "str", "account": "list[str]", "data": "Path"},
        True,
        _CLI_ONLY,
    ),
    "person_remove": (
        people.remove,
        "Remove a member. Refuses if they still own schedule items unless "
        "--reassign-to names another member to take them. Deputy/maintainer-"
        "gated; appends person_removed (and owner_changed for any reassigned "
        "items).",
        {"principal": "str!", "reassign_to": "str", "data": "Path"},
        True,
        _CLI_ONLY,
    ),
    "person_reassign": (
        people.reassign,
        "Move a member to a different set of lanes and/or change their program "
        "role. Deputy/maintainer-gated; appends person_reassigned with old→new.",
        {"principal": "str!", "lane": "list[str]", "role": "str", "data": "Path"},
        True,
        _CLI_ONLY,
    ),
    "lane_add": (
        lanes.add,
        "Add a lane (id, name, optional lead, optional color). Deputy/"
        "maintainer-gated; appends lane_added.",
        {"id": "str!", "name": "str", "lead": "str", "color": "str", "data": "Path"},
        True,
        _CLI_ONLY,
    ),
    "lane_edit": (
        lanes.edit,
        "Edit a lane's name/color, or change its lead. A lead change is a "
        "first-class ownership transition (lane_owner_changed, old→new); a "
        "name/color change appends lane_edited. Deputy/maintainer-gated.",
        {"id": "str!", "name": "str", "lead": "str", "color": "str", "data": "Path"},
        True,
        _CLI_ONLY,
    ),
    "lane_remove": (
        lanes.remove,
        "Remove a lane. Refuses if it still owns schedule items unless "
        "--reassign-to names another lane to take them. Deputy/maintainer-"
        "gated; appends lane_removed.",
        {"id": "str!", "reassign_to": "str", "data": "Path"},
        True,
        _CLI_ONLY,
    ),
    "item_add": (
        items.add,
        "Add a schedule item (id, label, optional owner/lane/dates/status/pct/"
        "issue). An owner with no tracker account gets the ADR-166 proxy "
        "assignment recorded, never posted. Deputy/maintainer-gated; appends "
        "item_added.",
        {"id": "str!", "label": "str!", "owner": "str", "lane": "str", "date": "str", "start": "str", "end": "str", "status": "str", "pct": "int", "issue": "str", "data": "Path"},
        True,
        _CLI_ONLY,
    ),
    "item_edit": (
        items.edit,
        "Edit an item's label/lane/dates/status/pct/issue, or record a person's word on its "
        "delivery (--delivery, the only way it becomes done) or that it is still true (--confirmed) (owner changes go "
        "through item reassign). Deputy/maintainer-gated; logs the matching "
        "field change-kind (date_changed, status_changed, …) or item_edited "
        "for a label.",
        {"id": "str!", "label": "str", "lane": "str", "date": "str", "start": "str", "end": "str", "status": "str", "pct": "int", "issue": "str", "delivery": "str", "confirmed": "bool", "note": "str", "data": "Path"},
        True,
        _CLI_ONLY,
    ),
    "item_remove": (
        items.remove,
        "Remove a schedule item. Deputy/maintainer-gated; appends item_removed.",
        {"id": "str!", "data": "Path"},
        True,
        _CLI_ONLY,
    ),
    "item_reassign": (
        items.reassign,
        "Change an item's owner, recomputing the ADR-166 proxy assignment when "
        "the new owner has no account on the program's tracker system — "
        "recorded on item.assignment, never posted to any tracker. Deputy/"
        "maintainer-gated; logs owner_changed with old→new and who acted.",
        {"id": "str!", "owner": "str!", "data": "Path"},
        True,
        _CLI_ONLY,
    ),
    "invite": (
        invitation.invite,
        "Issue a single-use, expiring invitation to join the program at a lane "
        "and role, riding the platform gate invitation primitive (shrink-only "
        "scope, scrypt-hashed at rest). The code redeems once; the key is "
        "minted on the invitee's side. Deputy/maintainer-gated; appends "
        "invited.",
        {"principal": "str!", "lane": "str!", "role": "str", "name": "str", "account": "list[str]", "expires": "str", "invitations_file": "Path", "data": "Path"},
        True,
        _CLI_ONLY,
    ),
    "redeem": (
        invitation.redeem,
        "Redeem an invitation code and record the program membership (honoring "
        "the missing-account onboarding finding). The code is the "
        "authentication, so this is not deputy-gated. Appends redeemed and "
        "person_added.",
        {"code": "str!", "invitations_file": "Path", "data": "Path"},
        True,
        _CLI_ONLY,
    ),
    # ---- follow-ups (ADR-196): durable reminders, in the composed MCP ------
    # Unlike the mutation surface above, these are opted into MCP on purpose: the
    # point is that a commitment made in any harness lands in Axiom, not in the
    # chat session. They write only the caller's own follow-up records, the
    # calling principal is the transport identity (never a parameter), and a
    # follow-up is invisible to a principal it is not owned by, created by, or
    # shared with. Assigning an owner other than the caller is deputy/maintainer-gated.
    "followup_add": (
        followups.add,
        "Remember to come back to a deferred risky step with a follow-up Axiom keeps itself. "
        "Use it after something risky or irreversible was approved but not finished "
        "(a table swap with an old table to drop, a deploy with a rollback window, a key "
        "rotation overlap), so the reminder outlives this chat session. Propose it to the "
        "person and ask before creating it; do not create one silently. Takes what to come "
        "back to, when (due: '24h', '2d', or an ISO-8601 timestamp), who owns it (default: "
        "the caller), an optional read-only check skill to run at due time so the reminder "
        "carries the current state, and the exact next command. Never put a secret value in "
        "any field.",
        {"what": "str!", "due": "str!", "owner": "str", "check": "str", "check_args": "dict",
         "next_command": "str", "shared_with": "list", "evidence": "list", "ladder": "list"},
        True,
        _FOLLOWUP,
    ),
    "followup_list": (
        followups.list_,
        "List the calling principal's follow-ups (owned, created, or shared with "
        "them), optionally by state (open, due, acknowledged, snoozed, done, expired) "
        "or role. Never returns another principal's follow-ups.",
        {"state": "str", "role": "str", "include_done": "bool", "limit": "int"},
        False,
        _FOLLOWUP,
    ),
    "followup_show": (
        followups.show,
        "One follow-up with its journal (everything that happened to it: armed, "
        "check ran, delivered, acknowledged, snoozed) and the exact commands to "
        "acknowledge, snooze or close it.",
        {"id": "str!"},
        False,
        _FOLLOWUP,
    ),
    "followup_owed": (
        followups.owed,
        "Say what the caller owes: their open follow-ups, missed and due first, or "
        "'nothing owed'. Use it when asked what is pending or due, or before planning the day.",
        {},
        False,
        _FOLLOWUP,
    ),
    "followup_snooze": (
        followups.snooze,
        "Move a follow-up's due time ('until' an ISO timestamp, or 'by' a "
        "duration such as 24h). Starts a new reminder run from the new time.",
        {"id": "str!", "until": "str", "by": "str"},
        True,
        _FOLLOWUP,
    ),
    "followup_ack": (
        followups.ack,
        "Acknowledge a due follow-up: say you have seen it. Stops the reminders "
        "and escalation; it stays owed until closed with followup_done.",
        {"id": "str!", "note": "str"},
        True,
        _FOLLOWUP,
    ),
    "followup_mark": (
        followups.mark,
        "Record a person's decision on a follow-up: mark='approved' when the person approved "
        "the proposal it tracks (an agent's plan). The follow-up's state becomes 'approved' "
        "with the approver and time, its reminders stop, and it stays owed until followup_done. "
        "Marking it twice changes nothing; a done follow-up cannot be approved.",
        {"id": "str!", "mark": "str!", "note": "str"},
        True,
        _FOLLOWUP,
    ),
    "followup_done": (
        followups.done,
        "Close a follow-up with a note on what was found and optional evidence "
        "links. Closing stops everything for it.",
        {"id": "str!", "note": "str", "evidence": "list"},
        True,
        _FOLLOWUP,
    ),
    # The scheduler's two actions (ADR-196). CLI-only: the orchestrator reaches
    # them through its registry; no harness fires one by hand.
    "followup_fire": (
        followup_fire.fire,
        "Run one follow-up's next rung (the scheduler's action): run its read-only "
        "check, compose the reminder from the check's allowlisted output and the exact "
        "next command, deliver through HERALD, and register the next rung. Idempotent: "
        "a fire killed mid-flight is re-run and delivers exactly once.",
        {"followup_id": "str!"},
        True,
        _CLI_ONLY,
    ),
    "followup_sweep": (
        followup_fire.sweep,
        "The follow-up heartbeat (the scheduler's interval action): re-arm any open "
        "follow-up that lost its clock row, expire follow-ups past their horizon, and "
        "mark follow-ups that came due and were never delivered as missed. Quiet when "
        "there is nothing to do.",
        {},
        True,
        _CLI_ONLY,
    ),
    # ---- the entropy pass (prd-program R27): proposals, never applied ------
    "consolidate": (
        consolidate.run,
        "One consolidation pass over the program: a digest of proposals, each with "
        "its evidence (likely duplicates, stale items to close or refresh, missing "
        "lane or owner, items whose work sits in another lane, unlinked repository "
        "work a repo_map rule attributes to an epic, broken cross-links, taxonomy "
        "fixes). Writes nothing to any tracker or to the data file; persists the "
        "digest on the node and, with deliver, sends it once through HERALD. "
        "CLI and the weekly schedule.",
        {"data": "Path", "deliver": "bool", "scheduled": "bool"},
        True,
        _CLI_ONLY,
    ),
    "digest": (
        consolidate.digest,
        "The latest consolidation digest: CLERK's proposals for keeping the program "
        "coherent, each with its evidence and, where the change is the data file's "
        "to make, the program verb that applies it. Optionally filtered by kind. "
        "Read-only; nothing in it has been applied.",
        {"kind": "str"},
        False,
        _READ,
    ),
    # ---- the recovery surface (rolling backup list + restore) -------------
    "snapshots": (
        restore.list_snapshots,
        "List the rolling backups of the program data file, newest first, each "
        "with a short summary (program id/name and people / item / lane counts) "
        "so an operator can tell which prior state to roll back to. A backup is "
        "written on every real change to data.json and pruned to a bounded "
        "retention policy; this read never touches the live file. CLI-only.",
        {"data": "Path"},
        False,
        _CLI_ONLY,
    ),
    "restore": (
        restore.restore,
        "Restore a chosen rolling backup over data.json, atomically, with a "
        "confirmation step (--yes to skip; headless requires it). Pick a backup "
        "with --snapshot <name> or --latest. Restore reads only the backups, "
        "never the live file, so it recovers the program even when the current "
        "data.json is corrupt, truncated, or unreadable. Authorized against the "
        "backup being restored; deputy/maintainer-gated. CLI-only.",
        {"snapshot": "str", "latest": "bool", "yes": "bool", "data": "Path"},
        True,
        _CLI_ONLY,
    ),
}


_FOLLOWUP_ID = Precondition(
    "followup-id", "the id of one of your follow-ups, from program.followup_add or program.followup_list",
    consumes="followup_id", param="id", fix="list yours with 'axi program followup list'",
)

#: Chaining declarations (ADR-185), by verb. The recovery and follow-up surfaces are swept so far.
_CHAINING: dict[str, dict] = {
    "followup_add": dict(
        risk="reversible-write", idempotent=False, requires=(),
        produces=(Ref("followup_id", "pass as id to program.followup_show, _snooze, _ack or _done", field="id"),),
        next_steps=(NextStep("program.followup_show", "ok", "read it back with its journal and the commands to act on it",
                             feeds={"id": "followup_id"}),),
    ),
    "followup_list": dict(
        risk="read",
        next_steps=(NextStep("program.followup_show", "ok", "read one with its journal and the commands to act on it"),),
    ),
    "followup_show": dict(risk="read", requires=(_FOLLOWUP_ID,), next_steps=()),
    "followup_owed": dict(
        risk="read",
        next_steps=(NextStep("program.followup_show", "ok", "read one with its journal and the commands to act on it"),),
    ),
    "followup_snooze": dict(risk="reversible-write", requires=(_FOLLOWUP_ID,), next_steps=()),
    "followup_ack": dict(
        risk="reversible-write", requires=(_FOLLOWUP_ID,),
        next_steps=(NextStep("program.followup_done", "ok", "close it once the work is finished"),),
    ),
    "followup_done": dict(risk="reversible-write", requires=(_FOLLOWUP_ID,), next_steps=()),
    "followup_mark": dict(
        risk="reversible-write", requires=(_FOLLOWUP_ID,),
        next_steps=(NextStep("program.followup_done", "ok", "close it once the work is done"),),
    ),
    "followup_fire": dict(risk="reversible-write", requires=(), next_steps=()),
    # Writes only a generated page and image to the declared wiki; idempotent, no commit when unchanged.
    "publish": dict(risk="reversible-write", requires=(), next_steps=()),
    "followup_sweep": dict(risk="reversible-write", requires=(), next_steps=()),
    # Writes only the node's own digest file and, when asked, one HERALD message.
    "consolidate": dict(
        risk="reversible-write", requires=(),
        next_steps=(NextStep("program.digest", "ok", "read the digest back, filtered by kind"),),
    ),
    "digest": dict(
        risk="read", requires=(),
        next_steps=(NextStep("program.status", "ok", "see the coherence score the proposals would raise"),),
    ),
    "snapshots": dict(
        risk="read",
        produces=(Ref("snapshot_name", "the newest backup; pass as snapshot to program.restore", field="latest"),),
        next_steps=(
            NextStep("program.restore", "produced:snapshot_name",
                     "roll the program back to it (opens a plan; a person approves)",
                     feeds={"snapshot": "snapshot_name"}),
        ),
    ),
    # Replaces data.json with a chosen backup. Reads only the backups, so it works on a corrupt file,
    # and it asks for confirmation; but the file it replaces is gone unless it was itself backed up.
    "restore": dict(
        risk="destructive",
        requires=(Precondition(
            "backup-exists", "there must be a rolling backup of the program data to restore from",
            check=restore.backups_exist,
            fix="backups are written on every change to data.json; list them with 'axi program snapshots'"),),
        next_steps=(NextStep("program.status", "ok", "read the restored program back"),),
    ),
}


def bind(registry: SkillRegistry) -> None:
    """Register every program skill into ``registry``, with its spec."""
    for verb, (fn, description, inputs, side_effects, surfaces) in _SKILLS.items():
        name = f"{_NAMESPACE}.{verb}"
        if registry.has(name):
            continue
        extra = {"idempotent": True, **_CHAINING.get(verb, {})}
        registry.register_skill(
            SkillSpec(
                name=name,
                fn=fn,
                description=description,
                inputs=inputs,
                side_effects=side_effects,
                surfaces=surfaces,
                **extra,
            )
        )


def bind_default() -> SkillRegistry:
    """Bind into the process-local default registry; idempotent."""
    registry = default_registry()
    bind(registry)
    return registry


def verbs() -> list[str]:
    """Verb names without the namespace prefix. Used by the CLI parser."""
    return list(_SKILLS)


__all__ = ["bind", "bind_default", "verbs"]
