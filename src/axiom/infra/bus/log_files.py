# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The bus log's files on disk: names, archives, pruning and reading, with no clock and no timer.

Layout of ``<state dir>/bus``:

- ``events-<YYYYMMDD>-<n>.jsonl``: a file being written (``n`` counts from 1 within the UTC day).
  At most one is current; every process appends to it.
- ``events-<YYYYMMDD>-<n>-<lines>-<bytes>.jsonl.gz``: a finished file, gzipped. Its name carries
  its line count and uncompressed size, so a reader can count what it would lose.
- ``pruned/events-<YYYYMMDD>-<n>-<lines>-<bytes>.pruned``: an empty marker for a file the caps or
  the age removed, so the journal can record what it never read (a gap, with counts).
- ``.lock``: the directory lock; ``guard-engaged``: the low-disk guard's one-per-node marker;
  ``.tmp-*``: a gzip being written (only ever while the directory lock is held).

A file's order is ``(day, n)``. Every decision here (which file is current, which goes first)
is made from that order and the sizes on disk, under the directory lock, so the same files and
limits always give the same result.
"""

from __future__ import annotations

import contextlib
import gzip
import os
import re
import shutil
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Final

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows: no advisory locks
    fcntl = None  # type: ignore[assignment]

#: The filesystem probe; a module attribute so a test can give a fake filesystem.
disk_usage: Callable[[Any], Any] = shutil.disk_usage

PRUNED_DIRNAME: Final[str] = "pruned"
LOCK_NAME: Final[str] = ".lock"
GUARD_MARKER: Final[str] = "guard-engaged"
#: How many prune markers are kept at most (newest first); each is an empty file.
MARKERS_KEPT: Final[int] = 1024

_LOG = re.compile(r"^events-(\d{8})-(\d+)(?:-(\d+)-(\d+))?\.jsonl(\.gz)?$")
_MARKER = re.compile(r"^events-(\d{8})-(\d+)-(\d+|x)-(\d+|x)\.pruned$")
_STEM = re.compile(r"^events-(\d{8})-(\d+)$")
_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class LogFile:
    path: Path
    day: date
    n: int
    archived: bool
    size: int
    lines: int | None = None
    raw_bytes: int | None = None

    @property
    def key(self) -> tuple[date, int]:
        return (self.day, self.n)

    @property
    def stem(self) -> str:
        return stem_of(self.day, self.n)

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.path.name, "file": self.stem, "day": self.day.isoformat(),
                "archived": self.archived, "bytes": self.size, "lines": self.lines,
                "raw_bytes": self.raw_bytes}  # fmt: skip


def stem_of(day: date, n: int) -> str:
    return f"events-{day:%Y%m%d}-{n}"


def key_of(stem: str) -> tuple[date, int]:
    match = _STEM.match(stem)
    if not match:
        raise ValueError(f"not a bus log file: {stem!r}")
    return datetime.strptime(match.group(1), "%Y%m%d").date(), int(match.group(2))


def active_path(directory: Path, day: date, n: int) -> Path:
    return Path(directory) / f"{stem_of(day, n)}.jsonl"


def scan(directory: Path) -> list[LogFile]:
    """The log files in ``directory`` in ``(day, n)`` order, an active file before its archive."""
    directory = Path(directory)
    out: list[LogFile] = []
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return []
    for entry in entries:
        match = _LOG.match(entry.name)
        if not match:
            continue
        try:
            day = datetime.strptime(match.group(1), "%Y%m%d").date()
            size = entry.stat().st_size
        except (ValueError, OSError):
            continue
        archived = bool(match.group(5))
        out.append(LogFile(
            path=Path(entry.path), day=day, n=int(match.group(2)), archived=archived, size=size,
            lines=int(match.group(3)) if match.group(3) else None,
            raw_bytes=int(match.group(4)) if match.group(4) else (None if archived else size),
        ))  # fmt: skip
    out.sort(key=lambda f: (f.key, f.archived))
    return out


def scan_pruned(directory: Path) -> dict[str, tuple[int | None, int | None]]:
    """``{stem: (lines, bytes)}`` for every file the caps or the age removed (``None``: unknown)."""
    out: dict[str, tuple[int | None, int | None]] = {}
    try:
        entries = list(os.scandir(Path(directory) / PRUNED_DIRNAME))
    except OSError:
        return out
    for entry in entries:
        match = _MARKER.match(entry.name)
        if not match:
            continue
        lines = None if match.group(3) == "x" else int(match.group(3))
        size = None if match.group(4) == "x" else int(match.group(4))
        out[f"events-{match.group(1)}-{match.group(2)}"] = (lines, size)
    return out


def dir_bytes(directory: Path) -> int:
    """Every byte in ``directory`` and below: the number the total cap bounds."""
    total = 0
    for root, _dirs, files in os.walk(directory):
        for name in files:
            try:
                total += os.stat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


def open_lines(f: LogFile):
    """A binary file object over ``f``'s uncompressed lines."""
    return gzip.open(f.path, "rb") if f.archived else open(f.path, "rb")  # noqa: SIM115


def iter_lines(f: LogFile, offset: int) -> Iterator[bytes]:
    """Whole lines of ``f`` from uncompressed byte ``offset``; a last line without its newline
    (a writer mid-line) is not yielded."""
    with open_lines(f) as fh:
        if offset:
            fh.seek(offset)
        while True:
            line = fh.readline()
            if not line.endswith(b"\n"):
                return
            yield line


