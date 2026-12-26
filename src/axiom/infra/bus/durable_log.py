# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The node's durable bus log: every process's default bus appends to one bounded place.

Each process has its own in-memory bus, so an event published by a background service, a timer
job or a command reaches only that process's subscribers. The durable log is how a reader in
another process (the journal's catch-up in the serving process) sees it: the process-default bus
appends every event it publishes to ``<state dir>/bus/events-<YYYYMMDD>-<n>.jsonl`` (UTC day).

- **Shared by every process.** At most one file is current; each line is one ``O_APPEND`` write
  under the file's exclusive ``flock``, so processes never interleave lines. A reader reads by
  file and byte offset, whole lines only.
- **Bounded by size, not only by age** (the owner's condition, 2026-12-09). Four limits
  (:mod:`axiom.infra.bus.log_limits`, derived from the node and overridable, each naming its
  source): a file rolls to ``n + 1`` when the next line would pass ``file_bytes``; a finished
  file (rolled, or of a past day) is gzipped (:mod:`axiom.infra.bus.log_files`); before a file
  is archived and after, the oldest files go until everything in ``bus/`` fits ``max_bytes``
  with room kept for the active file, so the directory never holds more than ``max_bytes`` plus
  one line; archives older than ``retention_days`` go too. What a cap or the age removed is left
  as an empty marker with its line count, so the journal records a gap instead of losing events
  silently. All of it runs on write (a byte count kept in-process, a ``stat`` under the lock) and
  at process start, under the directory lock: no timer, and the same files and limits always
  give the same result.
- **A low-disk guard.** When free space on the state dir's filesystem falls below
  ``min_free_bytes`` the log stops writing (publishing goes on), one ``keel.escalation`` is
  raised per node, and the log resumes (with one ``keel.resolved``) when space returns.
- **A projection, never the payload.** A payload can carry a whole tool result, an argument
  value or a credential, and the bus redacts nothing, so a line holds the event's envelope
  (``id``, ``subject``, ``timestamp``, ``source``) and only the payload keys a summary needs:
  ids, a short line of text, status words, site, actor, the principals it was done for, a time,
  and its classification. Every string is credential-scanned and truncated. A payload whose
  classification is ``controlled`` (or that is marked an export-controlled record) is written as
  its classification alone. The format is still :meth:`Event.to_dict`, so ``replay()`` reads it.
- **Off switch.** ``AXIOM_BUS_LOG=0`` (also ``false``, ``no``, ``off``) keeps the default bus
  in memory only, as it was before.

Writing never fails a publisher: a log that cannot be written is logged once and skipped.
:func:`status` reports the effective limits, their sources, the use, the files, the oldest
event kept and the guard (``node.bus_log``, ``axi node bus-log``, and the health report).
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import re
import threading
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final

from axiom.infra.bus import log_files, log_limits
from axiom.infra.bus.event_bus import EventBus
from axiom.infra.bus.in_process import InProcessTransport
from axiom.infra.bus.types import Event

log = logging.getLogger("axiom.infra.bus.durable_log")

BUS_LOG_ENV: Final[str] = "AXIOM_BUS_LOG"
LOG_DIRNAME: Final[str] = "bus"
#: The finding raised once per node when the guard stops the log, and when it resumes.
FINDING_SUBJECT: Final[str] = "keel.escalation"
RESOLVED_SUBJECT: Final[str] = "keel.resolved"
FINDING_CHECK: Final[str] = "bus_log_low_disk"
#: While the guard holds, free space is looked at again every this many events.
GUARD_RECHECK_EVENTS: Final[int] = 64
#: Free space is looked at after at least this many bytes written by this process.
FREE_CHECK_BYTES: Final[int] = 64 * 1024

#: Payload keys a line keeps when their value is a scalar: what a summary row is made from.
KEPT_KEYS: Final[frozenset[str]] = frozenset({
    # ids the event concerns
    "id", "event_id", "candidate", "connector", "name", "branch", "tag", "pr", "item",
    # a short line of text and the status words
    "summary", "message", "reason", "title", "level", "state", "outcome", "status", "severity",
    # labels, actor and time
    "site", "site_id", "logbook", "principal", "actor", "ts", "timestamp", "at",
    "classification",
})  # fmt: skip
#: Keys naming the principals a record was done for; a list of strings is kept.
FOR_KEYS: Final[tuple[str, ...]] = (
    "requester", "requested_by", "for_principal", "on_behalf_of", "for",
)  # fmt: skip
#: A key whose name says it holds a credential is dropped even when it ends in ``_id``.
_SECRETISH = re.compile(r"secret|token|password|passwd|credential|api_key|apikey|private", re.I)
#: Classifications that are written as the classification alone.
WITHHELD_CLASSIFICATIONS: Final[frozenset[str]] = frozenset({"controlled"})
MAX_TEXT: Final[int] = 240
MAX_FOR: Final[int] = 8


def enabled() -> bool:
    """Whether the process-default bus keeps the durable log (on unless switched off)."""
    value = (os.environ.get(BUS_LOG_ENV) or "").strip().lower()
    return value not in ("0", "false", "no", "off")


def log_dir(state_dir: Path | None = None) -> Path:
    """``<state dir>/bus``: the node's durable bus log directory."""
    if state_dir is None:
        from axiom.infra.paths import get_user_state_dir

        state_dir = get_user_state_dir()
    return Path(state_dir) / LOG_DIRNAME


def _clean_text(value: str) -> str:
    from axiom.infra.secret_scan import redact

    text, _ = redact(value)
    return text if len(text) <= MAX_TEXT else text[: MAX_TEXT - 1] + "…"


def _scalar(value: Any) -> Any:
    if isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _clean_text(value)
    return None


def _kept(key: str) -> bool:
    if _SECRETISH.search(key):
        return False
    return key in KEPT_KEYS or key.endswith("_id")


def project_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    """The payload keys a line keeps, credential-scanned and truncated; see the module doc."""
    payload = payload if isinstance(payload, dict) else {}
    classification = payload.get("classification")
    if (isinstance(classification, str) and classification.lower() in WITHHELD_CLASSIFICATIONS) or (
        payload.get("is_ec_record") is True
    ):
        return {"classification": "controlled"}
    out: dict[str, Any] = {}
    for key, value in payload.items():
        if not isinstance(key, str):
            continue
        if key in FOR_KEYS and not _SECRETISH.search(key):
            values = value if isinstance(value, (list, tuple)) else [value]
            kept = [_clean_text(v) for v in values if isinstance(v, str) and v][:MAX_FOR]
            if kept:
                out[key] = kept if isinstance(value, (list, tuple)) else kept[0]
            continue
        if not _kept(key):
            continue
        scalar = _scalar(value)
        if scalar is not None:
            out[key] = scalar
    return out


def record_for(event: Event) -> dict[str, Any]:
    """The line written for ``event``: :meth:`Event.to_dict`'s shape with a projected payload
    and no envelope (a signed envelope is a federation transport's, never the file's)."""
    return {
        "id": event.id,
        "subject": event.subject,
        "timestamp": event.timestamp,
        "source": _clean_text(event.source) if event.source else "",
        "payload": project_payload(event.payload),
        "envelope": {},
    }


def encode_line(record: dict[str, Any]) -> bytes:
    return (json.dumps(record, default=str, separators=(",", ":"), sort_keys=True) + "\n").encode()


class DailyLogTransport(InProcessTransport):
    """An :class:`InProcessTransport` whose durable log is the node's bounded bus log.

    Args:
        directory: ``<state dir>/bus``.
        limits: The limits; ``None`` resolves them from the node (:func:`log_limits.resolve`).
        today: The clock, for tests; defaults to the UTC date now.
        disk_usage: The filesystem probe, for tests; defaults to :data:`log_files.disk_usage`.
        on_finding: Called as ``(kind, payload)`` with ``engaged`` or ``resolved`` when this
            process raises the guard's finding; :func:`durable_bus` publishes it.
    """

    def __init__(
        self,
        directory: Path,
        *,
        limits: log_limits.Limits | None = None,
        today: Callable[[], date] | None = None,
        disk_usage: Callable[[Any], Any] | None = None,
        on_finding: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        super().__init__(log_path=None)
        self._directory = Path(directory)
        self._disk_usage = disk_usage
        self._limits = limits or log_limits.resolve(self._directory, disk_usage=disk_usage)
        self._today = today or (lambda: datetime.now(UTC).date())
        self._lock = threading.RLock()
        # The open current file: (pid, fd, key, path). Reopened after a roll, a day's turn or a fork.
        self._open: tuple[int, int, tuple[date, int], Path] | None = None
        self._written = 0
        self._check_every = max(FREE_CHECK_BYTES, self._limits.file_bytes.value // 16)
        self._engaged = False
        self._engaged_events = 0
        self._dropped = 0
        self._pass = 0
        self._pending: list[tuple[str, dict[str, Any]]] = []
        self._warned = False
        self.on_finding = on_finding
        with self._lock:
            try:
                self._maintain(self._today(), 0, open_target=False)
            except Exception as exc:  # noqa: BLE001 - a log that cannot start never fails start-up
                self._warn(exc)
        atexit.register(self.close)

    # -- reporting ---------------------------------------------------------------------

    @property
    def directory(self) -> Path:
        return self._directory

    @property
    def limits(self) -> log_limits.Limits:
        return self._limits

    @property
    def guard_engaged(self) -> bool:
        return self._engaged

    def durability_log_path(self) -> Path | None:
        """The current file: what ``EventBus.replay()`` reads."""
        if self._open is not None:
            return self._open[3]
        today = self._today()
        current = [f for f in log_files.scan(self._directory) if not f.archived and f.day == today]
        return current[-1].path if current else log_files.active_path(self._directory, today, 1)

    # -- writing -----------------------------------------------------------------------

    def accept(self, event: Event) -> None:
        try:
            line = encode_line(record_for(event))
        except Exception as exc:  # noqa: BLE001 - the log never fails a publisher
            self._warn(exc)
            return
        with self._lock:
            try:
                self._accept(line, event.subject)
            except Exception as exc:  # noqa: BLE001 - the log never fails a publisher
                self._warn(exc)
            notices, self._pending = self._pending, []
        for kind, payload in notices:
            if self.on_finding is not None:
                try:
                    self.on_finding(kind, payload)
                except Exception:  # noqa: BLE001
                    log.debug("bus log: finding not raised", exc_info=True)

    def _accept(self, line: bytes, subject: str) -> None:
        day = self._today()
        if self._engaged:
            if self._pass and subject in (FINDING_SUBJECT, RESOLVED_SUBJECT):
                self._pass -= 1
            else:
                self._engaged_events += 1
                if self._engaged_events >= GUARD_RECHECK_EVENTS:
                    self._engaged_events = 0
                    self._check_free()
                if self._engaged:
                    self._dropped += 1
                    return
        file_bytes = self._limits.file_bytes.value
        for _attempt in range(4):
            fd = self._fd(day, len(line))
            log_files.lock(fd)
            try:
                st = os.fstat(fd)
                stale = st.st_nlink == 0 or (st.st_size > 0 and st.st_size + len(line) > file_bytes)
                if not stale:
                    os.write(fd, line)
            finally:
                log_files.unlock(fd)
            if not stale:
                break
            self._close_fd()
            self._maintain(day, len(line))
        else:
            return
        self._written += len(line)
        if self._written >= self._check_every:
            self._written = 0
            self._check_free()

    def _fd(self, day: date, line_len: int) -> int:
        if self._open is not None:
            pid, fd, key, _ = self._open
            if pid == os.getpid() and key[0] == day:
                return fd
            self._close_fd()
        self._maintain(day, line_len)
        assert self._open is not None
        return self._open[1]

    def _close_fd(self) -> None:
        if self._open is not None:
            pid, fd, _, _ = self._open
            self._open = None
            if pid == os.getpid():
                try:
                    os.close(fd)
                except OSError:
                    pass

    def close(self) -> None:
        """Close the current file. Idempotent; the next publish opens it again."""
        with self._lock:
            self._close_fd()

    def _ensure_directory(self) -> None:
        if not self._directory.is_dir():
            self._directory.mkdir(parents=True, exist_ok=True)
            try:
                self._directory.chmod(0o700)
            except OSError:
                pass

    def _maintain(self, day: date, line_len: int, *, open_target: bool = True) -> None:
        """Roll, archive, prune and open, under the directory lock. Deterministic: the target is
        the newest active file of ``day`` if the line fits, else the next number; every other
        active file is archived oldest first, each after making room for it, its archive and a
        full active file; then the age and the total cap are applied."""
        self._ensure_directory()
        lim = self._limits
        max_bytes, file_bytes = lim.max_bytes.value, lim.file_bytes.value
        directory = self._directory
        with log_files.directory_lock(directory):
            log_files.clear_scraps(directory)
            files = log_files.scan(directory)
            current = [f for f in files if not f.archived and f.day == day]
            cur = current[-1] if current else None
            target: tuple[date, int] | None
            if cur is not None and (cur.size == 0 or cur.size + line_len <= file_bytes):
                target = cur.key
            elif open_target:
                target = (day, max((f.n for f in files if f.day == day), default=0) + 1)
            else:
                target = cur.key if cur is not None else None
            for f in [f for f in files if not f.archived and f.key != target]:
                log_files.make_room(
                    directory, max_bytes=max_bytes,
                    need=2 * f.size + log_files.gzip_margin(f.size) + file_bytes,
                    keep={f.key, target},
                )  # fmt: skip
                if f.path.exists():
                    log_files.archive(f)
            log_files.prune_age(directory, today=day, retention_days=lim.retention_days.value,
                                keep=target)  # fmt: skip
            log_files.make_room(directory, max_bytes=max_bytes, need=file_bytes,
                                keep={target} if target else set())  # fmt: skip
            if open_target and target is not None:
                path = log_files.active_path(directory, *target)
                fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                self._close_fd()
                self._open = (os.getpid(), fd, target, path)
        self._check_free()

    # -- the low-disk guard ------------------------------------------------------------

    def _free(self) -> int | None:
        probe = self._disk_usage or log_files.disk_usage
        path = self._directory if self._directory.exists() else self._directory.parent
        try:
            return int(probe(path).free)
        except OSError:
            return None

    def _check_free(self) -> None:
        free = self._free()
        if free is None:
            return
        floor = self._limits.min_free_bytes.value
        if not self._engaged and free < floor:
            self._engaged = True
            self._engaged_events = 0
            self._dropped = 0
            if self._claim():
                self._pass += 1
                self._pending.append(("engaged", {
                    "check": FINDING_CHECK,
                    "reason": f"bus log paused: {log_limits.human(free)} free, below "
                              f"{log_limits.human(floor)}",
                    "detail": f"the node's bus log stopped writing because the filesystem of "
                              f"{self._directory} has {log_limits.human(free)} free; events still "
                              f"publish; it resumes when space returns",
                    "status": "warning",
                    "free_bytes": free,
                    "min_free_bytes": floor,
                }))  # fmt: skip
        elif self._engaged and free >= floor + floor // 10:
            self._engaged = False
            dropped, self._dropped = self._dropped, 0
            if self._release():
                self._pass += 1
                self._pending.append(("resolved", {
                    "check": FINDING_CHECK,
                    "reason": f"bus log resumed: {log_limits.human(free)} free; {dropped} event(s) "
                              f"were not logged here meanwhile",
                    "status": "resolved",
                    "free_bytes": free,
                    "min_free_bytes": floor,
                    "dropped": dropped,
                }))  # fmt: skip

    def _claim(self) -> bool:
        """Create the node's guard marker; only the process that creates it raises the finding."""
        try:
            self._ensure_directory()
            os.close(os.open(str(self._directory / log_files.GUARD_MARKER),
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))  # fmt: skip
            return True
        except FileExistsError:
            return False
        except OSError:
            return True

    def _release(self) -> bool:
        try:
            (self._directory / log_files.GUARD_MARKER).unlink()
            return True
        except FileNotFoundError:
            return False
        except OSError:
            return True

    def _warn(self, exc: BaseException) -> None:
        if not self._warned:
            self._warned = True
            log.warning("bus log: cannot write to %s: %s", self._directory, exc)


def durable_bus(state_dir: Path | None = None, **bus_kwargs: Any) -> EventBus:
    """An :class:`EventBus` that appends to the node's bus log under ``state_dir``; the guard's
    finding is published on it (``keel.escalation`` / ``keel.resolved``, source ``bus.log``)."""
    transport = DailyLogTransport(log_dir(state_dir))
    bus = EventBus(transport=transport, **bus_kwargs)

    def raise_finding(kind: str, payload: dict[str, Any]) -> None:
        subject = FINDING_SUBJECT if kind == "engaged" else RESOLVED_SUBJECT
        bus.publish(subject, payload, source="bus.log")

    transport.on_finding = raise_finding
    return bus


def default_bus() -> EventBus:
    """The process-default bus: durable unless ``AXIOM_BUS_LOG`` switches it off, or the state
    dir cannot be resolved (then in memory, as before)."""
    if not enabled():
        return EventBus()
    try:
        return durable_bus()
    except Exception as exc:  # noqa: BLE001 - a bus without a log still delivers
        log.warning("bus log: no durable log for the default bus: %s", exc)
        return EventBus()


def status(
    state_dir: Path | None = None,
    *,
    directory: Path | None = None,
    disk_usage: Callable[[Any], Any] | None = None,
    environ: Any = None,
    settings: Any = None,
) -> dict[str, Any]:
    """The bus log as it stands: effective limits and where each came from, the use against the
    cap, the files, the oldest event kept, what was pruned, and the low-disk guard. Reads only."""
    d = Path(directory) if directory is not None else log_dir(state_dir)
    lim = log_limits.resolve(d, environ=environ, disk_usage=disk_usage, settings=settings)
    files = log_files.scan(d)
    total = log_files.dir_bytes(d) if d.is_dir() else 0
    archives = [f for f in files if f.archived]
    pruned = log_files.scan_pruned(d)
    free = lim.filesystem_free
    floor = lim.min_free_bytes.value
    max_bytes = lim.max_bytes.value
    return {
        **lim.to_dict(),
        "enabled": enabled(),
        "directory": str(d),
        "usage": {
            "total_bytes": total,
            "max_bytes": max_bytes,
            "percent": round(100.0 * total / max_bytes, 1) if max_bytes else None,
            "files": len(files),
            "archives": len(archives),
            "archive_bytes": sum(f.size for f in archives),
            "active_bytes": sum(f.size for f in files if not f.archived),
        },
        "files": [f.to_dict() for f in files],
        "oldest_event": log_files.first_timestamp(files[0]) if files else None,
        "pruned": {
            "files": len(pruned),
            "lines": sum(lines for lines, _ in pruned.values() if lines is not None),
        },
        "guard": {
            "engaged": free is not None and free < floor,
            "free_bytes": free,
            "min_free_bytes": floor,
            "marker": (d / log_files.GUARD_MARKER).exists(),
        },
    }


__all__ = [
    "BUS_LOG_ENV",
    "FINDING_CHECK",
    "FINDING_SUBJECT",
    "FOR_KEYS",
    "KEPT_KEYS",
    "LOG_DIRNAME",
    "RESOLVED_SUBJECT",
    "WITHHELD_CLASSIFICATIONS",
    "DailyLogTransport",
    "default_bus",
    "durable_bus",
    "enabled",
    "encode_line",
    "log_dir",
    "project_payload",
    "record_for",
    "status",
]
