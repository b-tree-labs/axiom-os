# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""What a kind keeps on disk about each instrument, under ``<state>/<kind>/`` (ADR-275 D8).

* ``claims/<name>.claim``: who holds an instrument (``axiom.infra.pending_claim``). Two
  copies of a capture service never both hold one.
* ``started/<name>``: an instrument is to be captured. ``start`` sets it and ``stop``
  clears it, so a copy brought up during a switch knows what to take over, and a copy
  waiting for a claim knows when to give up.
* ``verify/<name>.json``: the last verify, which decides whether an instrument is active.
* ``live/<name>.json``: the holder's session and counters, which ``status`` reads from
  another process; ``standby/<name>.<copy>.json``: a copy waiting its turn.
* ``logs/<name>.log``: what a capture process printed.
* ``reload/<name>``: ``connector reload`` asking the holder to apply the instrument's
  trigger attachments; the holder answers in its live snapshot.
* ``episodes/<name>.json``: the episodes a trigger has open on the instrument, so the
  next holder can close what a crashed one left open.

No credential is ever written here.

Every one of those paths is built from the instrument's name, and the name comes from
outside (a command line, an agent's call). So each path is built through
:func:`checked_name`, which refuses a name that is not one: a name with ``..`` or ``/``
in it never becomes a path, in any verb of any kind.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from axiom.infra import pending_claim, process_registry
from axiom.infra.state import atomic_write

#: A claim not touched for this long is stale even if its owner is alive (wedged).
CLAIM_STALE_S = 30.0

#: What an instrument's name is: what every kind's ``add`` accepts for a connector file.
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


class InvalidInstrumentName(ValueError):
    """Not an instrument's name, so no path is built from it."""

    def __init__(self, name: object) -> None:
        super().__init__(
            f"{name!r} is not an instrument name. Fix: use the name it was declared with "
            "(lowercase letters, digits, - and _, starting with a letter or digit, at most "
            "64 characters)"
        )
        self.name = name


def checked_name(name: object) -> str:
    """``name`` if it is an instrument's name; raises :class:`InvalidInstrumentName` if not.

    ``fullmatch``, so a trailing newline does not pass.
    """
    if not isinstance(name, str) or NAME.fullmatch(name) is None:
        raise InvalidInstrumentName(name)
    return name


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def unlink(path: Path) -> bool:
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False


def unlink_with_lock(path: Path) -> None:
    """A record and the lock file ``atomic_write`` keeps beside it."""
    unlink(path)
    unlink(path.with_suffix(path.suffix + ".lock"))


@dataclass(frozen=True)
class VerifyRecord:
    """The last verify of an instrument: what it showed (``report``, the kind's), or why it failed."""

    ok: bool
    at: str
    report: dict[str, Any] | None = None
    error: str | None = None
    code: str | None = None
    fix: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VerifyRecord:
        return cls(
            ok=bool(data.get("ok")),
            at=str(data.get("at") or ""),
            report=data.get("report"),
            error=data.get("error"),
            code=data.get("code"),
            fix=data.get("fix"),
        )


class InstrumentState:
    """One kind's files about its instruments, under ``<state>/<kind>/``."""

    def __init__(self, kind: str) -> None:
        self.kind = kind

    def root(self, state_dir: Path) -> Path:
        return Path(state_dir) / self.kind

    # ---- claims ----------------------------------------------------------------

    def claim_item(self, name: str, state_dir: Path) -> Path:
        """The item an instrument's claim is taken on (the claim file sits beside it)."""
        return self.root(state_dir) / "claims" / checked_name(name)

    def claim_path(self, name: str, state_dir: Path) -> Path:
        return pending_claim.claim_path(self.claim_item(name, state_dir))

    def claim_holder(
        self, name: str, state_dir: Path, *, stale_after_s: float = CLAIM_STALE_S
    ) -> dict[str, Any] | None:
        """``{pid, started_at, token, alive}`` for whoever holds the claim, or ``None``."""
        path = self.claim_path(name, state_dir)
        if not path.exists():
            return None
        data = read_json(path) or {}
        alive = not pending_claim.is_stale(
            self.claim_item(name, state_dir), stale_after_s=stale_after_s
        )
        return {
            "pid": data.get("pid"),
            "started_at": data.get("started_at"),
            "token": data.get("token"),
            "alive": alive,
        }

    def release_claim(
        self, name: str, state_dir: Path, *, stale_after_s: float = CLAIM_STALE_S
    ) -> bool:
        """Remove a claim whose owner has gone. A live owner's claim is left alone."""
        holder = self.claim_holder(name, state_dir, stale_after_s=stale_after_s)
        if holder is None or holder["alive"]:
            return False
        return unlink(self.claim_path(name, state_dir))

    # ---- started marks -----------------------------------------------------------

    def started_marker(self, name: str, state_dir: Path) -> Path:
        return self.root(state_dir) / "started" / checked_name(name)

    def mark_started(self, name: str, state_dir: Path) -> None:
        path = self.started_marker(name, state_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{time.time()}\n", encoding="utf-8")

    def clear_started(self, name: str, state_dir: Path) -> bool:
        return unlink(self.started_marker(name, state_dir))

    def is_started(self, name: str, state_dir: Path) -> bool:
        return self.started_marker(name, state_dir).exists()

    def started_names(self, state_dir: Path) -> list[str]:
        folder = self.root(state_dir) / "started"
        try:
            return sorted(
                p.name for p in folder.iterdir() if p.is_file() and not p.name.startswith(".")
            )
        except OSError:
            return []

    # ---- verify records ------------------------------------------------------------

    def verify_record_path(self, name: str, state_dir: Path) -> Path:
        return self.root(state_dir) / "verify" / f"{checked_name(name)}.json"

    def write_verify_record(self, name: str, record: VerifyRecord, state_dir: Path) -> None:
        atomic_write(self.verify_record_path(name, state_dir), record.as_dict())

    def read_verify_record(self, name: str, state_dir: Path) -> VerifyRecord | None:
        data = read_json(self.verify_record_path(name, state_dir))
        return VerifyRecord.from_dict(data) if data else None

    def clear_verify_record(self, name: str, state_dir: Path) -> None:
        unlink_with_lock(self.verify_record_path(name, state_dir))

    # ---- live snapshots -------------------------------------------------------------

    def live_path(self, name: str, state_dir: Path) -> Path:
        return self.root(state_dir) / "live" / f"{checked_name(name)}.json"

    def write_live(self, name: str, snapshot: dict[str, Any], state_dir: Path) -> None:
        atomic_write(self.live_path(name, state_dir), snapshot)

    def read_live(self, name: str, state_dir: Path) -> dict[str, Any] | None:
        return read_json(self.live_path(name, state_dir))

    def clear_live(self, name: str, state_dir: Path) -> None:
        unlink_with_lock(self.live_path(name, state_dir))

    def _standby_dir(self, state_dir: Path) -> Path:
        return self.root(state_dir) / "standby"

    def _standby_path(self, name: str, copy_id: str, state_dir: Path) -> Path:
        return self._standby_dir(state_dir) / f"{checked_name(name)}.{copy_id}.json"

    def write_standby(
        self, name: str, copy_id: str, snapshot: dict[str, Any], state_dir: Path
    ) -> None:
        atomic_write(self._standby_path(name, copy_id, state_dir), snapshot)

    def clear_standby(self, name: str, copy_id: str, state_dir: Path) -> None:
        path = self._standby_path(name, copy_id, state_dir)
        unlink(path)
        with contextlib.suppress(OSError):
            path.with_suffix(".json.lock").unlink()

    def read_standby(self, name: str, state_dir: Path) -> list[dict[str, Any]]:
        """The copies waiting for ``name``'s claim, sorted by copy id. A copy whose process is
        gone is not one."""
        out = []
        for path in sorted(self._standby_dir(state_dir).glob(f"{checked_name(name)}.*.json")):
            data = read_json(path)
            if not data:
                continue
            pid = data.get("pid")
            if isinstance(pid, int) and process_registry.probe(pid) is None:
                continue
            out.append(data)
        return sorted(out, key=lambda d: str(d.get("copy_id")))

    # ---- reload requests ----------------------------------------------------------

    def reload_request_path(self, name: str, state_dir: Path) -> Path:
        return self.root(state_dir) / "reload" / checked_name(name)

    def request_reload(self, name: str, state_dir: Path) -> str:
        """Ask the holder to apply ``name``'s attachments again. Returns the request's id."""
        request = uuid.uuid4().hex[:12]
        path = self.reload_request_path(name, state_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{request}.tmp")
        tmp.write_text(f"{request}\n", encoding="utf-8")
        os.replace(tmp, path)
        return request

    def read_reload_request(self, name: str, state_dir: Path) -> str | None:
        try:
            return (
                self.reload_request_path(name, state_dir).read_text(encoding="utf-8").strip()
                or None
            )
        except OSError:
            return None

    def clear_reload_request(self, name: str, state_dir: Path) -> None:
        unlink(self.reload_request_path(name, state_dir))

    # ---- open episodes ---------------------------------------------------------------

    def episodes_path(self, name: str, state_dir: Path) -> Path:
        return self.root(state_dir) / "episodes" / f"{checked_name(name)}.json"

    def read_open_episodes(self, name: str, state_dir: Path) -> dict[str, dict[str, Any]]:
        """The ``started`` row of every episode open on ``name``, by incident key."""
        data = read_json(self.episodes_path(name, state_dir)) or {}
        return {k: v for k, v in data.items() if isinstance(v, dict)}

    def write_open_episodes(
        self, name: str, episodes: dict[str, dict[str, Any]], state_dir: Path
    ) -> None:
        """Replace them; none removes the file (and its lock)."""
        path = self.episodes_path(name, state_dir)
        if episodes:
            atomic_write(path, episodes)
        else:
            unlink_with_lock(path)

    # ---- logs ---------------------------------------------------------------------------

    def log_path(self, name: str, state_dir: Path) -> Path:
        return self.root(state_dir) / "logs" / f"{checked_name(name)}.log"

    def clear_log(self, name: str, state_dir: Path) -> None:
        unlink(self.log_path(name, state_dir))


__all__ = [
    "CLAIM_STALE_S",
    "NAME",
    "InstrumentState",
    "InvalidInstrumentName",
    "VerifyRecord",
    "checked_name",
    "read_json",
    "unlink",
    "unlink_with_lock",
]
