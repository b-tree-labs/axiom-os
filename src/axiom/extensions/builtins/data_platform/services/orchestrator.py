# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The data-platform orchestrator service — PULSE's production host.

This is the ``data_platform_orchestrator`` service. The manifest entry
is this module (AEOS §5.1 ``services/``). It was previously a skeleton. It closes the audit gap
"PULSE stores cadences but nothing fires them in production" by hosting
the real dispatch chain:

- **Executor** — :class:`SkillExecutor` (schedule extension): a stored
  cadence's ``action`` string is a qualified skill name invoked through
  the SkillRegistry.
- **Tick loop** — :func:`engine.tick` driven at a configurable interval
  with an injectable clock/sleep (tests call :meth:`tick` manually — no
  wall-clock, no sleeps).
- **Single-flight** — two layers: the PULSE lease (single leader per
  node id) and the fire-log's ``(schedule_id, bucket, params_hash)``
  unique-constraint claim, so one instant fires exactly once even with
  two hosts pointed at the same store.
- **Misfire** — default cadences register with ``fire_once``: an
  overdue instant runs once, then ``next_fire_at`` jumps past the
  missed backlog (no flood after downtime).
- **Authz + audit** — every dispatch writes a ``dispatch`` receipt
  through the extension's ``_authz`` wiring at fire time (the skills
  additionally write their own verb receipts).
- **Alerting** — a dead-lettered dispatch sends one notification that names
  its cause (ADR-249, ADR-252); HERALD's incident stage groups every subject
  failing for one cause into one incident and sends it once. The bus event
  ``data.dispatch.dead_letter`` is still published. The stage's minute tick
  and the daily digest ride this host by manifest declaration (skills publish
  their own ``data.backup.*`` events for in-skill failures).

On startup (and on demand) :meth:`ensure_backup_cadences` projects the
persisted :class:`BackupPolicy` onto PULSE: enabled → a ``data.backup``
cadence on ``policy.schedule`` + a ``data.backup_validate`` cadence on
``policy.validate_schedule`` (registered idempotently, rescheduled on
policy edits); disabled → both paused.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from axiom.extensions.builtins.schedule import api as pulse_api
from axiom.extensions.builtins.schedule import hooks as pulse_hooks
from axiom.extensions.builtins.schedule import store as pulse_store
from axiom.extensions.builtins.schedule.api import Cadence, ScheduleId
from axiom.extensions.builtins.schedule.db_models import ScheduleDefinition
from axiom.extensions.builtins.schedule.engine import (
    EngineContext,
    TickReport,
)
from axiom.extensions.builtins.schedule.engine import (
    tick as engine_tick,
)
from axiom.extensions.builtins.schedule.executor import SkillExecutor
from axiom.extensions.builtins.schedule.lease import LeaseManager
from axiom.infra.paths import get_user_state_dir
from axiom.infra.skills import SkillRegistry

from .. import _authz, _herald
from ..database.backup_policy import (
    cadence_for,
    load_backup_policy,
    validate_policy,
)

_log = logging.getLogger("axiom.data_platform.orchestrator")

BACKUP_ACTION = "data.backup"
VALIDATE_ACTION = "data.backup_validate"
FRESHNESS_ACTION = "data.ingest_freshness"
REFRESH_ACTION = "data.refresh"

#: When the freshness sweep runs. Daily is the right order of magnitude: the
#: failure it exists to catch is a partner feed going quiet for MONTHS, and a
#: check that runs more often than the problem develops only adds noise.
DEFAULT_FRESHNESS_SCHEDULE = "0 9 * * *"
#: The front door's check of every node it can reach (ADR-182 D5a): the
#: outside observer the uptime report needs to tell "down" from "unreachable".
PROBE_ACTION = "data.probe_nodes"
DEFAULT_PROBE_SCHEDULE = "* * * * *"

# Two staleness questions, deliberately not merged into one. `data.refresh`
# asks whether the CDC pull RAN for a connector; `data.ingest_freshness` asks
# whether rows actually LANDED for a feed. A connector can refresh on time
# and deliver nothing, which is the case that looks healthiest and matters
# most, so collapsing them would lose exactly the failure worth catching.

DEFAULT_TICK_INTERVAL_SECONDS = 30.0
#: Default CDC-refresh cadence for an enrolled connector. Override or disable per
#: connector via ``params.refresh_schedule`` / ``params.refresh_enabled=false``.
DEFAULT_REFRESH_SCHEDULE = "@daily"
#: A connector with no successful refresh within this window is stale. Two days
#: gives a daily cadence one missed run of slack. Override per connector via
#: ``params.freshness_window_hours``.
DEFAULT_FRESHNESS_WINDOW_HOURS = 48.0
_TICK_INTERVAL_ENV = "AXI_ORCHESTRATOR_TICK_SECONDS"


