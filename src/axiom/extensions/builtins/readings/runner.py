# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The trigger runner: the triggers attached to one instrument, in the copy that holds it
(ADR-275 D6, RDG-012..014; spec-readings §Triggers).

The holder runs an instrument's triggers on one thread. It reads the instrument's journal
through the cursor :data:`CURSOR`, which starts at the journal's end the first time and is
committed after each record, so a restart resumes at the next one. Capture wakes it after
each write; nothing polls. A trigger never slows capture, and a record is never dropped
for a slow trigger: it waits in the journal.

The cursor is the instrument's, and it can be behind the journal's end: the holder stopped
between a write and the read of it, or a slow trigger has the thread waiting. So a trigger
that is new to the instrument does not start at the cursor. Its start is the journal's end
at the moment it is attached, taken while no record is being fed, and it is fed nothing
journaled before that. Each attachment's start is kept beside the journal
(:data:`ATTACHED`), which is how the next holder tells a trigger that resumes from one
that is new.

For each record, each trigger in turn (upstreams before the triggers ``on`` them, and
otherwise in attachment order) is given the events written since its last record by the
attachments it is on, then the record. Every event is checked against the contract before
it is journaled: it names this instrument and this trigger, a ``started`` opens a key that
is not open, an ``ended`` closes one that is. It is written with its trigger's declared
sensitivity (ADR-267). A trigger that raises is counted and fed the next record; one that
raises ``TriggerConfigError`` is ``failed``, with its fix, and fed nothing more.

