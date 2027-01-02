# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The kit's local medallion: the host's Postgres, on the provider's machine.

``kit-up`` starts Postgres in Docker, applies the platform's own silver and
gold DDL, and confines a tenant role to the tenant's rows with row-level
security. ``kit-try`` then runs the provider's gold SQL **as that role**, so
"it works locally" also means "it cannot see anyone else's rows", which is the
property promotion depends on.

``AXIOM_KIT_DSN`` points the kit at a Postgres you already run instead, for a
machine without Docker. The same DDL and the same role are applied there.
"""

from __future__ import annotations

from ..silver_names import bind as _silver_bind
import json
import os
import shutil
import subprocess
import time
from contextlib import contextmanager
from typing import Any

from ..silver_names import SILVER_READINGS
from .project import KitError, KitProject

IMAGE = "postgres:16"
PASSWORD = "kit-local-only"
#: A site that is never the tenant. ``kit-check`` writes one row under it, then
#: proves no tenant object can return it.
FOREIGN_SITE = "kit-isolation-probe"


def _state_file(project: KitProject):
    return project.state_dir / "medallion.json"


def _container(project: KitProject) -> str:
    """One container per kit folder: the tenant, plus a short hash of the folder.

    The tenant alone collided when two kits for one tenant ran at once (two
    checkouts, or two pytest-xdist workers), and the second `docker run` failed.
    """
    import hashlib

    folder = hashlib.sha256(str(project.root.resolve()).encode()).hexdigest()[:8]
    return f"axiom-kit-{project.role.removeprefix('kit_').replace('_', '-')}-{folder}"


def dsn(project: KitProject) -> str:
    """The DSN ``kit-up`` recorded, or ``AXIOM_KIT_DSN``. Raises when neither exists."""
    env = os.environ.get("AXIOM_KIT_DSN", "").strip()
    if env:
        return env
    path = _state_file(project)
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))["dsn"]
    raise KitError("no local medallion is running. Run `kit-up` first.")


def _published_port(name: str) -> int:
    """The host port Docker chose for the sandbox. Only Docker can choose it: a port
    free in this shell need not be free where Docker binds it, which under Docker
    Desktop on Windows is a different network stack."""
    first = _docker("port", name, "5432/tcp").stdout.strip().splitlines()[0]
    return int(first.rsplit(":", 1)[1])


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    if not shutil.which("docker"):
        raise KitError(
            "Docker is not on PATH. Install Docker Desktop, or set AXIOM_KIT_DSN to a "
            "Postgres 15+ you can create schemas and roles in."
        )
    try:
        return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)
    except subprocess.CalledProcessError as exc:
        raise KitError(_docker_refused(args[0], exc)) from exc


def _docker_refused(verb: str, exc: subprocess.CalledProcessError) -> str:
    """What Docker said, in its own words. The command line stays out of it: it
    carries the sandbox's password, and the reason is in stderr."""
    said = (exc.stderr or "").strip() or (
        "Docker gave no reason. `docker info` shows whether its daemon is running."
    )
    return (
        f"`docker {verb}` failed (exit status {exc.returncode}):\n{said}\n"
        "`docker pull " + IMAGE + "` shows whether the image can be fetched. To use a "
        "Postgres you already have instead of Docker, set AXIOM_KIT_DSN to a Postgres "
        "15+ you can create schemas and roles in."
    )


@contextmanager
def connect(dsn_: str, *, role: str | None = None):
    import psycopg

    conn = psycopg.connect(dsn_, autocommit=True)
    try:
        if role:
            conn.execute(_silver_bind(conn, f'SET ROLE "{role}"'))
        yield conn
    finally:
        conn.close()


def _wait(dsn_: str, timeout_s: float = 60.0) -> None:
    import psycopg

    deadline = time.monotonic() + timeout_s
    last = ""
    while time.monotonic() < deadline:
        try:
            with psycopg.connect(dsn_, connect_timeout=2) as conn:
                conn.execute(_silver_bind(conn, "SELECT 1"))
                return
        except Exception as exc:  # noqa: BLE001 — retried until the deadline
            last = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            time.sleep(1)
    raise KitError(
        f"the local medallion did not accept connections within {timeout_s:.0f}s: {last}"
    )


#: The mark ``kit-up`` leaves on a database it prepared. Its presence is the
#: only thing that lets a kit verb delete or rewrite rows there.
STAMP_SCHEMA = "axiom_kit"
STAMP_TABLE = f"{STAMP_SCHEMA}.medallion"