class DispatchAuthz:
    """The engine's fire-time ``AuthzClient``: one ``dispatch`` receipt
    per fired instant, written through the extension's GUARD wiring.

    A deny (``AuthorizationDenied``) returns ``False`` so the engine
    records ``authz_denied`` and never executes. GUARD-unavailable falls
    back to ``_authz``'s synthetic permit-with-log (dev posture)."""

    def decide(self, envelope: Any) -> bool:
        action = "unknown"
        if isinstance(envelope, dict):
            action = str(envelope.get("action") or "unknown")
        try:
            with _authz.action(
                verb="dispatch",
                resource=f"data-platform://schedule/{action}",
            ) as act:
                _log.info("dispatch authorized: %s (receipt %s)", action, act.receipt_id)
            return True
        except Exception as exc:  # noqa: BLE001 — deny is a result, not a crash
            _log.warning("dispatch DENIED for %s: %s", action, exc)
            return False


class OrchestratorService:
    """Long-running scheduler host (manifest service
    ``data_platform_orchestrator``).

    Deterministic by construction: ``clock`` and ``sleep_fn`` are
    injectable, and :meth:`tick` is callable directly so tests drive
    synthetic time. Production entry is :meth:`run` /
    :meth:`run_forever`.
    """

    def __init__(
        self,
        *,
        registry: SkillRegistry | None = None,
        state_dir: Path | None = None,
        clock: Callable[[], datetime] | None = None,
        tick_interval_seconds: float | None = None,
        node_id: str | None = None,
        lease_ttl_seconds: int = 30,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        if registry is None:
            from .. import skills as data_skills

            registry = data_skills.bind_default()
            _bind_hosted_skills(registry)
        self._registry = registry
        self._state_dir = Path(state_dir) if state_dir else get_user_state_dir()
        self._clock = clock or (lambda: datetime.now(UTC))
        if tick_interval_seconds is None:
            tick_interval_seconds = float(
                os.environ.get(_TICK_INTERVAL_ENV, DEFAULT_TICK_INTERVAL_SECONDS)
            )
        self._tick_interval = float(tick_interval_seconds)
        self._sleep = sleep_fn or time.sleep
        self._stop = threading.Event()
        # Set by the supervisor (SIGUSR1) once any previous copy has exited:
        # only then is every pending fire an orphan (ADR-182 D3).
        self._sole = threading.Event()
        self._alerts_attached = False

        node = node_id or f"{socket.gethostname()}-{os.getpid()}"
        self._engine_ctx = EngineContext(
            session=pulse_store.session_scope,
            authz=DispatchAuthz(),
            fire_log=pulse_store.SqlFireLog(),
            executor=SkillExecutor(self._registry, state_dir=self._state_dir, logger=_log),
            lease=LeaseManager(node_id=node, ttl_seconds=lease_ttl_seconds),
            now_fn=self._clock,
        )

    # -- alerting -----------------------------------------------------------

    def attach_alerts(self) -> None:
        """Wire dead-letter → HERALD. Idempotent per service instance."""
        if self._alerts_attached:
            return
        pulse_hooks.register(pulse_hooks.ON_DEAD_LETTER, self._on_dead_letter)
        self._alerts_attached = True

    def _on_dead_letter(self, payload: dict[str, Any]) -> None:
        """A dead-lettered fire sends a notification that names its cause
        (ADR-249, ADR-252).

        Because it names a cause, HERALD holds it as an incident with every
        other subject failing for the same reason and sends it once. The bus
        event this hook always published is still published by
        ``publish_event``.
        """
        from axiom.infra.schema_currency import SCHEMA_PAUSE_REASON, is_schema_error

        if is_schema_error(payload.get("error")):
            # The database is behind this version: retrying cannot help and the job is not
            # at fault. Pause it with the fix in the reason; this pass sends one notice for
            # every job it paused, and the schema update resumes them.
            schedule_id = payload.get("schedule_id")
            try:
                if schedule_id:
                    pulse_api.pause(schedule_id, reason=SCHEMA_PAUSE_REASON)
            except Exception:  # noqa: BLE001 - the notice still goes out
                _log.exception("could not pause schedule %s after a schema error", schedule_id)
            if not hasattr(self, "_schema_paused"):
                self._schema_paused = []
            self._schema_paused.append(str(payload.get("action") or "unknown"))
            return
        cause = dead_letter_cause(payload)
        _herald.publish_event(
            "data.dispatch.dead_letter",
            dead_letter_summary(cause),
            priority="high",
            payload={
                "action": cause.action,
                "schedule_id": payload.get("schedule_id"),
                "error": payload.get("error"),
            },
            cause=cause,
        )

    # -- BackupPolicy → PULSE projection -------------------------------------

    def ensure_backup_cadences(self, *, now: datetime | None = None) -> dict:
        """Project the persisted BackupPolicy onto PULSE cadences.

        Idempotent: registers missing cadences, reschedules on policy
        edits, pauses when the policy is disabled/absent, resumes on
        re-enable. Returns a small report dict.
        """
        now = now or self._clock()
        policy = load_backup_policy(state_dir=self._state_dir)
        report: dict[str, Any] = {
            "enabled": bool(policy and policy.enabled),
            "errors": [],
            BACKUP_ACTION: None,
            VALIDATE_ACTION: None,
        }

        if policy is None or not policy.enabled:
            for action in (BACKUP_ACTION, VALIDATE_ACTION):
                for row in self._managed_rows(action):
                    if row.state == "active":
                        pulse_api.pause(ScheduleId(row.id), "backup policy disabled", now=now)
                        report[action] = f"paused:{row.id}"
            return report

        errors = validate_policy(policy)
        if errors:
            report["errors"] = errors
            _log.error("backup policy invalid — cadences NOT registered: %s", errors)
            return report

        for action, schedule_str in (
            (BACKUP_ACTION, policy.schedule),
            (VALIDATE_ACTION, policy.validate_schedule),
        ):
            cadence = cadence_for(schedule_str)
            existing = self._managed_rows(action)
            if not existing:
                sid = pulse_api.register(
                    envelope={"action": action, "params": {}},
                    cadence=cadence,
                    action=action,
                    description=f"BackupPolicy: {action} @ {schedule_str}",
                    extension="data_platform",
                    retry_policy={"max_attempts": 1},
                    misfire_policy="fire_once",  # run-once-if-overdue
                    now=now,
                )
                report[action] = f"registered:{sid}"
                continue

            row = existing[0]
            if row.state == "paused":
                pulse_api.resume(ScheduleId(row.id), now=now)
                report[action] = f"resumed:{row.id}"
            if not _cadence_matches(row.cadence_kind, row.cadence_payload, cadence):
                pulse_api.reschedule(ScheduleId(row.id), cadence=cadence, now=now)
                report[action] = f"rescheduled:{row.id}"
            if report[action] is None:
                report[action] = f"unchanged:{row.id}"
        return report

    def ensure_freshness_cadence(self, *, now: datetime | None = None) -> dict:
        """Register the daily ingest-freshness sweep on PULSE.

        **Deliberately not opt-in.** The defect this closes is that a partner
        feed went quiet for four months and nothing said so; a check an
        operator has to remember to enable is the same defect with an extra
        step. It is read-only, so the cost of it being on is one query a day.

        ``alert=True`` is passed HERE and nowhere else. The skill is silent when
        a human runs it — inspecting freshness should not page anyone — and
        raises HERALD only on the scheduled sweep. That asymmetry is the whole
        reason the cadence carries params at all.

        Idempotent, like its backup sibling: registers when missing, reschedules
        when the cadence changed, resumes if someone paused it.
        """
        now = now or self._clock()
        report: dict[str, Any] = {FRESHNESS_ACTION: None}
        cadence = cadence_for(DEFAULT_FRESHNESS_SCHEDULE)
        existing = self._managed_rows(FRESHNESS_ACTION)

        if not existing:
            sid = pulse_api.register(
                envelope={"action": FRESHNESS_ACTION, "params": {"alert": True}},
                cadence=cadence,
                action=FRESHNESS_ACTION,
                description=(
                    f"ingest freshness sweep @ {DEFAULT_FRESHNESS_SCHEDULE} "
                    "(alerts on newly stale feeds)"
                ),
                extension="data_platform",
                # One attempt. A retry would re-run a read-only sweep whose
                # finding has not changed, and the dedup key would suppress the
                # second alert anyway — so a retry buys nothing and hides the
                # fact that the sweep failed.
                retry_policy={"max_attempts": 1},
                misfire_policy="fire_once",
                now=now,
            )
            report[FRESHNESS_ACTION] = f"registered:{sid}"
            return report

        row = existing[0]
        if row.state == "paused":
            pulse_api.resume(ScheduleId(row.id), now=now)
            report[FRESHNESS_ACTION] = f"resumed:{row.id}"
        if not _cadence_matches(row.cadence_kind, row.cadence_payload, cadence):
            pulse_api.reschedule(ScheduleId(row.id), cadence=cadence, now=now)
            report[FRESHNESS_ACTION] = f"rescheduled:{row.id}"
        if report[FRESHNESS_ACTION] is None:
            report[FRESHNESS_ACTION] = f"unchanged:{row.id}"
        return report

    def ensure_probe_cadence(self, *, now: datetime | None = None) -> dict:
        """Register the every-minute check of reachable nodes on PULSE.

        Not opt-in, like the freshness sweep: it is read-only, it checks only
        nodes that advertise an address, and an outside observer someone has to
        remember to enable leaves every outage on the reachable nodes
        unattributed. One attempt, no retry: the next minute is the retry.
        """
        now = now or self._clock()
        report: dict[str, Any] = {PROBE_ACTION: None}
        cadence = cadence_for(DEFAULT_PROBE_SCHEDULE)
        existing = self._managed_rows(PROBE_ACTION)
        if not existing:
            sid = pulse_api.register(
                envelope={"action": PROBE_ACTION, "params": {}},
                cadence=cadence,
                action=PROBE_ACTION,
                description=f"front-door check of reachable nodes @ {DEFAULT_PROBE_SCHEDULE}",
                extension="data_platform",
                retry_policy={"max_attempts": 1},
                misfire_policy="fire_once",
                now=now,
            )
            report[PROBE_ACTION] = f"registered:{sid}"
            return report
        row = existing[0]
        if row.state == "paused":
            pulse_api.resume(ScheduleId(row.id), now=now)
            report[PROBE_ACTION] = f"resumed:{row.id}"
        if not _cadence_matches(row.cadence_kind, row.cadence_payload, cadence):
            pulse_api.reschedule(ScheduleId(row.id), cadence=cadence, now=now)
            report[PROBE_ACTION] = f"rescheduled:{row.id}"
        if report[PROBE_ACTION] is None:
            report[PROBE_ACTION] = f"unchanged:{row.id}"
        return report

    def ensure_declared_schedules(self) -> dict[str, list[str]]:
        """Put every extension's ``hosted = true`` schedules on PULSE. Idempotent.

        Extensions contribute scheduled jobs by declaration alone
        (``[[extension.schedule]]`` with ``hosted = true`` in their manifest); this
        host names none of them. Their skills are bound by
        ``_bind_hosted_skills`` from the same declarations. An optional extension
        a node has not turned on contributes nothing, and its rows are paused.
        """
        from axiom.extensions.builtins.schedule.install import sync_hosted_schedules

        result = sync_hosted_schedules(_discovered_extensions(), now=self._clock())
        return {"registered": result.registered, "skipped": result.skipped, "errors": result.errors}

    def ensure_kit_automation_cadences(self) -> dict:
        """Project the promoted kit automations onto PULSE (ADR-203). Idempotent.

        ``kit-approve`` and ``kit-retire`` already do this after they commit;
        this is the catch-up for an approval whose scheduler update failed. A
        node with no kit registry, or none with automations, is left alone.
        """
        import psycopg

        from .._dsn import resolve_dsn
        from ..kit import automations

        dsn = resolve_dsn({})
        with psycopg.connect(dsn) as conn:
            present = conn.execute("SELECT to_regclass('kit_registry.automations')").fetchone()[0]
            count = conn.execute("SELECT count(*) FROM kit_registry.automations").fetchone()[0] \
                if present else 0
        if not count and not automations.schedule_state(None):
            return {}
        return automations.sync_cadences(dsn)

    def ensure_adoption_cadences(self, *, now: datetime | None = None) -> dict:
        """Project the unattended adoption jobs onto PULSE.

        A job (``axi data adopt-timeseries <table> --schedule``) is a cadence
        like the others here: a scheduled job has one active cadence, a done or
        halted job has it paused, a removed job has it cancelled. Idempotent, so
        a restart of this service after a reboot or a crash re-establishes
        exactly the cadences the jobs call for, and the copy resumes from its
        ledger on the next fire.
        """
        from ..timeseries import adopt_service, adopt_watch

        now = now or self._clock()
        report = adopt_service.sync_cadences(self._state_dir, now=now)
        # The watch rides the same tick: active while a copy is in progress or a
        # fault is raised, paused (not removed) when there is nothing to watch.
        report["(watch)"] = adopt_watch.sync_watch_cadence(self._state_dir, now=now)
        return report

    def _managed_rows(self, action: str) -> list[ScheduleDefinition]:
        """Non-cancelled schedule rows for one of our managed actions."""
        with pulse_store.session_scope() as s:
            rows = (
                s.query(ScheduleDefinition)
                .filter(ScheduleDefinition.action == action)
                .filter(ScheduleDefinition.state != "cancelled")
                .order_by(ScheduleDefinition.created_at)
                .all()
            )
            for r in rows:
                s.expunge(r)
            return rows

    # -- connector CDC refresh → PULSE projection ----------------------------

    def ensure_refresh_cadences(self, *, now: datetime | None = None) -> dict:
        """Project enrolled connectors onto daily CDC-refresh cadences.

        Every enrolled connector gets a ``data.refresh`` cadence (default
        ``@daily``) so incremental Box/RAG ingest runs on a schedule instead of
        by hand — the gap that let ! Operations go a month stale. Idempotent:
        registers missing cadences, reschedules on a changed
        ``params.refresh_schedule``, pauses a connector that is removed or sets
        ``params.refresh_enabled=false``, resumes on re-enable. One action serves
        every connector; the connector is carried in the fire-time envelope
        (``capability_envelope.params.connector``) so ``data.refresh`` receives it.
        """
        from ..agents.plinth.connectors import list_connectors

        now = now or self._clock()
        report: dict[str, Any] = {"cadences": {}, "errors": []}

        desired: dict[str, tuple[Cadence, str]] = {}
        for c in list_connectors(state_dir=self._state_dir):
            if c.params.get("refresh_enabled", "true").strip().lower() == "false":
                continue
            if not _refreshable(c.kind):
                # A tabular kind is pushed to (push), or pulled by its own lane
                # (edge_pull, tabular ingest). data.refresh is the document CDC
                # pull, so scheduling it here only fails: on one node it failed
                # every push connector nightly and mailed the owner each one.
                continue
            schedule_str = c.params.get("refresh_schedule", DEFAULT_REFRESH_SCHEDULE)
            try:
                desired[c.name] = (cadence_for(schedule_str), schedule_str)
            except Exception as exc:  # noqa: BLE001 — one bad string never sinks the rest
                report["errors"].append(f"{c.name}: bad refresh_schedule {schedule_str!r}: {exc}")

        existing = self._refresh_rows_by_connector()

        for name, (cadence, schedule_str) in desired.items():
            rows = existing.get(name, [])
            if not rows:
                sid = pulse_api.register(
                    envelope={"action": REFRESH_ACTION, "params": {"connector": name}},
                    cadence=cadence,
                    action=REFRESH_ACTION,
                    description=f"CDC refresh: {name} @ {schedule_str}",
                    extension="data_platform",
                    retry_policy={"max_attempts": 2},
                    misfire_policy="fire_once",  # run-once-if-overdue; the next tick catches up
                    now=now,
                )
                report["cadences"][name] = f"registered:{sid}"
                continue
            row = rows[0]
            outcome = None
            if row.state == "paused":
                pulse_api.resume(ScheduleId(row.id), now=now)
                outcome = f"resumed:{row.id}"
            if not _cadence_matches(row.cadence_kind, row.cadence_payload, cadence):
                pulse_api.reschedule(ScheduleId(row.id), cadence=cadence, now=now)
                outcome = f"rescheduled:{row.id}"
            report["cadences"][name] = outcome or f"unchanged:{row.id}"

        # Pause cadences for connectors no longer enrolled or now disabled.
        for name, rows in existing.items():
            if name in desired:
                continue
            for row in rows:
                if row.state == "active":
                    pulse_api.pause(
                        ScheduleId(row.id), "connector removed or refresh disabled", now=now
                    )
                    report["cadences"][name] = f"paused:{row.id}"
        return report

    def _refresh_rows_by_connector(self) -> dict[str, list[ScheduleDefinition]]:
        """Non-cancelled ``data.refresh`` rows grouped by their envelope connector."""
        out: dict[str, list[ScheduleDefinition]] = {}
        with pulse_store.session_scope() as s:
            rows = (
                s.query(ScheduleDefinition)
                .filter(ScheduleDefinition.action == REFRESH_ACTION)
                .filter(ScheduleDefinition.state != "cancelled")
                .order_by(ScheduleDefinition.created_at)
                .all()
            )
            for r in rows:
                env = r.capability_envelope or {}
                conn = str((env.get("params") or {}).get("connector") or "")
                s.expunge(r)
                if conn:
                    out.setdefault(conn, []).append(r)
        return out

    # -- ingest freshness (never-stale detector) -----------------------------

    def refresh_freshness_report(self, *, now: datetime | None = None) -> dict:
        """Detect connectors whose CDC ingest has gone stale, and alert.

        For each connector with an active ``data.refresh`` cadence, the newest
        ``success`` in the fire-log must be within its freshness window (default
        48h). No success within the window → HERALD ``data.refresh.stale`` (one
        per connector, deduped). A just-registered cadence gets a grace period —
        it can't be stale before it has had a window's chance to fire — so a
        fresh enrolment never false-alarms. This is the detector that would have
        caught ! Operations going dark for a month.
        """
        from ..agents.plinth.connectors import list_connectors

        now = now or self._clock()
        windows: dict[str, float] = {}
        for c in list_connectors(state_dir=self._state_dir):
            try:
                windows[c.name] = float(
                    c.params.get("freshness_window_hours", DEFAULT_FRESHNESS_WINDOW_HOURS)
                )
            except (TypeError, ValueError):
                windows[c.name] = DEFAULT_FRESHNESS_WINDOW_HOURS

        report: dict[str, Any] = {"connectors": {}, "stale": []}
        for conn, rows in self._refresh_rows_by_connector().items():
            active = [r for r in rows if r.state == "active"]
            if not active:
                continue
            window = timedelta(hours=windows.get(conn, DEFAULT_FRESHNESS_WINDOW_HOURS))
            last_success = _as_utc(self._last_refresh_success([r.id for r in active]))
            fresh = last_success is not None and (now - last_success) <= window
            ages = [now - _as_utc(r.created_at) for r in active if r.created_at]
            in_grace = last_success is None and ages and min(ages) < window
            stale = not fresh and not in_grace
            report["connectors"][conn] = {
                "last_success": last_success.isoformat() if last_success else None,
                "window_hours": window.total_seconds() / 3600,
                "stale": stale,
            }
            if stale:
                report["stale"].append(conn)
                hours = int(window.total_seconds() // 3600)
                _herald.publish_event(
                    "data.refresh.stale",
                    "A source's scheduled refresh has not succeeded within its freshness window.",
                    priority="high",
                    dedup_key=f"data.refresh.stale:{conn}",
                    payload={
                        "connector": conn,
                        "last_success": report["connectors"][conn]["last_success"],
                        "window_hours": report["connectors"][conn]["window_hours"],
                    },
                    # One cause for every source whose refresh is overdue, so they fold
                    # into one incident (the HERALD quality PRD D6).
                    cause=_herald.condition(
                        "refresh_stale",
                        "data.refresh",
                        str(conn),
                        "RefreshOverdue",
                        why=f"no refresh has succeeded within the freshness window ({hours} hours here)",
                        evidence_ref=f"connector:{conn}",
                    ),
                )
        return report

    @staticmethod
    def _last_refresh_success(schedule_ids: list[str]) -> datetime | None:
        """Newest successful fire across a connector's refresh cadence rows."""
        if not schedule_ids:
            return None
        from sqlalchemy import func

        from axiom.extensions.builtins.schedule.db_models import ScheduleFireLog

        with pulse_store.session_scope() as s:
            return (
                s.query(func.max(ScheduleFireLog.intended_fire_at))
                .filter(ScheduleFireLog.schedule_id.in_(schedule_ids))
                .filter(ScheduleFireLog.outcome == "success")
                .scalar()
            )

    # -- the loop -------------------------------------------------------------

    def tick(self) -> TickReport:
        """One engine tick at the injected clock's now. Test entry point."""
        report = engine_tick(self._engine_ctx)
        self._send_schema_notice()
        return report

    def _send_schema_notice(self) -> None:
        """One notice for every job this pass paused because the database is behind."""
        jobs = sorted(set(getattr(self, "_schema_paused", []) or []))
        if not jobs:
            return
        self._schema_paused = []
        cli = _brand_cli()
        count = f"{len(jobs)} scheduled job" + ("s" if len(jobs) != 1 else "")
        _herald.publish_event(
            "data.dispatch.schema_behind",
            f"Axiom paused {count} because the database is behind this version: {', '.join(jobs)}. "
            f"They resume by themselves after the schema update runs; to run it now: `{cli} db migrate upgrade`.",
            priority="high",
            payload={"jobs": jobs},
        )

    def sync_cadences(self) -> None:
        """Put every declared and policy-driven cadence on PULSE. Each in its own try."""
        try:
            _log.info("declared schedules: %s", self.ensure_declared_schedules())
        except Exception:  # noqa: BLE001 — the loop must come up regardless
            _log.exception("ensure_declared_schedules failed at startup")
        try:
            report = self.ensure_backup_cadences()
            _log.info("backup cadences synced: %s", report)
        except Exception:  # noqa: BLE001 — the loop must come up regardless
            _log.exception("ensure_backup_cadences failed at startup")
        # Each cadence syncs in its OWN try. One failing to project must not
        # take the others down with it — they are independent, and a broken
        # backup policy is not a reason to stop watching partner data.
        try:
            report = self.ensure_freshness_cadence()
            _log.info("freshness cadence synced: %s", report)
        except Exception:  # noqa: BLE001 — the loop must come up regardless
            _log.exception("ensure_freshness_cadence failed at startup")
        try:
            probe_report = self.ensure_probe_cadence()
            _log.info("probe cadence synced: %s", probe_report)
        except Exception:  # noqa: BLE001 — the loop must come up regardless
            _log.exception("ensure_probe_cadence failed at startup")
        try:
            refresh_report = self.ensure_refresh_cadences()
            _log.info("refresh cadences synced: %s", refresh_report)
        except Exception:  # noqa: BLE001 — the loop must come up regardless
            _log.exception("ensure_refresh_cadences failed at startup")
        try:
            adoption_report = self.ensure_adoption_cadences()
            if any(v != "none" for v in adoption_report.values()):
                _log.info("adoption cadences synced: %s", adoption_report)
        except Exception:  # noqa: BLE001 — the loop must come up regardless
            _log.exception("ensure_adoption_cadences failed at startup")
        try:
            kit_report = self.ensure_kit_automation_cadences()
            if kit_report:
                _log.info("kit automation cadences synced: %s", kit_report)
        except Exception:  # noqa: BLE001 — the loop must come up regardless
            _log.exception("ensure_kit_automation_cadences failed at startup")
        try:
            fresh_report = self.refresh_freshness_report()
            if fresh_report["stale"]:
                _log.warning("stale connectors at startup: %s", fresh_report["stale"])
        except Exception:  # noqa: BLE001 — the loop must come up regardless
            _log.exception("refresh_freshness_report failed at startup")

    def run_once(self, *, sync: bool) -> None:
        """One pass: optionally re-sync the cadences, recover orphaned fires, tick once.

        What a host that wakes on a timer runs (the Background Service, on a machine
        with no systemd), instead of a long-lived loop of its own.
        """
        self.attach_alerts()
        if sync:
            self.sync_cadences()
        self._reconcile(stale_after_seconds=None, owner_aware=True)
        self.tick()

    def run_forever(self, stop_event: threading.Event | None = None) -> None:
        """The production loop: cadence sync, then tick/sleep until stopped."""
        stop = stop_event or self._stop
        self.attach_alerts()
        self.sync_cadences()
        # A fire records the process that claimed it, so this copy can tell on
        # its own which pending fires are orphans: the owner is dead (any age,
        # no signal needed: a plain systemd restart after a kill -9 never sends
        # one) versus alive (a copy still draining; left alone). Only a fire
        # with no recorded owner still waits for age, or for the supervisor.
        self._reconcile(stale_after_seconds=None, owner_aware=True)
        _signal_ready()
        _install_switch_signals(self)
        while not stop.is_set():
            self.reconcile_if_sole()
            try:
                self.tick()
            except Exception:  # noqa: BLE001 — one bad tick never kills the host
                _log.exception("orchestrator tick failed")
            self._sleep(self._tick_interval)

    def become_sole(self) -> None:
        """No other copy of this service is running (the supervisor's SIGUSR1)."""
        self._sole.set()

    def reconcile_if_sole(self) -> None:
        """Recover every pending fire once this copy is the only one.

        Called between ticks, so none of the pending rows can be this copy's
        own work in flight: ticks run their fires to completion.
        """
        if self._sole.is_set():
            self._sole.clear()
            self._reconcile(stale_after_seconds=0)

    def _reconcile(self, *, stale_after_seconds: int | None, owner_aware: bool = False) -> None:
        from axiom.extensions.builtins.schedule.recovery import reconcile_pending

        kw: dict[str, Any] = {} if stale_after_seconds is None else {"stale_after_seconds": stale_after_seconds}
        if owner_aware:
            kw["owner_aware"] = True
        try:
            report = reconcile_pending(self._clock(), **kw)
            if report["reran"] or report["flagged"]:
                _log.warning("reconciled interrupted fires: %s", report)
        except Exception:  # noqa: BLE001 — recovery must not keep the loop down
            _log.exception("reconcile_pending failed")

    def run(self) -> None:  # pragma: no cover — thin alias for the service entry
        self.run_forever()

    def stop(self) -> None:
        self._stop.set()


def _discovered_extensions() -> list[Any]:
    try:
        from axiom.extensions.discovery import discover_extensions

        return discover_extensions()
    except Exception:  # noqa: BLE001 — no discovery means nothing declared, never a dead host
        _log.exception("extension discovery failed; no declared schedules this start")
        return []


def _declares_hosted_schedule(ext: Any) -> bool:
    from axiom.infra.toml_compat import tomllib

    try:
        data = tomllib.loads((Path(ext.root) / "axiom-extension.toml").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return False
    blocks = data.get("extension", {}).get("schedule", [])
    return isinstance(blocks, list) and any(isinstance(b, dict) and b.get("hosted") is True for b in blocks)


def _bind_hosted_skills(registry: SkillRegistry) -> None:
    """Bind the skills of every enabled extension that declares a hosted schedule.

    PULSE stores an action as a qualified skill name and this host's registry
    resolves it, so an extension whose actions ride the schedule has to be in
    the registry or its rows fail as "no skill registered". Which extensions
    those are is read from their manifests (``[[extension.schedule]]`` with
    ``hosted = true``); this host names none of them and imports nothing an
    extension has not declared. An optional extension a node has not turned on
    is skipped.
    """
    import importlib

    from axiom.extensions.discovery import _extension_source_package

    for ext in _discovered_extensions():
        if not getattr(ext, "enabled", True) or not _declares_hosted_schedule(ext):
            continue
        pkg = _extension_source_package(ext)
        candidates = [f"{pkg}.extensions.builtins.{ext.name}.skills"] if pkg else []
        for name in candidates:
            try:
                module = importlib.import_module(name)
                binder = getattr(module, "bind", None)
                if callable(binder):
                    binder(registry)
                    break
            except Exception:  # noqa: BLE001 — one extension must not stop the host
                _log.exception("could not bind the %s skills; its scheduled actions will not run here", ext.name)


def _brand_cli() -> str:
    """The command this install's people type (a consumer layer may rename it)."""
    try:
        from axiom.infra.branding import get_branding

        return get_branding().cli_name or "axi"
    except Exception:  # noqa: BLE001
        return "axi"


def dead_letter_cause(payload: dict[str, Any]) -> Any:
    """The :class:`Cause` a dead-lettered fire names (ADR-249, ADR-252).

    The subject is what the envelope was about (a connector, a feed), so every
    subject failing for one cause folds into one incident. The structured
    ``unmet`` the failed result carried (ADR-185) travels with it; the
    exception text does not, it stays in the logs.
    """
    from axiom.extensions.builtins.notifications.incidents.model import Cause, Unmet

    action = str(payload.get("action") or "unknown")
    envelope = payload.get("envelope") or {}
    params = envelope.get("params") if isinstance(envelope, dict) else None
    params = params if isinstance(params, dict) else {}
    # Never the schedule's row id: nobody can read it (prd-notices NT-NM-1). A job with no
    # connector or feed is named by the work it does; the row id stays in ``detail``.
    named = params.get("connector") or params.get("feed") or params.get("subject")
    subject = str(named or action)
    subject_name = str(named) if named else f"the scheduled {_job_words(action)} job"
    unmet = tuple(
        Unmet(id=str(u.get("id") or "unmet"), why=str(u.get("why") or ""), fix=str(u.get("fix") or ""))
        for u in (payload.get("unmet") or [])
        if isinstance(u, dict)
    )
    intended = payload.get("intended_fire_at")
    stamp = intended.isoformat() if hasattr(intended, "isoformat") else str(intended or "")
    return Cause(
        area="schedule",
        kind="dispatch_dead_letter",
        action=action,
        subject=subject,
        error_class=str(payload.get("error_class") or "SkillFailed"),
        unmet=unmet,
        evidence_ref=f"fire:{payload.get('schedule_id') or ''}@{stamp}",
        detail={"schedule_id": payload.get("schedule_id")},
        subject_name=subject_name,
    )


def _job_words(action: str) -> str:
    """``data.ingest_freshness`` -> ``data ingest freshness``."""
    return " ".join(action.replace("_", " ").replace(".", " ").split()) or "unnamed"


def dead_letter_summary(cause: Any) -> str:
    """One plain sentence for a dead-lettered fire: no exception text, no paths, no row ids."""
    reason = f" because {cause.unmet[0].why.rstrip('.')}" if cause.unmet and cause.unmet[0].why else ""
    name = getattr(cause, "subject_name", "") or cause.subject
    job = f"the scheduled {_job_words(cause.action)} job"
    if name == job:
        return f"{job[:1].upper()}{job[1:]} failed{reason}, and gave up until its next run."
    return f"The scheduled job {cause.action} failed for {name}{reason}, and gave up until its next run."


def _signal_ready() -> None:
    """Tell a supervisor this copy has finished starting (ADR-182 D3)."""
    fd = os.environ.pop("AXI_READY_FD", None)
    if fd is None:
        return
    try:
        os.write(int(fd), b"R")
        os.close(int(fd))
    except OSError:
        _log.warning("could not signal readiness on fd %s", fd)


def _install_switch_signals(svc: OrchestratorService) -> None:
    """SIGTERM drains (finish the current tick, then stop); SIGUSR1 = sole copy."""
    import signal

    # Only under a supervisor: an in-process caller (a test, an embedding host)
    # owns its own signal handling and must not have it replaced.
    if not os.environ.get("AXI_SUPERVISED"):
        return
    if threading.current_thread() is not threading.main_thread():
        return
    signal.signal(signal.SIGTERM, lambda *_: svc.stop())
    if hasattr(signal, "SIGUSR1"):
        signal.signal(signal.SIGUSR1, lambda *_: svc.become_sole())


def _as_utc(dt: datetime | None) -> datetime | None:
    """Coerce a possibly-naive stored timestamp to UTC-aware. Postgres round-trips
    tz; SQLite (tests) drops it, so normalize before any datetime arithmetic."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _refreshable(kind: str) -> bool:
    """Whether ``data.refresh`` (the document CDC pull) applies to this kind.

    Only document-shaped kinds are refreshed. A kind this process has no
    provider for reads as document, the platform's default shape, so an
    unknown kind keeps the cadence it had.
    """
    from ..sources import default_source_kind_registry
    from ..sources.contracts import source_shape

    try:
        provider = default_source_kind_registry().get(kind)
    except Exception:  # noqa: BLE001 — unknown kind: keep the default
        return True
    return source_shape(provider) == "document"


def _cadence_matches(kind: str, payload: dict, cadence: Cadence) -> bool:
    """Does a stored row's cadence equal the policy's desired cadence?"""
    if kind != cadence.kind:
        return False
    payload = payload or {}
    if cadence.kind == "cron":
        return payload.get("cron_expr") == cadence.cron
    if cadence.kind == "interval":
        return payload.get("interval_seconds") == int(cadence.interval.total_seconds())
    if cadence.kind == "rrule":
        return payload.get("rrule") == cadence.rrule
    return True  # one_shot has no payload


__all__ = [
    "dead_letter_cause",
    "dead_letter_summary",
    "BACKUP_ACTION",
    "DEFAULT_FRESHNESS_SCHEDULE",
    "DEFAULT_REFRESH_SCHEDULE",
    "DEFAULT_TICK_INTERVAL_SECONDS",
    "FRESHNESS_ACTION",
    "REFRESH_ACTION",
    "VALIDATE_ACTION",
    "DispatchAuthz",
    "OrchestratorService",
]