An episode is never left open. Its key is kept on disk while it is open, and its ``ended``
is written by the runner when the trigger cannot write it: when capture stops, when
``connector reload`` replaces or detaches the trigger, when the next holder finds what a
crashed one left open, and on ``revoke``.
"""

from __future__ import annotations

import copy
import dataclasses
import functools
import json
import logging
import os
import threading
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from axiom.extensions.builtins.instrument.shared import triggers as _shared

from . import ledger
from . import state as rs
from .record import Record
from .triggers import (
    DEFAULT_SENSITIVITY,
    TriggerCatalog,
    TriggerConfigError,
    TriggerEvent,
    on_entries,
)
from .triggers import catalog as default_catalog

if TYPE_CHECKING:
    from .journal import ReadingsJournal

log = logging.getLogger(__name__)

#: Why the capture service, not the trigger, closed an episode (``detail.reason``).
REASON_STOPPED = "capture stopped"
REASON_DETACHED = "detached by connector reload"
REASON_RECONFIGURED = "reconfigured by connector reload"
REASON_LOST = "capture ended before the episode closed"
REASON_REVOKED = "the instrument was revoked"
CLOSED_BY = _shared.CLOSED_BY
#: The journal cursor the triggers of an instrument read through.
CURSOR = "triggers"
#: The file in the journal's directory that keeps, by attachment, the first record it is fed.
ATTACHED = "attached.json"
#: Records read from the journal at a time.
BATCH = 256
#: The events a trigger can have pending; past it, the oldest is dropped and counted.
EVENTS_MAXSIZE = 256


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _command() -> str:
    from .naming import command

    return command()


def check_attachments(
    tables: Iterable[Mapping[str, Any]], catalog: TriggerCatalog | None = None
) -> list[str]:
    """Every reason these attachments cannot run, each with its fix; ``[]`` if they all build."""
    found = catalog if catalog is not None else default_catalog()
    return _shared.check_attachments(tables, found)


def close_open_episodes(stream: str, state_dir: Path, *, reason: str) -> list[TriggerEvent]:
    """Write ``ended`` for every episode left open on disk for ``stream``, and forget them."""
    return _shared.close_open_episodes(
        stream, state_dir, why=reason, at=_now(), state=rs, append=ledger.append
    )


class TriggerRunner:
    """One attached trigger. Fed on the instrument's runner thread, one record at a time."""

    def __init__(
        self,
        stream: str,
        name: str,
        config: Mapping[str, Any],
        trigger: Any,
        *,
        record: Callable[[TriggerEvent], None],
    ) -> None:
        self.stream = stream
        self.name = name
        self.config = dict(config)
        self.trigger = trigger
        self.label = f"{getattr(trigger, 'name', name)}@{getattr(trigger, 'version', '?')}"
        self._record = record
        self._lock = threading.Lock()
        self._state = "stopped"
        self._records = self._events = self._errors = 0
        self._last_error: str | None = None
        self._fix: str | None = None
        self._open: dict[str, TriggerEvent] = {}
        #: ``on`` as written, and as ``{(attachment, kind or None)}`` (ADR-264).
        self.on: list[str] = list(self.config.get("on") or [])
        self._takes = set(on_entries(self.config))
        self._inbox: deque[TriggerEvent] = deque()
        self._events_in = self._events_dropped = 0
        #: The journal offset of the first record it is fed: the journal's end when it was
        #: attached. Set by the :class:`TriggerSet`; ``0`` is every record.
        self.since = 0

    @property
    def state(self) -> str:
        """``running``, ``failed`` or ``stopped``."""
        return self._state

    @property
    def upstreams(self) -> list[str]:
        return sorted({upstream for upstream, _ in self._takes})

    def takes(self, upstream: str, kind: str) -> bool:
        return (upstream, None) in self._takes or (upstream, kind) in self._takes

    def give(self, event: TriggerEvent) -> None:
        """Keep a copy of ``event`` for :meth:`feed`; past :data:`EVENTS_MAXSIZE` the oldest goes."""
        if self._state != "running":
            return
        self._inbox.append(copy.deepcopy(event))
        if len(self._inbox) > EVENTS_MAXSIZE:
            self._inbox.popleft()
            self._events_dropped += 1

    def start(self) -> None:
        try:
            self.trigger.start()
        except TriggerConfigError as exc:
            self._fail(exc.args[0] if exc.args else str(exc), exc.fix)
            return
        except Exception as exc:  # noqa: BLE001 - a trigger that cannot start is that trigger's failure
            self._fail(f"it did not start: {type(exc).__name__}: {exc}", None)
            return
        self._state = "running"

    def feed(self, record: Record) -> None:
        """The events given since the last record, then ``record``."""
        if self._state != "running":
            return
        taker = getattr(self.trigger, "on_event", None)
        while self._inbox and self._state == "running":
            event = self._inbox.popleft()
            self._events_in += 1
            if taker is not None:
                self._call(taker, event, "an event")
        if self._state == "running":
            self._call(self.trigger.observe, record, "a record")
            with self._lock:
                self._records += 1

    def _call(self, fn: Callable[[Any], Any], arg: Any, what: str) -> None:
        try:
            answers = list(fn(arg) or ())
        except TriggerConfigError as exc:
            self._fail(exc.args[0] if exc.args else str(exc), exc.fix)
            return
        except Exception as exc:  # noqa: BLE001 - one bad record never stops capture or anyone else
            with self._lock:
                self._errors += 1
                self._last_error = f"{type(exc).__name__}: {exc}"
            log.warning(
                "readings %s: trigger %s raised on %s: %s", self.stream, self.name, what, exc
            )
            return
        for answer in answers:
            self._accept(answer)

    def _refuse(self, why: str) -> None:
        with self._lock:
            self._errors += 1
            self._last_error = why
        log.warning("readings %s: trigger %s: %s", self.stream, self.name, why)

    def _accept(self, event: Any) -> None:
        if not isinstance(event, TriggerEvent):
            self._refuse(f"observe returned {type(event).__name__}, not a TriggerEvent; dropped")
            return
        if event.stream != self.stream:
            self._refuse(f"an event for instrument {event.stream!r}, not {self.stream!r}; dropped")
            return
        if event.trigger != self.label:
            self._refuse(f"an event names trigger {event.trigger!r}, not {self.label!r}; dropped")
            return
        key = event.incident_key
        is_open = key in self._open
        if event.kind == "started" and is_open:
            self._refuse(f"started {key}, which is already open; dropped (an episode starts once)")
            return
        if event.kind == "ended" and not is_open:
            self._refuse(f"ended {key}, which never started; dropped")
            return
        try:
            self._record(event)
        except Exception as exc:  # noqa: BLE001 - a full disk is counted; capture goes on
            self._refuse(f"could not write the event: {type(exc).__name__}: {exc}")
            return  # not saved, so not counted and not open: the list mirrors the journal
        with self._lock:
            if event.kind == "started":
                self._open[key] = event
            elif event.kind == "ended":
                self._open.pop(key, None)
            self._events += 1

    def _fail(self, message: str, fix: str | None) -> None:
        with self._lock:
            self._state = "failed"
            self._errors += 1
            self._last_error, self._fix = message, fix or None
        log.warning("readings %s: trigger %s failed: %s", self.stream, self.name, message)

    def stop(self, *, reason: str | None = REASON_STOPPED) -> list[TriggerEvent]:
        """Feed it nothing more and tell it to stop. With a ``reason``, write ``ended`` for every
        episode it has open; ``None`` writes nothing (the copy no longer holds the instrument)."""
        self._inbox.clear()
        closed: list[TriggerEvent] = []
        if reason is not None:
            with self._lock:
                still_open, self._open = list(self._open.values()), {}
            for started in still_open:
                ended = _shared.closing(started, reason, at=_now())
                try:
                    self._record(ended)
                    closed.append(ended)
                except Exception as exc:  # noqa: BLE001
                    log.warning(
                        "readings %s: could not close %s: %s",
                        self.stream,
                        started.incident_key,
                        exc,
                    )
        try:
            self.trigger.stop()
        except Exception as exc:  # noqa: BLE001 - stopping goes on
            log.warning("readings %s: trigger %s raised on stop: %s", self.stream, self.name, exc)
        if self._state != "failed":
            self._state = "stopped"
        return closed

    def health(self) -> dict[str, Any]:
        try:
            own = dict(self.trigger.health() or {})
        except Exception as exc:  # noqa: BLE001
            own = {"error": f"{type(exc).__name__}: {exc}"}
        with self._lock:
            return {
                "name": self.name,
                "trigger": self.label,
                "state": self._state,
                "records": self._records,
                "events": self._events,
                "errors": self._errors,
                "last_error": self._last_error,
                "fix": self._fix,
                "open": sorted(self._open),
                "on": list(self.on),
                "events_in": self._events_in,
                "events_dropped": self._events_dropped,
                "config": dict(self.config),
                "health": own,
            }


