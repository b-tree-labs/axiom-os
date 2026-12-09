# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""KEEL finishes what a finished development lane leaves behind: the claim, then the database.

:mod:`.lane_reclaim` says which lanes are finished (the checkout is gone, or the branch
has landed) and proposes; this acts on it, at the tidiness level the person chose
(:mod:`.tidiness`):

- ``cautious`` acts on nothing. ``axi hygiene reclaim`` still lists the proposals.
- ``balanced`` and ``tidy`` release every finished lane that nothing blocks. Releasing is
  reversible: a released lane is claimed again in a second.
- Once the level's grace period has passed since the release, the lane's database is
  dumped, the dump is checked to hold every table the database has, and only then is the
  database dropped. A dump that does not check out means no drop.

What is never dropped, at any level:

- a database the lane registry does not attribute to a released lane (its own record,
  written by :meth:`Registry.release`): nothing is matched by name or guessed;
- the platform's own database and the server's own (``postgres``, the templates);
- a database a current lane claims, or one anything is connected to;
- anything whose released checkout is still imported by a virtualenv (the F2 floor).

Every act is recorded, one JSON line each, in ``lane-reclaims.jsonl`` under the state
directory, and a run that did something says so in one plain sentence; a run that did
nothing says nothing.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from . import lane_reclaim

ARCHIVE_DIR = "lane-database-archives"
RECORD = "lane-reclaims.jsonl"
_SERVER_DATABASES = frozenset({"postgres", "template0", "template1"})
_DAY = 86400.0


class LaneDatabases(Protocol):
    def exists(self, name: str) -> bool: ...
    def connections(self, name: str) -> int: ...
    def tables(self, name: str) -> set[str]: ...
    def dump(self, name: str, path: Path) -> None: ...
    def listed_tables(self, path: Path) -> set[str] | None: ...
    def drop(self, name: str) -> None: ...


@dataclass
class Outcome:
    released: list[str] = field(default_factory=list)
    dropped: list[dict[str, str]] = field(default_factory=list)
    #: Plain reasons something was left alone this run.
    held: list[str] = field(default_factory=list)
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"released": self.released, "dropped": self.dropped, "held": self.held, "summary": self.summary}


def tables_in_listing(listing: str) -> set[str]:
    """``schema.table`` for every TABLE entry a ``pg_restore --list`` prints."""
    out: set[str] = set()
    for line in listing.splitlines():
        if line.startswith(";") or "; " not in line:
            continue
        parts = line.split("; ", 1)[1].split()
        # "<oid> <oid> TABLE <schema> <name> <owner>" (TABLE DATA has an extra word).
        if len(parts) >= 5 and parts[2] == "TABLE" and parts[3] != "DATA":
            out.add(f"{parts[3]}.{parts[4]}")
    return out


def _record(state_dir: Path, entry: dict[str, Any]) -> None:
    with (state_dir / RECORD).open("a") as f:
        f.write(json.dumps(entry, sort_keys=True) + "\n")


#: The zone workdays are counted in: the machine's own, where the person works.
_LOCAL_ZONE = None


def _after_workdays(released_at: float, workdays: int) -> float:
    """The moment ``workdays`` workdays (Monday to Friday) after ``released_at``, same hour.

    A weekend does not count toward the grace period, so a lane released on a Friday
    keeps its database through the weekend and the next workdays.
    """
    from datetime import datetime, timedelta

    at = datetime.fromtimestamp(released_at, _LOCAL_ZONE) if _LOCAL_ZONE else datetime.fromtimestamp(released_at).astimezone()
    counted = 0
    while counted < workdays:
        at += timedelta(days=1)
        if at.weekday() < 5:
            counted += 1
    return at.timestamp()


def _prune_archives(archive: Path, retention_days: float, now: float) -> None:
    if not archive.is_dir():
        return
    cutoff = now - retention_days * _DAY
    for dump in archive.glob("*.dump"):
        try:
            if dump.stat().st_mtime < cutoff:
                dump.unlink()
        except OSError:
            continue


def _bound(root: str, workspace: Path, venvs: list[Path] | None) -> bool:
    if not root or not Path(root).exists():
        return False
    from .worktrees import default_venvs, editable_bindings

    return bool(editable_bindings(Path(root), venvs if venvs is not None else default_venvs(workspace)))


