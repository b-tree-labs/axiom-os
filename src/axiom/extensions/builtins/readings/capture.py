# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Holding one instrument: the claim, the session, the journal, the reconnect loop
(ADR-275 D4, D5; RDG-005..009; spec-readings §Design).

An :class:`InstrumentSupervisor` takes the instrument's claim, so two copies never both
hold it, and only the holder writes the journal.

1. **Waiting.** Another live copy holds the claim. The supervisor opens a session anyway
   and keeps every instant it reads (the newest :data:`STANDBY_KEEP`, counting what it
   drops past that). It takes the claim when the holder releases it or goes stale.
2. **Holding.** It opens the journal, writes what it kept less what the journal already
   holds (``journal.py``'s repeats), and reads the session it already has. Each instant
   is written, then the triggers are woken. The claim is touched as records arrive and
   through bounded waits.
3. **Reconnecting.** A session that ends, stalls (no record for :data:`STALL_S`; the
   first gets :data:`FIRST_RECORD_GRACE_S` more) or fails is closed, and a new one opens
   after a back-off with jitter.
4. **Stopping.** It closes the session, stops the triggers (closing their episodes),
   writes its last snapshot and releases the claim, in that order.

An update starts the new copy beside the old: the new one waits and reads, the old one
stops, and the new one takes over and writes what it read, less what the old one wrote.
No reading is lost or written twice, provided the sensor serves two readers at once.

The session is a seam: a source kind opens it; tests put a stand-in sensor behind it.
"""

from __future__ import annotations

import contextlib
import enum
import logging
import os
import random
import statistics
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from axiom.extensions.builtins.instrument.shared.backoff import BACKOFF_BASE_S, Backoff

from . import state as rs
from .channels import read_channel_map
from .connector import (
    ConnectorNotFound,
    NotAReadingsConnector,
    ReadingsConnector,
    build_source,
    load,
)
from .journal import ReadingsJournal
from .runner import REASON_STOPPED, TriggerSet
from .sources import (
    Instant,
    InvalidSourceConfig,
    ReadingsSession,
    ReadingsSourceError,
    StallTimeout,
)
from .triggers import TriggerCatalog

log = logging.getLogger(__name__)

#: No record for this long ends a session.
STALL_S = 10.0
#: The first record of a session gets this much longer.
FIRST_RECORD_GRACE_S = 10.0
#: What a waiting copy keeps of what it reads.
STANDBY_KEEP = 10_000
#: How many of the newest records the rate and the clock offset are taken over.
WINDOW = 50


class SessionState(str, enum.Enum):
    STOPPED = "stopped"
    WAITING = "waiting"
    CONNECTING = "connecting"
    RUNNING = "running"
    RECONNECTING = "reconnecting"
    FAILED = "failed"


def _iso(epoch_s: float) -> str:
    return datetime.fromtimestamp(epoch_s, UTC).isoformat(timespec="milliseconds")


class InstrumentSupervisor:
    """Hold one instrument and keep a session on it until told to stop."""

    def __init__(
        self,
        connector: ReadingsConnector,
        *,
        state_dir: Path,
        build: Callable[[ReadingsConnector], Any] | None = None,
        sleep: Callable[[float], None] | None = None,
        rng: Callable[[], float] = random.random,
        clock: Callable[[], float] = time.time,
        should_run: Callable[[], bool] | None = None,
        poll_s: float = 1.0,
        status_interval_s: float = 1.0,
        catalog: TriggerCatalog | None = None,
        stall_s: float | None = None,
    ) -> None:
        self.connector = connector
        self.name = connector.name
        self.state_dir = Path(state_dir)
        self.copy_id = uuid.uuid4().hex[:12]
        self._build = build or build_source
        self._stop = threading.Event()
        self._sleep = sleep or self._stop.wait
        self._backoff = Backoff(base=BACKOFF_BASE_S, rng=rng)
        self._clock = clock
        self._should_run = should_run
        self._wanted = True
        self._wanted_checked = 0.0
        self._poll_s = poll_s
        self._status_interval_s = status_interval_s
        self._stall_s = STALL_S if stall_s is None else stall_s
        self._grace_s = FIRST_RECORD_GRACE_S
        self._catalog = catalog

        self._state = SessionState.STOPPED
        self._claim: Any = None
        self._session: ReadingsSession | None = None
        self._session_reads = 0
        self._retry_at = 0.0
        self._thread: threading.Thread | None = None
        self._last_write = 0.0
        self._last_claim_check = 0.0
        self._last_claim_wall = 0.0
        self._journal: ReadingsJournal | None = None
        self._triggers: TriggerSet | None = None
        self._units: dict[str, str] = {}

        self._standby: deque[tuple[Instant, float]] = deque(maxlen=STANDBY_KEEP)
        self._standby_dropped = 0
        self._records = 0
        self._repeats = 0
        self._unwritten = 0
        self._reconnects = 0
        self._partial = 0
        self._last_record_at: float | None = None
        self._last_arrival = 0.0
        self._arrivals: deque[float] = deque(maxlen=WINDOW)
        self._offsets: deque[float] = deque(maxlen=WINDOW)
        self._started_at = clock()
        self._error: str | None = None
        self._fix: str | None = None
        self._reload_lock = threading.Lock()
        self._reload_seen: str | None = None
        self._reload_ack: dict[str, Any] | None = None
        self._reload_done: threading.Event | None = None

    # ---- reading ------------------------------------------------------------------

    @property
    def state(self) -> SessionState:
        return self._state

    @property
    def triggers(self) -> TriggerSet | None:
        return self._triggers

    def _rate(self) -> float | None:
        arrivals = list(self._arrivals)
        if len(arrivals) < 2 or arrivals[-1] <= arrivals[0]:
            return None
        return round((len(arrivals) - 1) / (arrivals[-1] - arrivals[0]), 3)

    def _clock_offset(self) -> float | None:
        offsets = list(self._offsets)
        return round(statistics.median(offsets), 3) if offsets else None

    @property
    def counters(self) -> dict[str, Any]:
        """``records`` (written by this copy), ``repeats``, ``unwritten``, ``reconnects``,
        ``partial``, ``buffered`` (kept while waiting), ``standby_dropped``, ``rate_hz``,
        ``clock_offset_s``, ``last_record_at``."""
        journal = self._journal
        return {
            "records": self._records,
            "repeats": self._repeats + (journal.repeats if journal else 0),
            "unwritten": self._unwritten + (journal.unwritten if journal else 0),
            "reconnects": self._reconnects,
            "partial": self._partial + (self._session.partial if self._session else 0),
            "buffered": len(self._standby),
            "standby_dropped": self._standby_dropped,
            "rate_hz": self._rate(),
            "clock_offset_s": self._clock_offset(),
            "last_record_at": self._last_record_at,
        }

    def snapshot(self) -> dict[str, Any]:
        """What ``status`` reads: the counters, state, pid, copy, journal, triggers, error, fix."""
        journal = self._journal
        triggers = self._triggers
        return {
            "name": self.name,
            "pid": os.getpid(),
            "copy_id": self.copy_id,
            "state": self._state.value,
            **self.counters,
            "started_at": self._started_at,
            "updated_at": self._clock(),
            "updated": _iso(time.time()),
            "error": self._error,
            "fix": self._fix,
            "journal": journal.health() if journal is not None else None,
            "triggers": triggers.health() if triggers is not None else [],
            "trigger_progress": triggers.progress() if triggers is not None else None,
            "reload": self._reload_ack,
        }

    # ---- control --------------------------------------------------------------------

    def start(self) -> threading.Thread:
        thread = threading.Thread(
            target=self.run, name=f"readings-capture-{self.name}", daemon=True
        )
        self._thread = thread
        thread.start()
        return thread

    def request_stop(self) -> None:
        """Stop soon, from any thread: the session is closed so a blocked read returns."""
        self._stop.set()
        session = self._session
        if session is not None:
            with contextlib.suppress(Exception):
                session.close()

    def stop(self, timeout: float | None = 10.0) -> None:
        self.request_stop()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def _stopping(self) -> bool:
        if self._stop.is_set():
            return True
        if self._should_run is not None:
            now = time.monotonic()
            if now - self._wanted_checked >= self._poll_s:
                self._wanted_checked = now
                try:
                    self._wanted = bool(self._should_run())
                except Exception:  # noqa: BLE001 - a check that cannot answer keeps the last answer
                    pass
            return not self._wanted
        return False

    # ---- the loop -------------------------------------------------------------------

    def run(self) -> SessionState:
        """Hold the instrument until stopped. Blocks."""
        final = SessionState.STOPPED
        try:
            while not self._stopping():
                if not self._acquire():
                    break
                if self._hold() != "lost":
                    break
            return final
        finally:
            self._close_session()
            self._set_state(final, write=False)
            held = self._claim is not None and self._claim.held()
            # Episodes close while the claim is still ours, so the next holder finds none open.
            self._stop_triggers(REASON_STOPPED if held else None)
            claim, self._claim = self._claim, None
            # The last word goes in before the claim is released, and only from the holder.
            if claim is not None and claim.held():
                try:
                    rs.write_live(self.name, self.snapshot(), self.state_dir)
                except OSError as exc:
                    log.warning("readings %s: could not write its final status: %s", self.name, exc)
            if claim is not None:
                claim.release()
            self._drop_journal()
            rs.clear_standby(self.name, self.copy_id, self.state_dir)
            log.info("readings %s: %s", self.name, final.value)

    def _acquire(self) -> bool:
        item = rs.claim_item(self.name, self.state_dir)
        item.parent.mkdir(parents=True, exist_ok=True)
        from axiom.infra import pending_claim

        while not self._stopping():
            claim = pending_claim.claim(item, stale_after_s=rs.CLAIM_STALE_S)
            if claim is not None:
                self._claim = claim
                rs.clear_standby(self.name, self.copy_id, self.state_dir)
                if self._take_over():
                    return True
                self._claim = None
                claim.release()
                self._sleep(self._backoff.next_delay())
                continue
            if self._state is not SessionState.WAITING:
                log.info("readings %s: held by another copy; waiting, and reading", self.name)
                self._set_state(SessionState.WAITING)
            self._read_waiting(self._poll_s)
            self._write()
        return False

    def _read_waiting(self, seconds: float) -> None:
        """Read the sensor for up to ``seconds`` while another copy holds it, keeping what it sends."""
        deadline = time.monotonic() + seconds
        if self._session is None:
            now = time.monotonic()
            if now < self._retry_at:
                self._stop.wait(min(seconds, self._retry_at - now))
                return
            try:
                self._open_session()
            except Exception as exc:  # noqa: BLE001 - a waiting copy keeps waiting
                self._failed(str(exc), getattr(exc, "fix", ""))
                self._retry_at = time.monotonic() + self._backoff.next_delay()
                self._stop.wait(seconds)
                return
        session = self._session
        while session is not None and not self._stopping():
            left = deadline - time.monotonic()
            if left <= 0:
                return
            try:
                instant = session.read(left)
            except StallTimeout:
                if time.monotonic() - self._last_arrival > self._stall_s + self._grace_s:
                    self._end_session(retry=True)
                return
            except ReadingsSourceError as exc:
                self._failed(str(exc), exc.fix)
                self._end_session(retry=True)
                return
            except Exception as exc:  # noqa: BLE001 - one record never ends a waiting copy
                self._failed(f"{type(exc).__name__}: {exc}", "")
                self._end_session(retry=True)
                return
            if instant is None:
                self._end_session(retry=True)
                return
            received = time.time()
            self._arrived(instant, received)
            if len(self._standby) == self._standby.maxlen:
                self._standby_dropped += 1
            self._standby.append((instant, received))

    def _open_session(self) -> None:
        self._session = self._build(self.connector).open()
        self._session_reads = 0
        self._last_arrival = time.monotonic()

    def _end_session(self, *, retry: bool) -> None:
        self._close_session()
        if retry:
            self._retry_at = time.monotonic() + self._backoff.next_delay()

    def _take_over(self) -> bool:
        """Now holding: open the journal, start the triggers, write what was kept."""
        try:
            cmap = read_channel_map(self.connector.channel_map)
            self._journal = ReadingsJournal.for_connector(self.connector, state_dir=self.state_dir)
        except (ReadingsSourceError, OSError, ValueError) as exc:
            self._failed(f"cannot journal it: {exc}", getattr(exc, "fix", ""))
            self._set_state(SessionState.FAILED)
            return False
        self._units = dict(cmap.units)
        self._start_triggers()
        kept, self._standby = list(self._standby), deque(maxlen=STANDBY_KEEP)
        for instant, received in kept:
            self._journal_one(instant, received)
        if kept:
            log.info("readings %s: took over; wrote what it read while waiting", self.name)
        return True

    def _still_held(self) -> bool:
        """Is the claim still this copy's? Read at most about once a second.

        Either clock moving on is a reason to read it again: a machine that slept can
        have stopped the monotonic clock while the claim went stale by the wall clock.
        """
        now, wall = time.monotonic(), time.time()
        every = min(self._poll_s, 1.0)
        if now - self._last_claim_check < every and 0 <= wall - self._last_claim_wall < every:
            return True
        self._last_claim_check, self._last_claim_wall = now, wall
        claim = self._claim
        if claim is None or not claim.held():
            return False
        claim.touch()
        return True

    def _hold(self) -> str:
        """Keep sessions on the held instrument. ``stopped`` | ``lost`` (the claim)."""
        self._backoff.reset()
        while True:
            if self._stopping():
                return "stopped"
            if not self._still_held():
                return self._lose_claim()
            if self._session is None:
                self._set_state(
                    SessionState.RECONNECTING if self._reconnects else SessionState.CONNECTING
                )
                try:
                    with self._keeping_the_claim():  # bounded by the source's own timeouts
                        self._open_session()
                except ReadingsSourceError as exc:
                    self._failed(str(exc), exc.fix)
                    if not self._wait_to_reconnect():
                        return "stopped"
                    continue
                except Exception as exc:  # noqa: BLE001 - one sensor's fault never ends the service
                    self._failed(f"{type(exc).__name__}: {exc}", "")
                    if not self._wait_to_reconnect():
                        return "stopped"
                    continue
            end, produced = self._stream(self._session)
            self._close_session()
            if self._stop.is_set() or end == "stopped":
                return "stopped"
            if end == "lost-claim":
                return self._lose_claim()
            if produced:
                self._backoff.reset()
            log.info("readings %s: session lost (%s); reconnecting", self.name, end)
            if not self._wait_to_reconnect():
                return "stopped"

    def _stream(self, session: ReadingsSession) -> tuple[str, int]:
        """Journal instants until the session ends. Returns ``(why, records)``."""
        produced = 0
        while True:
            if self._stopping():
                return "stopped", produced
            timeout = self._stall_s + (self._grace_s if self._session_reads == 0 else 0.0)
            try:
                instant = session.read(timeout)
            except StallTimeout:
                self._failed(
                    f"no record for {timeout:g} s: the sensor stalled",
                    "capture reconnects by itself; check that the sensor is still sending",
                )
                return "stall", produced
            except ReadingsSourceError as exc:  # a bad record among them: reconnect
                self._failed(str(exc), exc.fix)
                return "error", produced
            except Exception as exc:  # noqa: BLE001 - one record never ends the capture thread
                self._failed(
                    f"could not read a record ({type(exc).__name__}: {exc})",
                    "capture reconnects by itself; if it keeps happening, check the sensor",
                )
                return "error", produced
            if instant is None:
                if not self._stop.is_set():
                    self._failed(
                        f"the sensor ended the session after {self._session_reads} record(s)",
                        "capture reconnects by itself; check the sensor if it keeps ending",
                    )
                return "eof", produced
            received = time.time()
            self._arrived(instant, received)
            # Before the write, not after: a holder that paused past the stale window (the
            # machine slept, a write hung) wakes with a record in hand while the new holder
            # is already writing. One writer at a time (ADR-275 D5).
            if not self._still_held():
                return "lost-claim", produced
            if not self._journal_one(instant, received):
                return "error", produced  # not a record: reconnect and find the boundary again
            produced += 1
            if self._state is not SessionState.RUNNING:
                self._error = self._fix = None
                self._set_state(SessionState.RUNNING)
                log.info("readings %s: running", self.name)
            self._write()

    def _arrived(self, instant: Instant, received: float) -> None:
        self._session_reads += 1
        self._last_arrival = time.monotonic()
        self._arrivals.append(self._last_arrival)
        self._offsets.append(received - instant.ts)
        self._last_record_at = self._clock()

    def _journal_one(self, instant: Instant, received: float) -> bool:
        """Journal one instant. ``False`` for one that cannot be a record (it is counted)."""
        journal = self._journal
        if journal is None:
            return True
        try:
            written = journal.write(instant, received_at=received)
        except OSError as exc:  # a full disk is counted; capture goes on
            self._unwritten += 1
            self._failed(f"could not write the journal: {exc}", "free space on the journal's disk")
            return True
        except Exception as exc:  # noqa: BLE001 - a time or value that is not one, from any reader
            self._unwritten += 1
            self._failed(
                f"a record could not be journaled ({type(exc).__name__}: {exc})",
                "capture reconnects by itself; if it keeps happening, check that the "
                "instrument's settings match what the sensor sends",
            )
            return False
        if written is not None:
            self._records += 1
            if self._triggers is not None:
                self._triggers.wake()
        return True

    def _drop_journal(self) -> None:
        """Let go of the writer; what it counted stays in this copy's counters."""
        journal, self._journal = self._journal, None
        if journal is not None:
            self._repeats += journal.repeats
            self._unwritten += journal.unwritten

    def _lose_claim(self) -> str:
        log.warning("readings %s: no longer holds its claim; stops writing", self.name)
        self._stop_triggers(None)  # not ours to close any more: the new holder does
        self._drop_journal()
        self._claim = None
        self._set_state(SessionState.WAITING)
        return "lost"

    def _failed(self, message: str, fix: str) -> None:
        self._error, self._fix = message, fix or None
        log.warning("readings %s: %s", self.name, message)

    def _wait_to_reconnect(self) -> bool:
        self._reconnects += 1
        self._set_state(SessionState.RECONNECTING)
        with self._keeping_the_claim():  # a back-off can outlast the stale window
            self._sleep(self._backoff.next_delay())
        return not self._stopping()

    @contextlib.contextmanager
    def _keeping_the_claim(self):
        """Touch the claim every second for the length of a wait that is bounded by design."""
        done = threading.Event()
        every = min(1.0, rs.CLAIM_STALE_S / 4)

        def beat() -> None:
            while not done.wait(every):
                claim = self._claim
                if claim is not None:
                    claim.touch()

        beater = threading.Thread(target=beat, name=f"readings-claim-{self.name}", daemon=True)
        beater.start()
        try:
            yield
        finally:
            done.set()
            beater.join(timeout=2.0)

    def _close_session(self) -> None:
        session, self._session = self._session, None
        if session is not None:
            self._partial += getattr(session, "partial", 0)
            with contextlib.suppress(Exception):
                session.close()

    # ---- triggers ---------------------------------------------------------------------

    def _attachments(self) -> tuple[Any, ...]:
        """The trigger tables in the instrument's file now, or the ones it was started with."""
        try:
            return tuple(load(self.name, state_dir=self.state_dir).triggers)
        except (ConnectorNotFound, NotAReadingsConnector, InvalidSourceConfig, OSError, ValueError):
            return tuple(self.connector.triggers)

    def _source_changed(self) -> str | None:
        try:
            on_disk = load(self.name, state_dir=self.state_dir)
        except (ConnectorNotFound, NotAReadingsConnector, InvalidSourceConfig, OSError, ValueError):
            return None
        keys = ("source", "credential_ref", "channel_map", "sensitivity", "max_journal_mb")
        now = tuple(
            dict(v) if k == "source" else v for k, v in ((k, getattr(on_disk, k)) for k in keys)
        )
        was = tuple(
            dict(v) if k == "source" else v
            for k, v in ((k, getattr(self.connector, k)) for k in keys)
        )
        if now == was:
            return None
        from .naming import command

        cmd = command()
        return (
            "the instrument's own settings changed too; they apply when capture restarts: "
            f"`{cmd} stop {self.name}`, then `{cmd} start {self.name}`"
        )

    def _apply_triggers(self, request: str | None, *, atomic: bool) -> None:
        triggers = self._triggers
        if triggers is None:
            return
        try:
            result = triggers.apply(self._attachments(), atomic=atomic)
        except Exception as exc:  # noqa: BLE001 - a broken attachment never stops capture
            result = {"running": [], "errors": [f"{type(exc).__name__}: {exc}"], "applied": False}
        self._reload_ack = {
            "request": request,
            "applied": result["applied"],
            "running": result["running"],
            "errors": result["errors"],
            "note": self._source_changed() if request else None,
            "at": _iso(time.time()),
        }
        for error in result["errors"]:
            log.warning("readings %s: %s", self.name, error)

    def _start_triggers(self) -> None:
        assert self._journal is not None
        self._triggers = TriggerSet(
            self.name,
            state_dir=self.state_dir,
            journal=self._journal,
            units=self._units,
            catalog=self._catalog,
        )
        try:
            closed = self._triggers.recover()
            if closed:
                log.info(
                    "readings %s: closed %d episode(s) a previous holder left open",
                    self.name,
                    len(closed),
                )
        except OSError as exc:
            log.warning("readings %s: could not close what was left open: %s", self.name, exc)
        with self._reload_lock:
            self._reload_seen = rs.read_reload_request(self.name, self.state_dir)
            self._apply_triggers(self._reload_seen, atomic=False)
        self._triggers.start()
        self._watch_reloads()

    def _watch_reloads(self) -> None:
        """Answer ``connector reload`` about once a second, whatever capture is waiting on."""
        done = threading.Event()
        self._reload_done = done
        every = min(self._poll_s, 1.0)

        def watch() -> None:
            while not done.wait(every):
                try:
                    self._maybe_reload()
                except Exception as exc:  # noqa: BLE001 - a reload that fails is reported
                    log.warning("readings %s: applying a reload failed: %s", self.name, exc)

        threading.Thread(target=watch, name=f"readings-reload-{self.name}", daemon=True).start()

    def _maybe_reload(self) -> None:
        if self._triggers is None:
            return
        request = rs.read_reload_request(self.name, self.state_dir)
        if request is None or request == self._reload_seen:
            return
        with self._reload_lock:
            if request == self._reload_seen or self._triggers is None:
                return
            self._reload_seen = request
            log.info("readings %s: reloading its triggers", self.name)
            self._apply_triggers(request, atomic=True)
        self._write(force=True)

    def _stop_triggers(self, reason: str | None) -> None:
        if self._reload_done is not None:
            self._reload_done.set()
            self._reload_done = None
        with self._reload_lock:
            triggers, self._triggers = self._triggers, None
        if triggers is not None:
            try:
                triggers.stop(reason=reason)
            except Exception as exc:  # noqa: BLE001 - stopping goes on
                log.warning("readings %s: stopping its triggers: %s", self.name, exc)

    # ---- telling other processes ---------------------------------------------------------

    def _set_state(self, state: SessionState, *, write: bool = True) -> None:
        self._state = state
        if write:
            self._write(force=True)

    def _write(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_write < self._status_interval_s:
            return
        self._last_write = now
        try:
            if self._claim is not None:
                rs.write_live(self.name, self.snapshot(), self.state_dir)
            elif self._state is SessionState.WAITING:
                rs.write_standby(self.name, self.copy_id, self.snapshot(), self.state_dir)
        except OSError as exc:  # a full disk must not stop capture
            log.warning("readings %s: could not write its status: %s", self.name, exc)


__all__ = [
    "FIRST_RECORD_GRACE_S",
    "InstrumentSupervisor",
    "STALL_S",
    "STANDBY_KEEP",
    "SessionState",
]
