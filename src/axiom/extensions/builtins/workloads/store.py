# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Where workloads, their receipt chains and the target table are kept.

One small interface with two implementations: the in-memory one here, used by
most tests, and the database one in ``store_db.py`` (the extension's own
schema, ADR-052). Both keep three things:

* **workloads**, one entry each, unique by ``(origin, idempotency_key)``;
* **receipts**, append-only: a receipt is accepted only if it continues the
  workload's chain (ADR-276 rule 5), and none is ever rewritten;
* **execution targets**, in memory only. Targets belong to the registry
  (ADR-294): this table stands in for it inside one process and is never
  written to the extension's schema, so there is no second durable home for a
  target to drift from.

A workload and the receipt for its change are written together by
:meth:`record`, so a state never changes without its receipt.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from axiom.extensions.builtins.agents.a2a.vocabulary import TaskState, parse_principal
from axiom.extensions.builtins.workloads.afford import Hosted
from axiom.extensions.builtins.workloads.envelope import (
    needs_from_document,
    needs_to_document,
    offer_from_document,
    freeze,
    offer_to_document,
    thaw,
)
from axiom.extensions.builtins.workloads.fit import ExecutionTarget, Needs
from axiom.extensions.builtins.workloads.queue import Queued
from axiom.extensions.builtins.workloads.receipts import AdmissionReceipt, StateReceipt, continues
from axiom.extensions.builtins.workloads.record import REASON_QUEUED, Workload

#: The states in which a workload is using its target's capacity.
HOSTED_STATES = frozenset({TaskState.WORKING, TaskState.INPUT_REQUIRED, TaskState.AUTH_REQUIRED})


class StoreError(RuntimeError):
    """A write the store refuses: a broken chain, or a second workload for one offer."""


@dataclass(frozen=True)
class WorkloadEntry:
    """A workload and what the node keeps beside it."""

    workload: Workload
    needs: Needs
    offerer: str
    pool: str
    body_digest: str
    """The digest of the offer's canonical body, compared when the offer repeats."""
    recorded_at: datetime
    target_id: str = ""
    admission: AdmissionReceipt | None = None
    started_at: datetime | None = None
    backend: str = ""
    job_id: str = ""
    """The backend's own id for the job, recorded so it survives a restart."""

    @property
    def queued(self) -> bool:
        w = self.workload
        return w.state is TaskState.SUBMITTED and w.reason == REASON_QUEUED and w.run_id is not None

    @property
    def hosted(self) -> bool:
        return self.workload.state in HOSTED_STATES

    def ends_at(self) -> datetime | None:
        seconds = self.needs.resources.wall_clock_seconds
        if self.started_at is None or seconds <= 0:
            return None
        return self.started_at + timedelta(seconds=seconds)


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


def _moment(value: Any) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def workload_to_document(w: Workload) -> dict[str, Any]:
    return {
        "id": w.id,
        "kind": w.kind,
        "offer": offer_to_document(w.offer),
        "owner": str(w.owner),
        "origin": w.origin,
        "idempotency_key": w.idempotency_key,
        "root": w.root,
        "state": w.state.value,
        "reason": w.reason,
        "steward": str(w.steward) if w.steward is not None else None,
        "parent": w.parent,
        "admission": w.admission,
        "run_id": w.run_id,
        "deadline": _iso(w.deadline),
        "priority": w.priority,
        "inputs": thaw(w.inputs),
        "outputs": thaw(w.outputs),
    }


def workload_from_document(doc: Mapping[str, Any]) -> Workload:
    return Workload(
        id=doc["id"],
        kind=doc["kind"],
        offer=offer_from_document(doc["offer"]),
        owner=parse_principal(doc["owner"]),
        origin=doc["origin"],
        idempotency_key=doc["idempotency_key"],
        root=doc["root"],
        state=TaskState(doc["state"]),
        reason=doc.get("reason", ""),
        steward=parse_principal(doc["steward"]) if doc.get("steward") else None,
        parent=doc.get("parent"),
        admission=doc.get("admission"),
        run_id=doc.get("run_id"),
        deadline=_moment(doc.get("deadline")),
        priority=int(doc.get("priority", 0)),
        inputs=freeze(doc.get("inputs") or {}),
        outputs=freeze(doc.get("outputs") or {}),
    )


