# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""What happens to a workload after it is admitted: placed, settled, cancelled, started from the queue.

``Host`` holds a store, a backend (the four calls of ``backend.py``) and the
run manager, and moves both records together: every change to a workload is a
receipt in its chain, and the run's state follows.

* **place**: an admitted workload that may start is submitted to the backend
  and the backend's job id is recorded, so a restart re-attaches.
* **step**: a workload's next step. A cancelled, failed or orphaned parent
  cancels the child here, at its next step and not before (ADR-276 rule 5).
  Otherwise the backend is polled; a finished run completes the workload with
  outputs checked against the kind's output schema, or fails it.
* **cancel**: cancels the run through the backend and the run manager.
* **start_next**: when a run has finished, the queued workloads that now start.
* **expire**: a queued workload whose deadline has passed fails and takes the
  pool's fallback.

Each ending is published through the ``publish`` hook (``events.py``). A
publisher that fails never fails the workload.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

import jsonschema

from axiom.agents.runs.handle import RunState
from axiom.extensions.builtins.agents.a2a.gate import Decider
from axiom.extensions.builtins.agents.a2a.vocabulary import TaskState
from axiom.extensions.builtins.workloads import record
from axiom.extensions.builtins.workloads.admission import AdmissionResult, admit, run_factory
from axiom.extensions.builtins.workloads.afford import AffordAsk, AffordFn
from axiom.extensions.builtins.workloads.backend import Backend, BackendHandle, BackendState
from axiom.extensions.builtins.workloads.envelope import OfferEnvelope, digest, thaw
from axiom.extensions.builtins.workloads.events import SUBJECTS, Publish
from axiom.extensions.builtins.workloads.fallback import (
    FallbackPlan,
    FallbackResolution,
    resolve_fallback,
)
from axiom.extensions.builtins.workloads.joins import parent_ending
from axiom.extensions.builtins.workloads.kinds import KindRegistry, declared_kinds
from axiom.extensions.builtins.workloads.queue import QueuePolicy, next_to_start
from axiom.extensions.builtins.workloads.receipts import next_receipt
from axiom.extensions.builtins.workloads.record import Workload
from axiom.extensions.builtins.workloads.store import WorkloadEntry, WorkloadStore

log = logging.getLogger(__name__)

DEADLINE_PASSED = "deadline_passed_while_queued"
RUN_FAILED = "run_failed"
RUN_CANCELLED = "run_cancelled_at_the_backend"
OUTPUTS_INVALID = "outputs_do_not_match_schema"


@dataclass(frozen=True)
class Expired:
    """A queued workload whose deadline passed, and the fallback it takes."""

    workload_id: str
    fallback: FallbackResolution