def tidy_lanes(
    *,
    registry,
    tidiness,
    state_dir: Path,
    workspace: Path,
    branch_landed=None,
    db: LaneDatabases | None,
    protected_databases: set[str],
    now: float | None = None,
    venvs: list[Path] | None = None,
) -> Outcome:
    """Release finished lanes, then archive and drop their databases once past grace."""
    out = Outcome()
    if not tidiness.release_finished_lanes:
        return out
    now = time.time() if now is None else now
    state_dir = Path(state_dir)
    archive = state_dir / ARCHIVE_DIR

    lanes = registry.all()
    for item in lane_reclaim.assess(lanes, workspace=workspace, venvs=venvs, branch_landed=branch_landed):
        if not item.actionable:
            continue
        if registry.release(item.lane, now=now) is not None:
            out.released.append(item.lane)
            _record(state_dir, {"act": "released", "lane": item.lane, "why": item.why, "at": now})

    workdays = int(tidiness.lane_database_grace_workdays)
    claimed = {lane.database for lane in registry.all().values() if getattr(lane, "database", "")}
    protected = set(protected_databases) | _SERVER_DATABASES
    for name, entry in sorted(registry.released().items()):
        database = str(entry.get("database") or "")
        if not database or now < _after_workdays(float(entry.get("released_at") or now), workdays):
            continue
        from axiom.extensions.builtins.lane import naming

        if database in protected or not naming.is_database_name(database):
            out.held.append(f"{database}: protected or not a lane's database name; left alone")
            continue
        if database in claimed:
            out.held.append(f"{database}: a current lane claims it; left alone")
            continue
        if _bound(str(entry.get("root") or ""), workspace, venvs):
            out.held.append(f"{database}: its checkout is still imported by a virtualenv; left alone")
            continue
        if db is None:
            out.held.append(f"{database}: no local database server is running, so nothing was dropped")
            continue
        try:
            if not db.exists(database):
                registry.forget_released(name)
                continue
            if db.connections(database):
                out.held.append(f"{database}: has open connections; left alone")
                continue
            tables = db.tables(database)
            archive.mkdir(parents=True, exist_ok=True)
            stamp = datetime.fromtimestamp(now, UTC).strftime("%Y%m%dT%H%M%SZ")
            dump = archive / f"{database}-{stamp}.dump"
            db.dump(database, dump)
            listed = db.listed_tables(dump)
            if listed is None or not tables <= listed:
                dump.unlink(missing_ok=True)
                out.held.append(f"{database}: its archive did not verify (tables missing from the dump); not dropped")
                continue
            os.utime(dump, (now, now))  # its age is measured on the run's clock, like the grace period
            _record(state_dir, {"act": "archived", "lane": name, "database": database, "archive": str(dump), "at": now})
            db.drop(database)
        except Exception as exc:  # noqa: BLE001 - one database's trouble never stops the others
            out.held.append(f"{database}: {type(exc).__name__}: {exc}; not dropped")
            continue
        registry.forget_released(name)
        out.dropped.append({"lane": name, "database": database, "archive": str(dump)})
        _record(state_dir, {"act": "dropped", "lane": name, "database": database, "at": now})

    _prune_archives(archive, tidiness.archive_retention_days, now)

    if out.released or out.dropped:
        lanes_touched = set(out.released) | {d["lane"] for d in out.dropped}
        n = len(lanes_touched)
        one = n == 1
        acts = []
        if out.released:
            acts.append("released it" if one else "released them")
        if out.dropped:
            acts.append(
                f"archived then removed {'its database' if one else 'their databases'} (copies kept in "
                f"{archive} for {tidiness.archive_retention_days:g} days)"
            )
        out.summary = (
            f"Axiom tidied {n} finished development lane{'' if one else 's'}: " + " and ".join(acts) + "."
        )
    return out


# ---- the real database runner --------------------------------------------------------


