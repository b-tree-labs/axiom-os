# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The generic sync runner for ``memory-store`` connections (ADR-20261204-0239 D7, D7a).

One runner executes every memory-store connection the same way, so a new store (or, later,
a keystore) adds a provider and nothing else:

- **A run with no changes costs almost nothing.** The provider gives a cheap fingerprint of
  its store (file sizes and modification times). If it equals the last run's, the runner
  stops: nothing is parsed, and the ledger is not even opened.
- **A changed store costs the change.** The store is scanned, each source is compared with
  a persisted manifest of content hashes (the P4 ``ChangeDetector``), and only the sources
  that changed are imported, through the same import primitive and echo/duplicate/conflict
  handling as ``axi memory absorb``. Sources are never written.
- **A run has a budget and a backlog.** It stops at a batch boundary when its wall-clock
  budget is spent; the manifest only advances for what was imported, so the next run picks
  up exactly where this one stopped, and the connection stays configured while it catches up.
- **Failures are contained and back off.** One connection failing never stops the others,
  and a failing one waits exponentially longer between tries instead of retrying in a storm.
- **One run at a time per connection**, by an OS file lock, so the scheduler, a login run
  and a manual run cannot overlap. (The PULSE ``LeaseManager`` is an in-memory stub today and
  would not guard separate processes.)
- **Its own cost is recorded** (duration, files seen, changed, backlog) and read back by
  ``status``, which uses the four connector states.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from axiom.extensions.builtins.connector.detect import ConnectorState
from axiom.memory.absorb.base import AbsorbScan, file_stamps

#: A connection is overdue (and so broken) after this many missed intervals.
STALE_AFTER_INTERVALS = 3
DEFAULT_BUDGET_SECONDS = 120.0
DEFAULT_BATCH_SIZE = 50
DEFAULT_BACKOFF_BASE = 900.0  # seconds; doubles each consecutive failure
DEFAULT_BACKOFF_MAX = 6 * 3600.0
DEFAULT_BREAK_AFTER = 3


@runtime_checkable
class MemoryStoreProvider(Protocol):
    """What a memory-store connector implements. Today's absorb adapters already provide
    ``harness``, ``account`` and ``scan``; ``fingerprint`` and ``health`` are the additions."""

    harness: str

    def scan(self) -> AbsorbScan: ...

    def fingerprint(self) -> dict[str, str] | None:
        """A cheap stamp of the store, or ``None`` when it cannot give one (then every run
        scans, and the manifest still prevents re-importing what has not changed)."""

    def health(self) -> str:
        """``"present"`` or ``"absent"`` (the store is not on this machine)."""


@dataclass
class SyncSpec:
    connection: str
    provider: Any
    principal: str


@dataclass
class RunResult:
    connection: str
    outcome: str  # ok | no_change | failed | backoff | busy
    files_seen: int = 0
    changed: int = 0
    imported: int = 0
    skipped_echo: int = 0
    conflicts_queued: int = 0
    collapsed_exact: int = 0
    merged_near_dup: int = 0
    backlog: int = 0
    duration_s: float = 0.0
    match_s: float = 0.0
    error: str = ""

    def as_record(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome, "files_seen": self.files_seen, "changed": self.changed,
            "imported": self.imported, "skipped_echo": self.skipped_echo,
            "conflicts_queued": self.conflicts_queued, "collapsed_exact": self.collapsed_exact,
            "merged_near_dup": self.merged_near_dup, "backlog": self.backlog,
            "duration_s": round(self.duration_s, 3), "match_s": round(self.match_s, 3),
            "error": self.error,
        }


@dataclass
class SyncStatus:
    connection: str
    state: ConnectorState
    reason: str
    backlog: int = 0
    failures: int = 0
    last_success_at: str | None = None
    last_run: dict[str, Any] = field(default_factory=dict)


class _Replay:
    """Lets the P4 ChangeDetector diff a scan we already took."""

    def __init__(self, harness: str, scan: AbsorbScan) -> None:
        self.harness = harness
        self._scan = scan

    def scan(self) -> AbsorbScan:
        return self._scan