def first_timestamp(f: LogFile) -> str | None:
    import json

    try:
        for line in iter_lines(f, 0):
            stamp = json.loads(line).get("timestamp")
            return stamp if isinstance(stamp, str) else None
    except (OSError, ValueError, EOFError):
        return None
    return None


# -- locks ---------------------------------------------------------------------------------


def lock(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX)


def unlock(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def directory_lock(directory: Path) -> Iterator[None]:
    fd = os.open(str(Path(directory) / LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        lock(fd)
        yield
    finally:
        os.close(fd)


# -- archive and prune (call with the directory lock held) ---------------------------------


def gzip_margin(size: int) -> int:
    """An upper bound on how much larger than its input a gzip can be (stored blocks + header)."""
    return size // 1000 + 1024


def clear_scraps(directory: Path) -> list[Path]:
    """Remove ``.tmp-*`` files. Under the directory lock every one is a dead process's."""
    removed = []
    for path in Path(directory).glob(".tmp-*"):
        with contextlib.suppress(OSError):
            path.unlink()
            removed.append(path)
    return removed


def archive(f: LogFile) -> LogFile | None:
    """Gzip an active file into its archive and remove it, holding its lock so no process
    appends meanwhile. Returns the archive, or ``None`` when the file was already gone."""
    try:
        fd = os.open(str(f.path), os.O_RDONLY)
    except FileNotFoundError:
        return None
    try:
        lock(fd)
        if os.fstat(fd).st_nlink == 0:
            return None
        tmp = f.path.parent / f".tmp-{f.stem}-{os.getpid()}.gz"
        lines = size = 0
        out_fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(out_fd, "wb") as raw, gzip.GzipFile(
            filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=6
        ) as gz:
            os.lseek(fd, 0, os.SEEK_SET)
            while chunk := os.read(fd, _CHUNK):
                lines += chunk.count(b"\n")
                size += len(chunk)
                gz.write(chunk)
        final = f.path.parent / f"{f.stem}-{lines}-{size}.jsonl.gz"
        os.replace(tmp, final)
        os.unlink(f.path)
        return LogFile(final, f.day, f.n, True, final.stat().st_size, lines, size)
    finally:
        os.close(fd)


def remove(f: LogFile, *, reason: str) -> None:
    """Delete a file, leaving an empty marker with its line count and size for the reader."""
    lines, raw = f.lines, f.raw_bytes
    if not f.archived:
        try:
            fd = os.open(str(f.path), os.O_RDONLY)
        except FileNotFoundError:
            return
        try:
            lock(fd)
            lines = raw = 0
            while chunk := os.read(fd, _CHUNK):
                lines += chunk.count(b"\n")
                raw += len(chunk)
            _mark(f, lines, raw)
            with contextlib.suppress(FileNotFoundError):
                os.unlink(f.path)
        finally:
            os.close(fd)
        return
    _mark(f, lines, raw)
    with contextlib.suppress(FileNotFoundError):
        f.path.unlink()


def _mark(f: LogFile, lines: int | None, raw: int | None) -> None:
    directory = f.path.parent / PRUNED_DIRNAME
    directory.mkdir(mode=0o700, exist_ok=True)
    name = f"{f.stem}-{'x' if lines is None else lines}-{'x' if raw is None else raw}.pruned"
    with contextlib.suppress(OSError):
        os.close(os.open(str(directory / name), os.O_WRONLY | os.O_CREAT, 0o600))


def prune_age(directory: Path, *, today: date, retention_days: int, keep: tuple | None = None) -> list[LogFile]:
    """Remove every file of a day older than ``retention_days`` before ``today`` (never ``keep``),
    and markers a day past that."""
    cutoff = today - timedelta(days=retention_days)
    removed = []
    for f in scan(directory):
        if f.day < cutoff and f.key != keep:
            remove(f, reason="age")
            removed.append(f)
    markers = sorted(
        (key_of(stem), stem) for stem in scan_pruned(directory)
    )
    marker_dir = Path(directory) / PRUNED_DIRNAME
    stale = [stem for k, stem in markers if k[0] < cutoff - timedelta(days=1)]
    stale += [stem for _, stem in markers[: max(0, len(markers) - MARKERS_KEPT)]]
    for stem in set(stale):
        for path in marker_dir.glob(f"{stem}-*.pruned"):
            with contextlib.suppress(OSError):
                path.unlink()
    return removed


def make_room(directory: Path, *, max_bytes: int, need: int, keep: set[tuple]) -> list[LogFile]:
    """Remove files oldest first, never one in ``keep``, until what is on disk (less the files in
    ``keep``) plus ``need`` fits in ``max_bytes``. Returns what it removed."""
    removed = []
    while True:
        files = scan(directory)
        held = sum(f.size for f in files if f.key in keep)
        if dir_bytes(directory) - held + need <= max_bytes:
            return removed
        victims = [f for f in files if f.key not in keep]
        if not victims:
            return removed
        remove(victims[0], reason="cap")
        removed.append(victims[0])


__all__ = [
    "GUARD_MARKER",
    "LOCK_NAME",
    "LogFile",
    "MARKERS_KEPT",
    "PRUNED_DIRNAME",
    "active_path",
    "archive",
    "clear_scraps",
    "dir_bytes",
    "directory_lock",
    "first_timestamp",
    "gzip_margin",
    "iter_lines",
    "key_of",
    "lock",
    "make_room",
    "open_lines",
    "prune_age",
    "remove",
    "scan",
    "scan_pruned",
    "stem_of",
    "unlock",
]