class Host:
    def __init__(
        self,
        store: WorkloadStore,
        backend: Backend,
        runs: Any,
        *,
        here: str,
        publish: Publish | None = None,
        kinds: KindRegistry | None = None,
        policy: QueuePolicy | None = None,
    ) -> None:
        self.store = store
        self.backend = backend
        self.runs = runs
        self.here = here
        self.publish = publish
        self.kinds = kinds if kinds is not None else declared_kinds()
        self.policy = policy if policy is not None else QueuePolicy()

    # ---- offer: admit, and place what may start ---------------------------

    def offer(
        self,
        envelope: OfferEnvelope,
        *,
        guard: Decider,
        afford: AffordFn,
        now: datetime,
        fallbacks: Sequence[FallbackPlan] = (),
    ) -> AdmissionResult:
        result = admit(
            envelope,
            targets=self.store.targets(),
            guard=guard,
            afford=afford,
            now=now,
            store=self.store,
            here=self.here,
            new_run=run_factory(self.runs),
            kinds=self.kinds,
            policy=self.policy,
            fallbacks=fallbacks,
        )
        if result.workload is not None and not result.repeated and result.status == "working":
            self._place(self.store.get(result.workload.id))
        return result

    def _place(self, entry: WorkloadEntry) -> WorkloadEntry:
        """Submit the run to the backend and record the handle. Never submits a run twice."""
        run_id = entry.workload.run_id
        run = self.runs.get(run_id)
        if run.state is RunState.SUBMITTED:
            run = self.runs.start(run_id)
        handle = self.backend.submit(run)
        placed = replace(entry, backend=handle.backend, job_id=handle.job_id)
        self.store.annotate(placed)
        return placed

    # ---- writing a change ---------------------------------------------------

    def _write(
        self, entry: WorkloadEntry, changed: Workload, *, now: datetime, detail: dict[str, Any] | None = None, **beside: Any
    ) -> WorkloadEntry:
        updated = replace(entry, workload=changed, **beside)
        chain = self.store.receipts(changed.id)
        self.store.record(
            updated,
            next_receipt(
                chain[-1] if chain else None,
                workload_id=changed.id,
                state=changed.state.value,
                reason=changed.reason,
                at=now,
                by=self.here,
                detail=detail,
            ),
        )
        if changed.terminal:
            self._publish(updated)
        return updated

    def _publish(self, entry: WorkloadEntry) -> None:
        subject = SUBJECTS.get(entry.workload.state.value)
        if self.publish is None or subject is None:
            return
        w = entry.workload
        try:
            self.publish(
                subject,
                {
                    "workload_id": w.id,
                    "run_id": w.run_id,
                    "kind": w.kind,
                    "state": w.state.value,
                    "reason": w.reason,
                    "root": w.root,
                    "parent": w.parent,
                    "target_id": entry.target_id,
                },
            )
        except Exception:  # noqa: BLE001 - an event that is not published never fails the work
            log.warning("the ending of %s was not published", w.id, exc_info=True)

    # ---- step ---------------------------------------------------------------

    def step(self, workload_id: str, *, now: datetime) -> WorkloadEntry:
        """The workload's next step: end it with its parent, or ask the backend where it is."""
        entry = self._known(workload_id)
        w = entry.workload
        if w.terminal:
            return entry
        if w.parent is not None:
            parent = self.store.get(w.parent)
            ending = parent_ending(parent is not None, parent.workload.state if parent else None)
            if ending:
                return self.cancel(workload_id, reason=ending, now=now)
        if entry.hosted and entry.job_id:
            return self._settle(entry, now)
        return entry

    def _settle(self, entry: WorkloadEntry, now: datetime) -> WorkloadEntry:
        w = entry.workload
        handle = BackendHandle(backend=entry.backend, job_id=entry.job_id, run_id=w.run_id)
        state = self.backend.poll(handle)
        if state is BackendState.FINISHED:
            outputs = thaw(self.backend.collect(handle))
            schema = thaw(self.kinds.get(w.kind).output_schema)
            errors = [e.message for e in jsonschema.Draft202012Validator(schema).iter_errors(outputs)]
            if errors:
                self.runs.advance(w.run_id, RunState.FAILED, cause=OUTPUTS_INVALID)
                reason = f"{OUTPUTS_INVALID}: " + "; ".join(errors[:5])
                return self._write(entry, record.advance(w, TaskState.FAILED, reason=reason), now=now)
            self.runs.advance(w.run_id, RunState.COMPLETED)
            return self._write(
                entry,
                record.advance(w, TaskState.COMPLETED, outputs=outputs),
                now=now,
                detail={"outputs_digest": digest(outputs)},
            )
        if state is BackendState.FAILED:
            self.runs.advance(w.run_id, RunState.FAILED, cause=RUN_FAILED)
            return self._write(entry, record.advance(w, TaskState.FAILED, reason=RUN_FAILED), now=now)
        if state is BackendState.CANCELLED:
            self.runs.cancel(w.run_id, cause=RUN_CANCELLED)
            return self._write(entry, record.advance(w, TaskState.CANCELED, reason=RUN_CANCELLED), now=now)
        return entry  # queued, running, or lost for now: ask again later

    # ---- cancel -------------------------------------------------------------

    def cancel(self, workload_id: str, *, reason: str, now: datetime) -> WorkloadEntry:
        """Cancel a workload and its run. A finished workload is returned as it is."""
        entry = self._known(workload_id)
        w = entry.workload
        if w.terminal:
            return entry
        if entry.job_id:
            self.backend.cancel(BackendHandle(backend=entry.backend, job_id=entry.job_id, run_id=w.run_id))
        if w.run_id:
            self.runs.cancel(w.run_id, cause=reason)
        return self._write(entry, record.advance(w, TaskState.CANCELED, reason=reason), now=now)

    # ---- the queue ----------------------------------------------------------

    def start_next(self, target_id: str, *, now: datetime, afford: AffordFn) -> list[str]:
        """Start the queued workloads that now fit, in order. Call it when a run has finished.

        Each start asks whether the node can afford it now, so nothing leaves
        the queue while a window is open or vitals are over a limit.
        """
        target = self.store.get_target(target_id)
        if target is None:
            return []
        started: list[str] = []
        ids = next_to_start(
            target, self.store.hosted(target_id), self.store.queued(target_id), policy=self.policy
        )
        for workload_id in ids:
            entry = self._known(workload_id)
            answer = afford(
                AffordAsk(
                    needs=entry.needs, target=target, hosted=tuple(self.store.hosted(target_id)), now=now
                )
            )
            if not answer.ok:
                break
            working = self._write(
                entry, record.advance(entry.workload, TaskState.WORKING), now=now, started_at=now
            )
            self._place(working)
            started.append(workload_id)
        return started

    def expire(self, *, now: datetime, fallbacks: Sequence[FallbackPlan] = ()) -> list[Expired]:
        """Fail each queued workload whose deadline has passed, and name the fallback it takes."""
        out: list[Expired] = []
        for entry in self.store.list(state=TaskState.SUBMITTED):
            w = entry.workload
            if not entry.queued or w.deadline is None or now < w.deadline:
                continue
            fallback = resolve_fallback(fallbacks, pool=entry.pool, repository=entry.offerer)
            self.runs.cancel(w.run_id, cause=DEADLINE_PASSED)
            self._write(
                entry,
                record.advance(w, TaskState.FAILED, reason=DEADLINE_PASSED),
                now=now,
                detail={"fallback": fallback.to_dict()},
            )
            out.append(Expired(workload_id=w.id, fallback=fallback))
        return out

    def _known(self, workload_id: str) -> WorkloadEntry:
        entry = self.store.get(workload_id)
        if entry is None:
            raise LookupError(f"no workload {workload_id} is recorded on this node")
        return entry


__all__ = ["DEADLINE_PASSED", "OUTPUTS_INVALID", "RUN_CANCELLED", "RUN_FAILED", "Expired", "Host"]