def _unbuilt(name: str, config: Mapping[str, Any], exc: TriggerConfigError) -> dict[str, Any]:
    return {
        "name": name,
        "trigger": None,
        "state": "failed",
        "records": 0,
        "events": 0,
        "errors": 1,
        "last_error": str(exc),
        "fix": exc.fix or None,
        "open": [],
        "on": list(config.get("on") or []),
        "events_in": 0,
        "events_dropped": 0,
        "config": dict(config),
        "health": {},
    }


def _ordered(runners: Mapping[str, TriggerRunner], attached: list[str]) -> list[TriggerRunner]:
    """Upstreams before the triggers on them; otherwise in attachment order."""
    rank = {name: i for i, name in enumerate(attached)}
    names = sorted(runners, key=lambda n: rank.get(n, len(rank)))
    done: list[str] = []
    seen: set[str] = set()

    def visit(name: str) -> None:
        if name in seen or name not in runners:
            return
        seen.add(name)
        for upstream in runners[name].upstreams:
            visit(upstream)
        done.append(name)

    for name in names:
        visit(name)
    return [runners[n] for n in done]


class TriggerSet:
    """The triggers attached to one instrument, applied from its connector file, and the
    thread that feeds them the instrument's journal."""

    def __init__(
        self,
        stream: str,
        *,
        state_dir: Path,
        journal: ReadingsJournal,
        units: Mapping[str, str],
        catalog: TriggerCatalog | None = None,
    ) -> None:
        self.stream = stream
        self._state_dir = Path(state_dir)
        self._journal = journal
        self._units = dict(units)
        self._catalog = catalog
        #: The runners, their order and wiring: held briefly, so status never waits on a trigger.
        self._lock = threading.RLock()
        #: Held while a record is fed, and while attachments change or stop.
        self._feeding = threading.RLock()
        self._episodes = threading.Lock()
        self._runners: dict[str, TriggerRunner] = {}
        self._order: list[TriggerRunner] = []
        self._attached: list[str] = []
        self._unbuilt: dict[str, dict[str, Any]] = {}
        self._listeners: dict[str, tuple[TriggerRunner, ...]] = {}
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self._offset = 0
        self._fed = 0
        self._missed = 0

    @property
    def runners(self) -> dict[str, TriggerRunner]:
        with self._lock:
            return dict(self._runners)

    # ---- events --------------------------------------------------------------------

    def _record(self, event: TriggerEvent) -> None:
        """Journal the event, and keep the episodes that are open on disk."""
        ledger.append(event, self._state_dir)
        if event.kind not in ("started", "ended"):
            return
        with self._episodes:
            episodes = rs.read_open_episodes(self.stream, self._state_dir)
            if event.kind == "started":
                episodes[event.incident_key] = event.as_dict()
            else:
                episodes.pop(event.incident_key, None)
            rs.write_open_episodes(self.stream, episodes, self._state_dir)

    def _record_from(self, name: str, sensitivity: str, event: TriggerEvent) -> None:
        """Write ``event`` for attachment ``name`` with the trigger's declared class, then
        give it to the triggers on it."""
        if event.sensitivity != sensitivity:
            event = dataclasses.replace(event, sensitivity=sensitivity)
        self._record(event)
        for listener in self._listeners.get(name, ()):
            if listener.takes(name, event.kind):
                listener.give(event)

    def recover(self) -> list[TriggerEvent]:
        """Close what a previous holder of this instrument left open (:data:`REASON_LOST`)."""
        with self._episodes:
            return close_open_episodes(self.stream, self._state_dir, reason=REASON_LOST)

    # ---- attachments -----------------------------------------------------------------

    def apply(self, tables: Iterable[Mapping[str, Any]], *, atomic: bool = False) -> dict[str, Any]:
        """Make the running triggers these: keep an unchanged one, replace a changed one, detach
        a removed one. ``atomic`` (a reload): if any attachment does not build, nothing changes.

        Returns ``{"running": [names], "errors": [reasons], "applied": bool}``.
        """
        found = self._catalog if self._catalog is not None else default_catalog()
        names, errors = _shared.attachment_names(tables, command=_command())
        refused: dict[str, TriggerConfigError] = {}
        for refused_names, exc in _shared.unworkable_on(names):
            errors.append(_shared.reason(exc))
            for name in refused_names:
                refused.setdefault(name, exc)
        with self._feeding, self._lock:
            built: dict[str, tuple[dict[str, Any], Any]] = {}
            unbuilt: dict[str, dict[str, Any]] = {}
            for name, config in names.items():
                if config is None:
                    continue
                current = self._runners.get(name)
                if name in refused:
                    if current is None:
                        unbuilt[name] = _unbuilt(name, config, refused[name])
                    continue
                if current is not None and current.config == config and current.state == "running":
                    continue
                try:
                    _, cfg, trigger = found.build({"name": name, **config})
                except TriggerConfigError as exc:
                    errors.append(_shared.reason(exc))
                    if current is None:
                        unbuilt[name] = _unbuilt(name, config, exc)
                    continue
                built[name] = (cfg, trigger)
            if atomic and errors:
                return {"running": self._running(), "errors": errors, "applied": False}
            fresh: list[TriggerRunner] = []
            # Read while nothing is being fed (``_feeding``): what a new attachment starts at.
            attached, end = self._read_attached(), self._journal_end()
            for name, (cfg, trigger) in built.items():
                current = self._runners.get(name)
                if current is not None:
                    current.stop(reason=REASON_RECONFIGURED)
                runner = TriggerRunner(
                    self.stream,
                    name,
                    cfg,
                    trigger,
                    record=functools.partial(
                        self._record_from,
                        name,
                        getattr(trigger, "sensitivity", DEFAULT_SENSITIVITY),
                    ),
                )
                # One that ran under this name, here or in the last holder, goes on from
                # where it was; a new one starts at the journal's end.
                runner.since = current.since if current is not None else attached.get(name, end)
                self._runners[name] = runner
                self._unbuilt.pop(name, None)
                fresh.append(runner)
            self._unbuilt.update(unbuilt)
            for name in [n for n in self._runners if n not in names]:
                self._runners.pop(name).stop(reason=REASON_DETACHED)
            for name in [n for n in self._unbuilt if n not in names or n in self._runners]:
                self._unbuilt.pop(name)
            self._attached = list(names)
            wired: dict[str, list[TriggerRunner]] = {}
            for runner in self._runners.values():
                for upstream in runner.upstreams:
                    wired.setdefault(upstream, []).append(runner)
            self._listeners = {name: tuple(rs_) for name, rs_ in wired.items()}
            for runner in fresh:
                runner.start()
            self._order = _ordered(self._runners, self._attached)
            self._write_attached({name: r.since for name, r in self._runners.items()}, attached)
            return {"running": self._running(), "errors": errors, "applied": True}

    def _running(self) -> list[str]:
        return sorted(n for n, r in self._runners.items() if r.state == "running")

    def _journal_end(self) -> int:
        with self._journal.lock:
            return int(self._journal.journal.end)

    def _attached_path(self) -> Path:
        return Path(self._journal.root) / ATTACHED

    def _read_attached(self) -> dict[str, int]:
        """``{attachment: the offset of the first record it is fed}``, as the last apply left it."""
        try:
            data = json.loads(self._attached_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): v for k, v in data.items() if isinstance(v, int) and v >= 0}

    def _write_attached(self, attached: dict[str, int], before: dict[str, int]) -> None:
        """Keep them for the next holder. One that is not kept is new to it: it starts at
        the journal's end then, and misses what was journaled in between."""
        if attached == before:
            return
        path = self._attached_path()
        tmp = path.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(attached, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            log.warning(
                "readings %s: could not keep where its triggers start: %s", self.stream, exc
            )

    # ---- the thread ------------------------------------------------------------------

    def start(self) -> None:
        """Feed the triggers from the journal, from where they left off."""
        journal = self._journal
        with journal.lock:
            if CURSOR not in journal.journal.cursor_names():
                journal.journal.commit(CURSOR, journal.journal.end)
            self._offset = journal.journal.cursor(CURSOR)
        self._thread = threading.Thread(
            target=self._run, name=f"readings-triggers-{self.stream}", daemon=True
        )
        self._thread.start()

    def wake(self) -> None:
        """A record was written."""
        self._wake.set()

    def _run(self) -> None:
        journal = self._journal
        while not self._stopping.is_set():
            self._wake.clear()
            with journal.lock:
                head = journal.journal.head
            if self._offset < head:
                self._missed += head - self._offset
                self._offset = head
            batch = journal.read(self._offset, BATCH)
            if not batch:
                self._wake.wait()
                continue
            for offset, journaled in batch:
                if self._stopping.is_set():
                    return
                record = Record.of(journaled, stream=self.stream, units=self._units)
                with self._feeding:
                    with self._lock:
                        order = list(self._order)
                    for runner in order:
                        if offset >= runner.since:
                            runner.feed(record)
                self._offset = offset + 1
                self._fed += 1
                with journal.lock:
                    journal.journal.commit(CURSOR, self._offset)

    def stop(self, *, reason: str | None = REASON_STOPPED) -> None:
        self._stopping.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=10.0)
        with self._feeding:
            with self._lock:
                self._listeners = {}
                runners, self._runners = list(self._order), {}
                self._order = []
                self._unbuilt.clear()
            for runner in runners:
                runner.stop(reason=reason)

    def health(self) -> list[dict[str, Any]]:
        """Each runner's health, by name, failed ones included."""
        with self._lock:
            rows = [r.health() for r in self._runners.values()] + list(self._unbuilt.values())
        return sorted(rows, key=lambda r: r["name"])

    def progress(self) -> dict[str, Any]:
        """Where the triggers are in the journal: ``offset``, ``fed``, ``missed`` (dropped from
        the journal before they were read)."""
        return {"offset": self._offset, "fed": self._fed, "missed": self._missed}


__all__ = [
    "ATTACHED",
    "BATCH",
    "CLOSED_BY",
    "CURSOR",
    "EVENTS_MAXSIZE",
    "REASON_DETACHED",
    "REASON_LOST",
    "REASON_RECONFIGURED",
    "REASON_REVOKED",
    "REASON_STOPPED",
    "TriggerRunner",
    "TriggerSet",
    "check_attachments",
    "close_open_episodes",
]