def where(dsn_: str) -> str:
    """``host:port/dbname`` — enough to recognise a database, never a password."""
    try:
        from psycopg.conninfo import conninfo_to_dict

        parts = conninfo_to_dict(dsn_)
    except Exception:  # noqa: BLE001 — an unparseable DSN still must not be echoed
        return "<the configured database>"
    host = parts.get("host") or "localhost"
    port = parts.get("port") or "5432"
    return f"{host}:{port}/{parts.get('dbname') or parts.get('user') or 'postgres'}"


def is_stamped(dsn_: str) -> bool:
    with connect(dsn_) as conn:
        found = conn.execute(_silver_bind(conn, "SELECT to_regclass(%s) IS NOT NULL"), (STAMP_TABLE,)).fetchone()
        if not found or not found[0]:
            return False
        return conn.execute(_silver_bind(conn, f"SELECT count(*) FROM {STAMP_TABLE}")).fetchone()[0] > 0


def _holds_rows(dsn_: str) -> int:
    """How many silver rows the database already holds (0 when it has no silver)."""
    with connect(dsn_) as conn:
        exists = conn.execute(_silver_bind(conn, f"SELECT to_regclass('{SILVER_READINGS}') IS NOT NULL")).fetchone()[0]
        if not exists:
            return 0
        # ADR-128 E5 — a diagnostic read of the silver tier, not a serving
        # read. The question is "does this database already hold data?", asked
        # before anything is written, and only silver itself can answer it.
        return conn.execute(
            _silver_bind(conn, "SELECT count(*) FROM (SELECT 1 FROM silver.signals LIMIT 1) s")
        ).fetchone()[0]


def stamp(dsn_: str) -> None:
    """Mark a database as a disposable kit medallion.

    Refused on a database that already holds silver rows and carries no
    stamp: holding data is what makes a database NOT disposable, and every
    kit verb after this one deletes and rewrites rows wherever it is pointed.
    """
    if is_stamped(dsn_):
        return
    if _holds_rows(dsn_):
        raise KitError(
            f"refusing to prepare {where(dsn_)} as a kit medallion: it already holds rows in "
            f"silver.signals and is not one kit-up created. The kit deletes and rewrites your "
            f"tenant's rows and turns on row-level security wherever it is pointed, so on a "
            f"real database it would destroy that site's history. Point AXIOM_KIT_DSN at an "
            f"empty Postgres you can throw away, or unset it to let kit-up start one in Docker."
        )
    with connect(dsn_) as conn:
        conn.execute(_silver_bind(conn, f"CREATE SCHEMA IF NOT EXISTS {STAMP_SCHEMA}"))
        conn.execute(
            _silver_bind(conn, f"CREATE TABLE IF NOT EXISTS {STAMP_TABLE} ("
            "stamped_at timestamptz NOT NULL DEFAULT now(), note text NOT NULL)")
        )
        conn.execute(
            _silver_bind(conn, f"INSERT INTO {STAMP_TABLE} (note) VALUES (%s)"),
            ("disposable kit medallion; kit verbs may delete and rewrite rows here",),
        )


def require_stamp(dsn_: str, verb: str) -> None:
    """Refuse to delete or rewrite rows in a database kit-up did not prepare."""
    if not is_stamped(dsn_):
        raise KitError(
            f"refusing to run {verb} against {where(dsn_)}: it is not a kit medallion (kit-up "
            f"never stamped it). {verb} deletes and rewrites your tenant's rows in "
            f"silver.signals; on a real database that destroys the site's history and replaces "
            f"it with your samples. Run `kit-up` first, against Docker or an empty Postgres "
            f"you can throw away."
        )