class PostgresLaneDatabases:
    """Lane databases on the local dev server, through its admin connection.

    Dumps use ``pg_dump``/``pg_restore`` from PATH when present, else the same tools inside
    the dev server's container, so a machine without client tools still archives first.
    """

    def __init__(self, server_url: str, *, container: str = "", container_user: str = "postgres"):
        from sqlalchemy.engine import make_url

        self._url = make_url(server_url)
        self._container = container
        self._user = container_user

    def _admin(self):
        from sqlalchemy import create_engine

        return create_engine(self._url.set(database="postgres"), isolation_level="AUTOCOMMIT")

    def _scalar(self, sql: str, **params):
        from sqlalchemy import text

        eng = self._admin()
        try:
            with eng.connect() as c:
                return c.execute(text(sql), params).scalar()
        finally:
            eng.dispose()

    def exists(self, name: str) -> bool:
        return bool(self._scalar("SELECT 1 FROM pg_database WHERE datname = :n", n=name))

    def connections(self, name: str) -> int:
        return int(self._scalar(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = :n AND pid <> pg_backend_pid()", n=name) or 0)

    def tables(self, name: str) -> set[str]:
        from sqlalchemy import create_engine, text

        eng = create_engine(self._url.set(database=name))
        try:
            with eng.connect() as c:
                rows = c.execute(text(
                    "SELECT table_schema, table_name FROM information_schema.tables "
                    "WHERE table_type = 'BASE TABLE' AND table_schema NOT IN ('pg_catalog', 'information_schema')"
                ))
                return {f"{s}.{t}" for s, t in rows}
        finally:
            eng.dispose()

    def _tool(self, tool: str) -> list[str] | None:
        if shutil.which(tool):
            return [tool]
        if self._container and shutil.which("docker"):
            return ["docker", "exec", "-i", self._container, tool]
        return None

    def dump(self, name: str, path: Path) -> None:
        tool = self._tool("pg_dump")
        if tool is None:
            raise RuntimeError("no pg_dump on this machine or in the database server's container")
        if tool[0] == "pg_dump":
            dsn = self._url.set(database=name).render_as_string(hide_password=False)
            args = [*tool, "-Fc", "-d", dsn]
        else:
            args = [*tool, "-U", self._user, "-Fc", name]
        with path.open("wb") as f:
            subprocess.run(args, stdout=f, stderr=subprocess.PIPE, check=True, timeout=3600)

    def listed_tables(self, path: Path) -> set[str] | None:
        tool = self._tool("pg_restore")
        if tool is None:
            return None
        with path.open("rb") as f:
            r = subprocess.run([*tool, "--list"], stdin=f, capture_output=True, timeout=600)
        if r.returncode != 0:
            return None
        return tables_in_listing(r.stdout.decode("utf-8", "replace"))

    def drop(self, name: str) -> None:
        from axiom.extensions.builtins.lane import naming

        if not naming.is_database_name(name):  # a name that could carry SQL is never interpolated
            raise ValueError(f"refusing an unsafe database name: {name!r}")
        self._scalar(f'DROP DATABASE IF EXISTS "{name}"')  # nosemgrep: avoid-sqlalchemy-text -- name checked above


# ---- KEEL's heartbeat ----------------------------------------------------------------


def _workspace() -> Path:
    """Where the checkouts and their virtualenvs live: named, else beside this install's checkout."""
    root = os.getenv("AXI_WORKSPACE_ROOT")
    if root:
        return Path(root).expanduser()
    import axiom

    return Path(axiom.__file__).resolve().parents[3]


def _protected() -> set[str]:
    try:
        from sqlalchemy.engine import make_url

        from axiom.infra.db import platform_db_url

        return {make_url(platform_db_url()).database or ""} - {""}
    except Exception:  # noqa: BLE001
        return set()


def _local_server(state_dir: Path, registry) -> LaneDatabases | None:
    """The local dev server lanes live on, read-only: never started here."""
    try:
        from axiom.extensions.builtins.dev import server
        from axiom.extensions.builtins.secrets.foreign.store import ForeignCredentialStore

        vault = ForeignCredentialStore(Path(state_dir))
        if server.state() != "running" or not vault.exists(server.SECRET):
            return None
        return PostgresLaneDatabases(
            server.url(vault, server.reserved_port(registry)), container=server.NAME, container_user=server.USER
        )
    except Exception:  # noqa: BLE001 - no server means nothing is dropped
        return None


def run_on_heartbeat(ctx=None) -> Outcome:
    from axiom.extensions.builtins.lane.registry import Registry
    from axiom.extensions.builtins.lane.skills import lanes_path
    from axiom.infra.paths import get_user_state_dir

    from . import tidiness
    from .skills.reclaim import _landed_probe

    state_dir = Path(getattr(ctx, "state_dir", None) or get_user_state_dir())
    registry = Registry(lanes_path())
    level = tidiness.current()
    if not level.release_finished_lanes:
        return Outcome()
    return tidy_lanes(
        registry=registry,
        tidiness=level,
        state_dir=state_dir,
        workspace=_workspace(),
        branch_landed=_landed_probe(registry.all()),
        db=_local_server(state_dir, registry),
        protected_databases=_protected(),
    )


__all__ = ["ARCHIVE_DIR", "RECORD", "LaneDatabases", "Outcome", "PostgresLaneDatabases",
           "run_on_heartbeat", "tables_in_listing", "tidy_lanes"]
