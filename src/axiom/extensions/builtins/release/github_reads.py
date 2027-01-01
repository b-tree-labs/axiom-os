# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""GitHub reads for jobs nobody is waiting on: unchanged answers are free, and a reserve stays.

GitHub gives a signed-in person 5,000 REST calls an hour, shared by every program on every
machine that uses their token. A background job that spends the last of it stops the person.

* **Unchanged is free.** Each answer is kept with its ETag and asked for again with
  ``If-None-Match``. GitHub answers 304 without counting the call, and the kept answer is used.
* **A reserve.** Every answer says how many calls are left. Below ``reserve`` nothing more is
  read until the hour turns: ``ReserveReached``. The time is written down, so the next run,
  and other jobs that read through here, wait too.

Instances are callable with ``gh api`` arguments, as ``GhArtifacts`` hands them over. Only a
bare path (one GET, one page) is kept; GraphQL and downloads are passed through under the
same reserve. Interactive commands do not read through here: the reserve is kept for them.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from axiom.infra.state_integrity import atomic_write_bytes, atomic_write_text

#: Calls a background job leaves for the people and sessions on the same token.
RESERVE = 1500
#: A kept answer nobody asked for again in this long is removed.
KEEP_DAYS = 14

Run = Callable[[list[str]], tuple[int, bytes, bytes]]


class ReadFailed(RuntimeError):
    """GitHub did not answer, or refused."""


class ReserveReached(ReadFailed):
    """What is left of this hour's calls is kept for people."""


def _gh(args: list[str]) -> tuple[int, bytes, bytes]:
    try:
        done = subprocess.run(  # noqa: S603 - a fixed program, arguments built by callers here
            ["gh", "api", *args], capture_output=True, timeout=120, check=False, stdin=subprocess.DEVNULL
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReadFailed(f"gh api {args[-1] if args else ''}: {exc}") from exc
    return done.returncode, done.stdout, done.stderr or b""


def _split(raw: bytes) -> tuple[int, dict[str, str], bytes]:
    """Status, headers (lower case) and body of a ``gh api --include`` answer."""
    ends = [(raw.find(mark), len(mark)) for mark in (b"\r\n\r\n", b"\n\n") if mark in raw]
    at, size = min(ends) if ends else (len(raw), 0)
    lines = raw[:at].decode("latin-1").splitlines()
    parts = lines[0].split() if lines else []
    status = int(parts[1]) if len(parts) > 1 and parts[0].startswith("HTTP") and parts[1].isdigit() else 0
    if not status:
        return 0, {}, raw
    headers = {}
    for line in lines[1:]:
        name, found, value = line.partition(":")
        if found:
            headers[name.strip().lower()] = value.strip()
    return status, headers, raw[at + size:]


class GitHubReads:
    def __init__(
        self, state_dir: Path, *, reserve: int = RESERVE, run: Run | None = None, clock: Callable[[], float] = time.time
    ) -> None:
        self._dir = Path(state_dir) / "agents" / "rivet" / "github-reads"
        self._reserve = int(reserve)
        self._run = run or _gh
        self._clock = clock
        self._prune()

    def __call__(self, args: list[str]) -> bytes:
        self._check()
        kept = self._file(args[0]) if len(args) == 1 and not args[0].endswith("/zip") else None
        old = self._kept(kept)
        ask = ["--include", *args]
        if old:
            ask = ["--include", "-H", f"If-None-Match: {old[0]}", *args]
        code, out, err = self._run(ask)
        status, headers, body = _split(out)
        self._note(headers)
        if status == 304 and old and kept is not None:
            kept.touch()
            return old[1]
        if code != 0 or not 200 <= status < 300:
            detail = err.decode("utf-8", "replace").strip().splitlines()
            raise ReadFailed(f"gh api {args[-1]}: {detail[-1] if detail else status or code}")
        if kept is not None and headers.get("etag"):
            self._dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            atomic_write_bytes(kept, headers["etag"].encode("latin-1") + b"\n" + body, mode=0o600)
        return body

    # ---- kept answers

    def _file(self, path: str) -> Path:
        return self._dir / (hashlib.sha256(path.encode()).hexdigest()[:32] + ".answer")

    @staticmethod
    def _kept(path: Path | None) -> tuple[str, bytes] | None:
        try:
            tag, found, body = path.read_bytes().partition(b"\n") if path is not None else (b"", b"", b"")
        except OSError:
            return None
        return (tag.decode("latin-1"), body) if tag and found else None

    def _prune(self) -> None:
        floor = self._clock() - KEEP_DAYS * 86400
        for path in self._dir.glob("*.answer"):
            try:
                if path.stat().st_mtime < floor:
                    path.unlink()
            except OSError:
                continue

    # ---- the reserve

    @property
    def _pause(self) -> Path:
        return self._dir / "paused-until.json"

    def _check(self) -> None:
        try:
            until = float(json.loads(self._pause.read_text(encoding="utf-8"))["until"])
        except (OSError, ValueError, KeyError, TypeError):
            return
        if self._clock() < until:
            when = time.strftime("%H:%M UTC", time.gmtime(until))
            raise ReserveReached(f"fewer than {self._reserve} GitHub calls are left this hour, kept for people; reads go on at {when}")

    def _note(self, headers: dict[str, str]) -> None:
        """Pause when little is left. A small allowance (search, downloads) is not the shared one."""
        try:
            left, limit = int(headers["x-ratelimit-remaining"]), int(headers["x-ratelimit-limit"])
            reset = float(headers["x-ratelimit-reset"])
        except (KeyError, ValueError):
            return
        if limit > self._reserve and left < self._reserve and reset > self._clock():
            self._dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            atomic_write_text(self._pause, json.dumps({"until": reset}))


__all__ = ["RESERVE", "GitHubReads", "ReadFailed", "ReserveReached"]