def prepare(project: KitProject, dsn_: str) -> list[str]:
    """Apply the platform DDL, the tenant schema, the tenant role and its policy.

    Idempotent: safe on every ``kit-up`` and every ``kit-try``.
    """
    from ..conformance import GOLD_SIGNALS_DDL, SILVER_DDL, apply_conformance_ddl, catalogue

    require_stamp(dsn_, "kit preparation")
    role, schema, tenant = project.role, project.gold_schema, project.tenant
    with connect(dsn_) as conn, conn.cursor() as cur:
        # The same DDL, in the same order, the host's conform runner applies.
        apply_conformance_ddl(cur, SILVER_DDL + GOLD_SIGNALS_DDL)
        catalogue.ensure_schema(cur)
        # Every shared gold view reads silver. An ordinary view runs with its
        # owner's rights and would walk straight past the policy below, so each
        # one is made to run with the reader's. The host needs the same change
        # before a tenant role can read shared gold (the kit PRD, section 6).
        cur.execute(
            _silver_bind(cur, "SELECT format('%I.%I', schemaname, viewname) FROM pg_views WHERE schemaname = 'gold'")
        )
        for (view,) in cur.fetchall():
            cur.execute(_silver_bind(cur, f"ALTER VIEW {view} SET (security_invoker = true)"))
        cur.execute(
            _silver_bind(cur, f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') "
            f'THEN CREATE ROLE "{role}" NOLOGIN; END IF; END $$')
        )
        cur.execute(_silver_bind(cur, f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
        cur.execute(_silver_bind(cur, f'GRANT USAGE ON SCHEMA silver, gold, "{schema}" TO "{role}"'))
        cur.execute(_silver_bind(cur, f'GRANT SELECT ON {SILVER_READINGS} TO "{role}"'))
        cur.execute(_silver_bind(cur, f'GRANT SELECT ON ALL TABLES IN SCHEMA gold TO "{role}"'))
        cur.execute(
            _silver_bind(cur, f'ALTER DEFAULT PRIVILEGES IN SCHEMA "{schema}" GRANT SELECT ON TABLES TO "{role}"')
        )
        cur.execute(_silver_bind(cur, f"ALTER TABLE {SILVER_READINGS} ENABLE ROW LEVEL SECURITY"))
        cur.execute(_silver_bind(cur, f'DROP POLICY IF EXISTS "{role}_rows" ON {SILVER_READINGS}'))
        from psycopg import sql as _sql

        # DDL takes no bound parameters; the tenant is quoted as a literal by
        # the driver (and was already held to [a-z0-9-] by the project loader).
        cur.execute(
            _silver_bind(cur, _sql.SQL(
                f"CREATE POLICY {{}} ON {SILVER_READINGS} FOR SELECT TO {{}} USING (site = {{}})"
            ).format(_sql.Identifier(f"{role}_rows"), _sql.Identifier(role), _sql.Literal(tenant)))
        )
        # The table the node's automations write, here too, so a verb that
        # reads annotations back runs in the sandbox as it will on the node.
        from .host import give_annotations

        give_annotations(cur, schema, role)
    return [f"schema {schema}", f"role {role} confined to site {tenant!r}"]


def up(project: KitProject) -> dict[str, Any]:
    """Start (or reuse) the local medallion and prepare it."""
    if os.environ.get("AXIOM_KIT_DSN", "").strip():
        d = dsn(project)
        _wait(d)
        stamp(d)
        return {"dsn": "(AXIOM_KIT_DSN)", "started": False, "prepared": prepare(project, d)}
    project.state_dir.mkdir(parents=True, exist_ok=True)
    name = _container(project)
    running = _docker("ps", "-q", "--filter", f"name=^{name}$").stdout.strip()
    if running and _state_file(project).is_file():
        d = dsn(project)
        _wait(d)
        stamp(d)
        return {"dsn": d, "started": False, "container": name, "prepared": prepare(project, d)}
    _docker("rm", "-f", "-v", name, check=False)
    _docker(
        "run",
        "-d",
        "--name",
        name,
        "-e",
        f"POSTGRES_PASSWORD={PASSWORD}",
        "-p",
        "127.0.0.1::5432",
        IMAGE,
    )
    port = _published_port(name)
    d = f"postgresql://postgres:{PASSWORD}@127.0.0.1:{port}/postgres"
    _state_file(project).write_text(json.dumps({"dsn": d, "container": name}), encoding="utf-8")
    _wait(d)
    stamp(d)
    return {"dsn": d, "started": True, "container": name, "prepared": prepare(project, d)}


def down(project: KitProject) -> dict[str, Any]:
    """Drop the sandbox. A snapshot under ``data/snapshots/`` is kept."""
    name = _container(project)
    _docker("rm", "-f", "-v", name, check=False)
    path = _state_file(project)
    if path.is_file():
        path.unlink()
    return {"removed": name}


__all__ = [
    "FOREIGN_SITE",
    "STAMP_TABLE",
    "connect",
    "down",
    "dsn",
    "is_stamped",
    "prepare",
    "require_stamp",
    "stamp",
    "up",
    "where",
]