def _default_import(composition: Any, candidates: list, *, principal: str, **kw: Any) -> Any:
    from axiom.memory.absorb.importer import import_candidates
    from axiom.memory.dedup import DedupEngine

    # Lexical matching only: an embedder is an injection point, never a network surprise.
    return import_candidates(
        composition, candidates, principal=principal, agent="memory-sync",
        dedup=DedupEngine(embedder=None), **kw,
    )


def _iso(when: datetime) -> str:
    return when.astimezone(UTC).isoformat()


def _parse(stamp: str | None) -> datetime | None:
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp)
    except ValueError:
        return None


class SyncRunner:
    def __init__(
        self,
        *,
        state_dir: Path,
        composition_factory: Callable[[], Any],
        import_fn: Callable[..., Any] | None = None,
        budget_seconds: float = DEFAULT_BUDGET_SECONDS,
        batch_size: int = DEFAULT_BATCH_SIZE,
        backoff_base: float = DEFAULT_BACKOFF_BASE,
        backoff_max: float = DEFAULT_BACKOFF_MAX,
        break_after: int = DEFAULT_BREAK_AFTER,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.state_dir = Path(state_dir)
        self._open = composition_factory
        self._import = import_fn or _default_import
        self.budget = budget_seconds
        self.batch_size = max(1, batch_size)
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.break_after = break_after
        self._clock = clock

    # ---- state ------------------------------------------------------------

    def _path(self, connection: str, suffix: str) -> Path:
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in connection)
        return self.state_dir / f"{safe}{suffix}"

    def _load(self, connection: str) -> dict[str, Any]:
        try:
            return json.loads(self._path(connection, ".json").read_text())
        except (OSError, ValueError):
            return {"manifest": {}, "fingerprint": None, "failures": 0}

    def _save(self, connection: str, state: dict[str, Any]) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        target = self._path(connection, ".json")
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, sort_keys=True))
        os.replace(tmp, target)

    @contextlib.contextmanager
    def _single_flight(self, connection: str) -> Iterator[bool]:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        handle = open(self._path(connection, ".lock"), "w")  # noqa: SIM115
        try:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            yield True
        finally:
            handle.close()  # closing releases the lock

    # ---- running ----------------------------------------------------------

    def run_all(
        self, specs: list[SyncSpec], *, now: datetime | None = None, dry_run: bool = False
    ) -> list[RunResult]:
        """Run every connection, each isolated from the others."""
        out = []
        for spec in specs:
            try:
                out.append(self.run(spec, now=now, dry_run=dry_run))
            except Exception as exc:  # noqa: BLE001 - one connection never stops the rest
                out.append(RunResult(spec.connection, "failed", error=str(exc)))
        return out

    def run(
        self, spec: SyncSpec, *, now: datetime | None = None, dry_run: bool = False
    ) -> RunResult:
        """Run one connection. ``dry_run`` reads and diffs but writes nothing: no ledger write,
        no manifest, no state, so a person can see what a run would do before it does it."""
        now = now or datetime.now(UTC)
        with self._single_flight(spec.connection) as got:
            if not got:
                return RunResult(spec.connection, "busy")
            state = self._load(spec.connection)
            if dry_run:
                state = json.loads(json.dumps(state))  # a throwaway copy
            until = _parse(state.get("backoff_until"))
            if until is not None and now < until:
                return RunResult(spec.connection, "backoff", error=state.get("last_error", ""))
            started = self._clock()
            try:
                result = self._run_locked(spec, state, now, started, dry_run)
            except Exception as exc:  # noqa: BLE001
                result = self._failed(spec, state, now, started, exc)
            if not dry_run:
                state["last_run"] = {**result.as_record(), "at": _iso(now)}
                self._save(spec.connection, state)
            return result

    def _failed(
        self, spec: SyncSpec, state: dict[str, Any], now: datetime, started: float, exc: Exception
    ) -> RunResult:
        failures = int(state.get("failures", 0)) + 1
        wait = min(self.backoff_max, self.backoff_base * (2 ** (failures - 1)))
        state["failures"] = failures
        state["last_error"] = str(exc)
        state["backoff_until"] = _iso(now + timedelta(seconds=wait))
        return RunResult(
            spec.connection, "failed", error=str(exc), duration_s=self._clock() - started
        )

    def _run_locked(
        self,
        spec: SyncSpec,
        state: dict[str, Any],
        now: datetime,
        started: float,
        dry_run: bool = False,
    ) -> RunResult:
        from axiom.memory.sync.detect import ChangeDetector

        provider = spec.provider
        manifest: dict[str, str] = state.setdefault("manifest", {})
        fingerprint = provider.fingerprint()
        seen = len(fingerprint) if fingerprint is not None else 0

        if (
            fingerprint is not None
            and fingerprint == state.get("fingerprint")
            and not state.get("backlog")
        ):
            self._succeeded(state, now)
            return RunResult(
                spec.connection, "no_change", files_seen=seen, duration_s=self._clock() - started
            )

        scan = provider.scan()
        changes = ChangeDetector(
            adapter=_Replay(provider.harness, scan), baseline=dict(manifest)
        ).poll()
        total = len(scan.candidates)
        result = RunResult(
            spec.connection, "ok", files_seen=max(seen, total), changed=len(changes)
        )

        composition = None
        pending = list(changes)
        while pending:
            batch, pending = pending[: self.batch_size], pending[self.batch_size :]
            if composition is None:
                composition = self._open()
            candidates = [c for change in batch for c in change.candidates]
            t = self._clock()
            extra = {"dry_run": True} if dry_run else {}
            report = self._import(composition, candidates, principal=spec.principal, **extra)
            result.match_s += self._clock() - t
            for name in ("imported", "skipped_echo", "conflicts_queued",
                         "collapsed_exact", "merged_near_dup"):
                setattr(result, name, getattr(result, name) + getattr(report, name, 0))
            for change in batch:  # the manifest advances only for what was imported
                manifest[change.source_ref] = change.content_hash
            if not dry_run:
                self._save(spec.connection, state)
            if pending and self._clock() - started >= self.budget:
                break

        result.backlog = len(pending)
        state["backlog"] = result.backlog
        state["fingerprint"] = fingerprint if not pending else None
        self._succeeded(state, now)
        result.duration_s = self._clock() - started
        return result

    @staticmethod
    def _succeeded(state: dict[str, Any], now: datetime) -> None:
        state["failures"] = 0
        state["last_error"] = ""
        state["backoff_until"] = None
        state["last_success_at"] = _iso(now)

    # ---- status -----------------------------------------------------------

    def status(self, spec: SyncSpec, *, interval: float, now: datetime | None = None) -> SyncStatus:
        now = now or datetime.now(UTC)
        state = self._load(spec.connection)
        base = {
            "backlog": int(state.get("backlog") or 0),
            "failures": int(state.get("failures") or 0),
            "last_success_at": state.get("last_success_at"),
            "last_run": state.get("last_run") or {},
        }
        name = spec.connection

        def done(st: ConnectorState, why: str) -> SyncStatus:
            return SyncStatus(name, st, why, **base)

        if spec.provider.health() == "absent":
            return done(ConnectorState.ABSENT, "the store is not on this machine")
        if base["failures"] >= self.break_after:
            return done(
                ConnectorState.BROKEN,
                f"{base['failures']} runs failed in a row: {state.get('last_error', '')}",
            )
        last_ok = _parse(base["last_success_at"])
        if last_ok is None:
            if base["failures"]:
                return done(ConnectorState.PARTIAL, f"failing: {state.get('last_error', '')}")
            return done(ConnectorState.PARTIAL, "has not run yet")
        if now - last_ok > timedelta(seconds=interval * STALE_AFTER_INTERVALS):
            return done(
                ConnectorState.BROKEN,
                f"overdue: last good run {last_ok.isoformat()}, expected every {int(interval)}s",
            )
        if base["failures"]:
            return done(ConnectorState.PARTIAL, f"last run failed: {state.get('last_error', '')}")
        if base["backlog"]:
            return done(ConnectorState.CONFIGURED, f"catching up, {base['backlog']} to go")
        return done(ConnectorState.CONFIGURED, "up to date")


__all__ = [
    "MemoryStoreProvider",
    "RunResult",
    "SyncRunner",
    "SyncSpec",
    "SyncStatus",
    "file_stamps",
]