def entry_to_document(entry: WorkloadEntry) -> dict[str, Any]:
    return {
        "workload": workload_to_document(entry.workload),
        "needs": needs_to_document(entry.needs),
        "offerer": entry.offerer,
        "pool": entry.pool,
        "body_digest": entry.body_digest,
        "recorded_at": _iso(entry.recorded_at),
        "target_id": entry.target_id,
        "admission": entry.admission.to_dict() if entry.admission is not None else None,
        "started_at": _iso(entry.started_at),
        "backend": entry.backend,
        "job_id": entry.job_id,
    }


def entry_from_document(doc: Mapping[str, Any]) -> WorkloadEntry:
    return WorkloadEntry(
        workload=workload_from_document(doc["workload"]),
        needs=needs_from_document(doc["needs"]),
        offerer=doc.get("offerer", ""),
        pool=doc.get("pool", ""),
        body_digest=doc.get("body_digest", ""),
        recorded_at=datetime.fromisoformat(doc["recorded_at"]),
        target_id=doc.get("target_id", ""),
        admission=AdmissionReceipt.from_dict(doc["admission"]) if doc.get("admission") else None,
        started_at=_moment(doc.get("started_at")),
        backend=doc.get("backend", ""),
        job_id=doc.get("job_id", ""),
    )


class WorkloadStore(Protocol):
    def record(self, entry: WorkloadEntry, receipt: StateReceipt) -> None:
        """Write the entry and append the receipt for its change, together."""
        ...

    def annotate(self, entry: WorkloadEntry) -> None:
        """Write what the node keeps beside a workload (the backend's job id). The workload
        itself must be as recorded: a change to it goes through :meth:`record`, with a receipt."""
        ...

    def get(self, workload_id: str) -> WorkloadEntry | None: ...

    def by_offer(self, origin: str, idempotency_key: str) -> WorkloadEntry | None: ...

    def by_run(self, run_id: str) -> WorkloadEntry | None: ...

    def list(
        self,
        *,
        state: TaskState | None = None,
        target_id: str | None = None,
        parent: str | None = None,
    ) -> list[WorkloadEntry]: ...

    def receipts(self, workload_id: str) -> list[StateReceipt]: ...

    def put_target(self, target: ExecutionTarget) -> None: ...

    def get_target(self, target_id: str) -> ExecutionTarget | None: ...

    def targets(self) -> list[ExecutionTarget]: ...

    def hosted(self, target_id: str) -> list[Hosted]: ...

    def queued(self, target_id: str) -> list[Queued]: ...


class TargetTable:
    """Execution targets, in memory only. The registry is their durable home (ADR-294)."""

    def __init__(self) -> None:
        self._targets: dict[str, ExecutionTarget] = {}

    def put_target(self, target: ExecutionTarget) -> None:
        self._targets[target.id] = target

    def get_target(self, target_id: str) -> ExecutionTarget | None:
        return self._targets.get(target_id)

    def targets(self) -> list[ExecutionTarget]:
        return [self._targets[k] for k in sorted(self._targets)]


class StoreViews(TargetTable):
    """What both implementations share: the in-memory target table, and who is hosted and who
    waits, derived from :meth:`list`."""

    def list(self, **kw: Any) -> list[WorkloadEntry]:  # pragma: no cover - overridden
        raise NotImplementedError

    def hosted(self, target_id: str) -> list[Hosted]:
        return [
            Hosted(id=e.workload.id, offerer=e.offerer, resources=e.needs.resources, ends_at=e.ends_at())
            for e in self.list(target_id=target_id)
            if e.hosted
        ]

    def queued(self, target_id: str) -> list[Queued]:
        return [
            Queued(
                id=e.workload.id,
                offerer=e.offerer,
                priority=e.workload.priority,
                deadline=e.workload.deadline,
                arrived_at=e.recorded_at,
                resources=e.needs.resources,
            )
            for e in self.list(target_id=target_id)
            if e.queued
        ]


def check_append(
    entry: WorkloadEntry,
    receipt: StateReceipt,
    chain: list[StateReceipt],
    holder_of_offer: str | None,
) -> None:
    """The two rules every implementation applies before it writes."""
    wid = entry.workload.id
    if receipt.workload_id != wid:
        raise StoreError(f"the receipt is for {receipt.workload_id}, not {wid}")
    why = continues(chain[-1] if chain else None, receipt)
    if why:
        raise StoreError(f"{wid}: {why}; receipts are appended, never rewritten")
    if holder_of_offer is not None and holder_of_offer != wid:
        raise StoreError(
            f"the offer ({entry.workload.origin}, {entry.workload.idempotency_key}) is already "
            f"workload {holder_of_offer}"
        )


def check_annotation(entry: WorkloadEntry, recorded: WorkloadEntry | None) -> None:
    if recorded is None:
        raise StoreError(f"{entry.workload.id} is not recorded; record it before annotating it")
    if recorded.workload != entry.workload:
        raise StoreError(
            f"{entry.workload.id}: a change to the workload itself is recorded with its receipt"
        )


class InMemoryWorkloadStore(StoreViews):
    """Process-local. For tests, and for a node before it has a database."""

    def __init__(self) -> None:
        super().__init__()
        self._entries: dict[str, WorkloadEntry] = {}
        self._offers: dict[tuple[str, str], str] = {}
        self._receipts: dict[str, list[StateReceipt]] = {}

    def record(self, entry: WorkloadEntry, receipt: StateReceipt) -> None:
        w = entry.workload
        key = (w.origin, w.idempotency_key)
        check_append(entry, receipt, self._receipts.get(w.id, []), self._offers.get(key))
        self._entries[w.id] = entry
        self._offers[key] = w.id
        self._receipts.setdefault(w.id, []).append(receipt)

    def annotate(self, entry: WorkloadEntry) -> None:
        check_annotation(entry, self._entries.get(entry.workload.id))
        self._entries[entry.workload.id] = entry

    def get(self, workload_id: str) -> WorkloadEntry | None:
        return self._entries.get(workload_id)

    def by_offer(self, origin: str, idempotency_key: str) -> WorkloadEntry | None:
        wid = self._offers.get((origin, idempotency_key))
        return self._entries.get(wid) if wid else None

    def by_run(self, run_id: str) -> WorkloadEntry | None:
        return next((e for e in self._entries.values() if e.workload.run_id == run_id), None)

    def list(
        self,
        *,
        state: TaskState | None = None,
        target_id: str | None = None,
        parent: str | None = None,
    ) -> list[WorkloadEntry]:
        out = list(self._entries.values())
        if state is not None:
            out = [e for e in out if e.workload.state is state]
        if target_id is not None:
            out = [e for e in out if e.target_id == target_id]
        if parent is not None:
            out = [e for e in out if e.workload.parent == parent]
        return sorted(out, key=lambda e: (e.recorded_at, e.workload.id))

    def receipts(self, workload_id: str) -> list[StateReceipt]:
        return list(self._receipts.get(workload_id, ()))

    def forget(self, workload_id: str) -> None:
        """Tests only: lose a record, to stand for a workload whose holder is gone."""
        entry = self._entries.pop(workload_id, None)
        if entry is not None:
            self._offers.pop((entry.workload.origin, entry.workload.idempotency_key), None)
        self._receipts.pop(workload_id, None)


__all__ = [
    "HOSTED_STATES",
    "InMemoryWorkloadStore",
    "StoreError",
    "StoreViews",
    "TargetTable",
    "WorkloadEntry",
    "WorkloadStore",
    "check_annotation",
    "check_append",
    "entry_from_document",
    "entry_to_document",
    "workload_from_document",
    "workload_to_document",
]
