# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Schema-per-extension database primitive — ADR-052.

Extensions never see a DSN, the connection pool, or schema-creation DDL.
They consume a single scoped session:

    from axiom.infra.db import session_for

    with session_for("expman") as s:
        s.add(sample)
        s.commit()

The provider owns the shared Engine/pool, computes a safe Postgres schema
name from the extension name, ensures the schema exists (idempotent), and
sets ``search_path`` so unqualified table names resolve to the extension's
own schema.

Per ADR-050 the platform vocabulary is ``tenant`` (data-owner / partition
within an extension's data) and ``site`` (physical install). This module
delivers extension-level isolation; the within-extension tenancy menu
(single / row-level ``tenant_id`` / schema-per-tenant — ADR-052 §D4)
sits on top.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import Connection, Engine, create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker

log = logging.getLogger(__name__)

#: The driver is named EXPLICITLY. A bare ``postgresql://`` asks
#: SQLAlchemy 2 for the psycopg (v3) dialect, which this project does not
#: depend on — pyproject declares ``psycopg2-binary`` and nothing else.
#: It worked on machines where psycopg3 happened to arrive as somebody
#: else's transitive dependency, and raised ``ModuleNotFoundError: No
#: module named 'psycopg'`` in CI, where it did not. A default that works
#: by luck is not a default.
DEFAULT_DB_URL = "postgresql+psycopg2://axiom:axiom@localhost:5432/axiom_db"

#: The scheme a driver-less Postgres URL is rewritten to.
_NAMED_PG_SCHEME = "postgresql+psycopg2://"


def require_named_driver(url: str) -> str:
    """Return ``url`` with its Postgres driver named explicitly.

    Naming :data:`DEFAULT_DB_URL` fixed the *default* and only the default.
    A URL that arrives from the **environment** never passes through that
    constant, and CI supplies exactly that — the workflow sets
    ``AXIOM_DB_URL`` to a bare ``postgresql://``. So ``main`` went on
    failing with ``ModuleNotFoundError: No module named 'psycopg'`` after
    the default was fixed, in the one job that installs no incidental
    psycopg3: ``ensure_pgvector_extension`` died, ``CREATE EXTENSION
    vector`` never ran, and every vector column in the integration suite
    then failed with ``type "vector" does not exist``. Two red jobs, six
    consecutive red mains, one cause.

    A URL that already names a driver is returned untouched, including a
    deliberate ``postgresql+psycopg://`` from somebody who wants v3.
    Non-Postgres schemes are not our business. ``postgres://`` is rewritten
    too, because SQLAlchemy has rejected that spelling outright since 1.4.
    """
    if not url:
        return url
    for bare in ("postgresql://", "postgres://"):
        if url.startswith(bare):
            return _NAMED_PG_SCHEME + url[len(bare) :]
    return url


def libpq_url(url: str) -> str:
    """Return ``url`` with any SQLAlchemy driver suffix REMOVED.

    The mirror of :func:`require_named_driver`, and needed for the same
    reason from the other side. SQLAlchemy needs the driver named or it picks
    psycopg3 and fails on a host that has only psycopg2. **libpq needs it
    absent**: ``psycopg2.connect("postgresql+psycopg2://…")`` raises

        ProgrammingError: invalid dsn: missing "=" after "postgresql+psycopg2://…"

    because ``+psycopg2`` is SQLAlchemy's dialect notation and means nothing
    to a connection string. psycopg3's ``psycopg.connect`` rejects it too.

    So the two audiences want opposite spellings of one URL, and a single
    function cannot serve both. Naming the driver in the default fixed every
    caller that builds an ``Engine`` and BROKE every caller that connects
    directly — which is every data-platform skill, none of which builds one.
    It surfaced as the agent-facing gold tools failing on a default-configured
    node while `axi db migrate` on the same node worked.

    Any driver is stripped, not just psycopg2: a deliberate
    ``postgresql+psycopg://`` from somebody who wants v3 still has to reach
    libpq as ``postgresql://``. Non-Postgres schemes are not our business,
    and ``postgres://`` is left alone because libpq accepts it.
    """
    if not url:
        return url
    for scheme in ("postgresql", "postgres"):
        prefix = scheme + "+"
        if url.startswith(prefix):
            rest = url[len(prefix) :]
            _, sep, tail = rest.partition("://")
            if sep:
                return f"{scheme}://{tail}"
    return url


_engine: Engine | None = None
_session_factory: sessionmaker | None = None
# The URL the cached Engine was built from. The cache is keyed on this, not on
# `_engine is not None`: a bare None-check means the first caller in a process
# fixes the database for every caller after it, and anything that repoints
# AXIOM_DB_URL leaves a stale Engine behind that still looks healthy.
_engine_url: str | None = None
_engine_lock = threading.Lock()

# Postgres unquoted identifiers must match [a-z_][a-z0-9_]*. We normalize
# anything outside that set to underscore so we never need to quote at
# call sites; see normalize_extension_name.
_UNSAFE = re.compile(r"[^a-z0-9_]")
# NAMEDATALEN - 1; Postgres truncates anything longer.
_MAX_IDENT = 63


log = logging.getLogger(__name__)


def normalize_extension_name(name: str) -> str:
    """Coerce an extension name into a safe Postgres schema identifier.

    Lowercase, hyphens → underscores, anything else → underscores, leading
    underscores stripped, length-capped at 63 chars. All-unsafe input falls
    back to ``"ext"`` so the result is always a valid identifier; empty or
    whitespace-only input raises.

    Test isolation hook: when ``AXIOM_TEST_SCHEMA_SUFFIX`` is set in env,
    its value is appended to the normalized name (and re-normalized so a
    malformed worker id stays a valid identifier). The conftest sets this
    per pytest-xdist worker so persisted-state tests get worker-scoped
    schemas (``vault_gw0``, ``vault_gw1``, …) and parallel teardowns
    can't TRUNCATE each other's rows. The var is unset in production —
    behavior is unchanged when absent.
    """
    if not name or not name.strip():
        raise ValueError("extension name cannot be empty")
    s = name.strip().lower().replace("-", "_")
    s = _UNSAFE.sub("_", s)
    s = s.lstrip("_") or "ext"

    suffix = os.environ.get("AXIOM_TEST_SCHEMA_SUFFIX", "")
    if suffix:
        # Run the suffix through the same coercion so a worker id like
        # "gw-3" becomes "gw_3" rather than producing an unsafe ident.
        suffix_norm = _UNSAFE.sub("_", suffix.lower().replace("-", "_"))
        s = s + suffix_norm

    return s[:_MAX_IDENT]


def _positive_int(name: str, default: int) -> int:
    """Read an int from the environment, falling back on anything unusable.

    A malformed pool setting must not take the database down — a node that
    refuses to start because someone typo'd a number is worse than a node
    running on the documented default.
    """
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        log.warning("%s=%r is not a number; using %d", name, raw, default)
        return default
    if value < 0:
        log.warning("%s=%d is negative; using %d", name, value, default)
        return default
    return value


def pool_settings(url: str = "") -> dict:
    """Connection-pool configuration, measured rather than guessed.

    Returns ``{}`` for SQLite. SQLite uses ``SingletonThreadPool``, which
    accepts neither ``max_overflow`` nor ``pool_timeout`` — passing them
    raises at engine construction, which would break every local-testing path.
    Pool sizing is a server-database concern.

    Defaults come from a scale probe against a local PostgreSQL:

    - SQLAlchemy's stock pool is size 5 with overflow 10, so a process can hold
      15 connections. Past that, callers queue: at concurrency 32 the median
      wait doubled (64 ms → 111 ms) with no errors, which is the pool
      queueing, not the database struggling.
    - PostgreSQL's own `max_connections` was 100. Six such processes
      (6 x 15 = 90) exhaust it, so pool size is what decides how many workers
      a node can run — it is a deployment parameter, not an implementation
      detail. Hence the environment variables.
    - `pool_recycle` defaulted to -1: connections were NEVER recycled. A
      long-lived worker behind a proxy or firewall that drops idle connections
      would keep handing out dead ones. `pool_pre_ping` catches that on
      checkout, but recycling avoids the round trip and the proxy's own
      timeout is usually the shorter deadline. 30 minutes sits under the
      common defaults.
    """
    if url.startswith("sqlite"):
        return {}
    return {
        "pool_size": _positive_int("AXIOM_DB_POOL_SIZE", 5),
        "max_overflow": _positive_int("AXIOM_DB_MAX_OVERFLOW", 10),
        "pool_timeout": _positive_int("AXIOM_DB_POOL_TIMEOUT", 30),
        "pool_recycle": _positive_int("AXIOM_DB_POOL_RECYCLE", 1800),
        "connect_args": {"options": _server_side_timeouts()},
    }


#: Minutes a session may sit INSIDE a transaction doing nothing before the
#: server ends it. Not a query timeout — a query that is running is not idle.
#: This only reaches work that was abandoned.
_IDLE_IN_TRANSACTION_MINUTES = "AXIOM_DB_IDLE_IN_TRANSACTION_MINUTES"


def _server_side_timeouts() -> str:
    """Postgres options every Axiom connection carries.

    ``idle_in_transaction_session_timeout`` is the one that matters, and the
    reason is written in the deploy workflow: restarting a service orphans
    whatever was mid-transaction. The client dies, the server keeps the
    transaction and its locks **open forever**, because nothing ever tells it
    the other end is gone. One INSERT sat idle for 2h39m with 13 backends
    queued behind it, and the v1.6.80 deploy then failed twice at
    ``ensure-schema`` with `canceling statement due to lock timeout`.

    Clearing a stuck backend by hand is a remedy for one incident. This is
    the remedy for the class: Postgres ends an abandoned transaction itself,
    so the locks cannot outlive the process that took them.

    It is set per CONNECTION rather than in ``postgresql.conf`` so it travels
    with the code — a fresh node, a developer laptop and a CI container all
    get it without anybody remembering to configure a server. A site that
    wants a different number sets the environment variable; a site that
    wants none sets it to 0, which is Postgres's own spelling for "never",
    and then owns the consequence.

    Deliberately NOT a ``statement_timeout``. Killing a long query is a
    policy decision about work somebody asked for, and it would break the
    conform passes and migrations that legitimately run for minutes. An
    idle transaction is nobody's work.
    """
    # `_positive_int` already permits 0 and rejects only negatives, and 0 is
    # Postgres's own spelling for "no timeout".
    minutes = _positive_int(_IDLE_IN_TRANSACTION_MINUTES, 15)
    return f"-c idle_in_transaction_session_timeout={minutes}min"


def platform_db_url() -> str:
    """The database URL the platform itself uses.

    One definition, because there were two. ``get_engine`` (and therefore every
    ``session_for`` / ``engine_for`` / Alembic ``env.py``) reads ``AXIOM_DB_URL``
    and falls back to :data:`DEFAULT_DB_URL`. ``data.ensure_schema`` read three
    env names and *failed* when none was set — so on a node where the env is
    empty, ``axi db migrate upgrade head`` reached the database and
    ``axi data ensure-schema`` reported "no DSN", in the same deploy step, two
    lines apart.

    A skill that cannot find the database the rest of the process is already
    talking to is not a configuration problem; it is two answers to one
    question. Callers that need a raw DSN (DDL over psycopg2, say) resolve it
    here rather than inventing their own precedence.

    Returned **as configured**, deliberately not driver-qualified. This string
    is consumed both by SQLAlchemy and by raw psycopg2, and the two want
    different spellings: ``psycopg2.connect`` rejects
    ``postgresql+psycopg2://`` outright with ``invalid dsn: missing "="``.
    Naming the driver is therefore the job of whoever builds an Engine — see
    :func:`require_named_driver`, applied in :func:`get_engine`.
    """
    return os.environ.get("AXIOM_DB_URL", DEFAULT_DB_URL)


def _reset_search_path(dbapi_connection: object, connection_record: object) -> None:
    """Hand every connection back to the pool with the server's default path (#1778).

    ``SET search_path`` outlives a commit, and the pool is FIFO, so the next
    taker of a connection a session committed on read that extension's schema
    by unqualified names: another extension's ``relation ... does not exist``,
    in some orders only. ``session_for`` sets the path at the start of every
    transaction, so nothing that goes through the seam relies on what a
    connection carried in; this makes the same true for anything that does not.
    A connection that cannot be reset is dropped rather than reused.
    """
    if dbapi_connection is None:  # already invalidated
        return
    try:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        try:
            cursor.execute("RESET search_path")
        finally:
            cursor.close()
        dbapi_connection.commit()  # type: ignore[attr-defined]
    except Exception as exc:
        connection_record.invalidate(exc)  # type: ignore[attr-defined]


def get_engine() -> Engine:
    """Return the process-wide shared SQLAlchemy Engine.

    Lazy-built from ``AXIOM_DB_URL``; every extension's ``session_for(...)``
    rides the same Engine + pool for as long as the URL is unchanged.

    The cache is **keyed on the URL**. A changed ``AXIOM_DB_URL`` rebuilds
    rather than returning the Engine some earlier caller happened to build,
    which is what kept a test that repointed the URL poisoning every later
    consumer in the same process.
    """
    global _engine, _session_factory, _engine_url
    url = platform_db_url()
    if _engine is None or _engine_url != url:
        with _engine_lock:
            if _engine is None or _engine_url != url:
                stale = _engine
                # pool_pre_ping: a lightweight liveness check on checkout so a
                # long-running service (a serve app, an always-on agent) that
                # holds pooled connections doesn't 500 on the first request
                # after Postgres has dropped an idle connection — the dead
                # connection is transparently discarded and replaced instead.
                # require_named_driver, not `url`: the cache key stays the URL
                # as configured, while the Engine is built from a spelling that
                # names its driver. Letting SQLAlchemy pick is what broke CI.
                _engine = create_engine(
                    require_named_driver(url), future=True, pool_pre_ping=True, **pool_settings(url)
                )
                if _engine.dialect.name == "postgresql":
                    event.listen(_engine, "checkin", _reset_search_path)
                _session_factory = sessionmaker(bind=_engine, future=True, expire_on_commit=False)
                _engine_url = url
                if stale is not None:
                    # Return the old pool's connections rather than leaking them
                    # for the life of the process.
                    try:
                        stale.dispose()
                    except Exception:  # pragma: no cover - best effort
                        pass
    return _engine


def ensure_schema(engine: Engine, extension_name: str) -> str:
    """Idempotently ``CREATE SCHEMA IF NOT EXISTS`` for the extension.

    Returns the normalized schema name. Safe to call on every session —
    the second call is a no-op at the DB layer.
    """
    schema = normalize_extension_name(extension_name)
    # normalize_extension_name guarantees [a-z0-9_], so direct
    # interpolation is safe; param binding doesn't work for identifiers.
    with engine.begin() as conn:
        # nosemgrep: avoid-sqlalchemy-text -- schema is normalize_extension_name output ([a-z0-9_], <=63); a schema cannot be bound
        conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
    return schema


@dataclass(frozen=True)
class ProvisionResult:
    """What a provisioning pass did to one extension's storage."""

    extension: str
    schema: str
    before: str
    after: str
    ok: bool
    error: str = ""
    #: Why this extension was not provisioned at all. Empty means it was.
    #:
    #: A third outcome, distinct from both success and failure: the extension's
    #: code is not installed here. An install that omits an optional extra has
    #: nothing to migrate, and calling that a failure means a deploy can never
    #: complete on a node that deliberately does not ship every extension.
    #:
    #: Kept separate from ``error`` on purpose. "Not installed" and "broken"
    #: want different reactions, and one field for both is how an operator
    #: learns to ignore the field.
    skipped: str = ""
    #: The first revision recorded as applied because the extension's tables already
    #: existed, made outside Alembic, and matched it exactly. Empty when nothing was adopted.
    adopted: str = ""
    #: Why a revision was not applied although nothing is broken: one that removes what an
    #: older release still reads waits for that release to be shown gone (ADR-182 D4a).
    held: str = ""

    @property
    def migrated(self) -> bool:
        """Whether this pass actually moved the schema."""
        return self.ok and not self.skipped and self.before != self.after

    @property
    def summary(self) -> str:
        if self.skipped:
            return f"{self.extension}: skipped — {self.skipped}"
        if self.held:
            return f"{self.extension}: held at {self.before or 'base'}, {self.held}"
        if self.adopted and self.ok:
            moved = f", then {self.adopted} → {self.after}" if self.after != self.adopted else ""
            return f"{self.extension}: adopted its existing tables as {self.adopted}{moved}"
        if not self.ok:
            return f"{self.extension}: failed — {self.error}"
        if self.migrated:
            start = self.before or "base"
            return f"{self.extension}: {start} → {self.after}"
        return f"{self.extension}: up to date ({self.after or 'base'})"


def provision_extension(extension_name: str, migrations_dir: Path | None = None) -> ProvisionResult:
    """Bring an extension's schema up to head. Idempotent.

    ADR-052 gives every extension a schema and ``session_for`` creates the
    SCHEMA on first use — but nothing created the TABLES. Each extension
    solved that itself: `axi db migrate` and `axi db bootstrap` both import
    from one specific extension, four more ship migrations that nothing runs,
    and some code calls `create_all` inline. A fresh node had no single path
    that stood its storage up.

    This runs ALEMBIC, not ``create_all``. `create_all` makes tables and
    stamps no version, so the first column change afterwards has no upgrade
    path and `db migrate` reports "up to date" over tables Alembic never made
    — the same false green as issue #826. Every extension here already ships
    a revision history; this drives it.

    Reports rather than raises. One extension's broken migration must not stop
    a node provisioning the rest, and a silent provisioning step is how the
    whole thing becomes a false green in the first place.
    """
    schema = normalize_extension_name(extension_name)
    try:
        from alembic import command
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        directory = migrations_dir or _migrations_dir_for(extension_name)
        if directory is None:
            # A third-party extension's migrations are never run here (start-up, serve, a
            # store's first use): at head it is fine, otherwise it is told the command (#2006).
            from axiom.infra.extension_migrations import held_back

            third_party = held_back(extension_name)
            if third_party is not None:
                return third_party
            return ProvisionResult(
                extension=extension_name,
                schema=schema,
                before="",
                after="",
                ok=False,
                error="ships no migrations",
            )

        engine, _ = engine_for(extension_name)
        config = Config()
        config.set_main_option("script_location", str(directory))

        before = current_revision(extension_name)
        head = ScriptDirectory(str(directory)).get_current_head() or ""
        adopted = ""
        # A version this extension recorded in ``public`` (before ADR-052 moved stamps into each
        # extension's schema) is the extension's own migration to adopt: its env.py moves the
        # stamp and keeps the tables. Comparing tables here would stamp the first revision over
        # that history, or refuse on a half-moved layout, so it is skipped in that case.
        if not before and not _owned_stamp_in_public(engine, Path(directory)):
            verdict, difference = _compare_base_with_live(engine, schema, Path(directory))
            if verdict == "differs":
                return ProvisionResult(
                    extension=extension_name, schema=schema, before="", after="", ok=False,
                    error=f"{extension_name} was not adopted: {difference}. Its tables exist with no "
                          f"migration history and do not match its first migration, so nothing was recorded",
                )
            if verdict == "match":
                adopted = ScriptDirectory(str(directory)).get_base() or ""
                command.stamp(config, adopted)
                before = current_revision(extension_name)
        # ADR-182 D4a: a revision that removes what an older release still reads
        # runs only once this node is shown to run the release it names. Asked
        # before anything is applied, so a refusal leaves the schema where it was.
        from axiom.infra.deploy import proven_release

        held = proven_release.check(Path(directory), before, head)
        if held:
            return ProvisionResult(
                extension=extension_name, schema=schema, before=before, after=before, ok=False, error=held,
                held=held, adopted=adopted,
            )
        if before == head:
            command.upgrade(config, "head")
        else:
            # ADR-182 D5a: a schema move is recorded before it runs, so an
            # outage overlapping it is attributed to us. An up-to-date
            # extension is not a change and records nothing.
            from axiom.infra.change_intent import record_change

            with record_change("migration", schema, detail=f"{before or 'base'} -> {head}"):
                command.upgrade(config, "head")
        after = current_revision(extension_name)
        if after != head:
            # `command.upgrade` can return without error AND without moving
            # the schema — the exact shape of the false green in #826. Not
            # reaching head is a failure even though nothing raised.
            #
            # The usual cause is an env.py that stamps outside the extension's
            # own schema, so name it: "stopped at base" sends someone hunting
            # a migration bug when the migration ran fine and the version
            # landed in the wrong place.
            detail = f"stopped at {after or 'base'!r}, head is {head!r}"
            stray = _stray_version_schema(engine, head)
            if stray:
                detail += (
                    f" — its version is stamped in {stray!r}, not {schema!r};"
                    " env.py must pass version_table_schema (ADR-052)"
                )
            return ProvisionResult(
                extension=extension_name,
                schema=schema,
                before=before,
                after=after,
                ok=False,
                error=detail,
            )
        return ProvisionResult(
            extension=extension_name,
            schema=schema,
            before=before,
            after=after,
            ok=True,
            adopted=adopted,
        )
    except ModuleNotFoundError as exc:
        # The extension's own dependencies are absent, so there is no code here
        # to migrate. `signals` needs pgvector, which lives in the `signal`
        # extra; a node installing axiom-os-lm without it has nothing to build
        # and nothing is wrong. Reported as a skip so a deploy is not blocked
        # by an extension the install deliberately does not carry.
        missing = getattr(exc, "name", None) or str(exc)
        log.info("provision_extension(%s) skipped: %r is not installed", extension_name, missing)
        return ProvisionResult(
            extension=extension_name,
            schema=schema,
            before="",
            after="",
            ok=True,
            skipped=(
                f"{missing!r} is not installed — this extension's dependencies "
                "are not part of this install (check its optional extra)"
            ),
        )
    except Exception as exc:  # noqa: BLE001
        log.debug("provision_extension(%s) failed: %s", extension_name, exc)
        return ProvisionResult(
            extension=extension_name,
            schema=schema,
            before="",
            after="",
            ok=False,
            error=f"{type(exc).__name__}: {exc}",
        )


def _live_columns(connection: Connection, schema: str) -> dict[str, list[tuple[str, str, str]]]:
    """``{table: [(column, type, nullable), ...]}`` for *schema*, in column order."""
    from sqlalchemy import text

    rows = connection.execute(
        text(
            "SELECT table_name, column_name, udt_name, is_nullable FROM information_schema.columns "
            "WHERE table_schema = :s AND table_name <> 'alembic_version' "
            "ORDER BY table_name, ordinal_position"
        ),
        {"s": schema},
    )
    out: dict[str, list[tuple[str, str, str]]] = {}
    for table, column, kind, nullable in rows:
        out.setdefault(table, []).append((column, kind, nullable))
    return out


def _first_difference(expected: dict, live: dict) -> str:
    for table, columns in sorted(expected.items()):
        if table not in live:
            return f"table {table} is missing"
        have = {c[0]: c for c in live[table]}
        for name, kind, nullable in columns:
            if name not in have:
                return f"table {table} has no column {name}"
            if have[name][1] != kind:
                return f"column {table}.{name} is {have[name][1]}, the migration makes {kind}"
            if have[name][2] != nullable:
                wanted = "nullable" if nullable == "YES" else "not nullable"
                return f"column {table}.{name} should be {wanted}"
        extra = [c[0] for c in live[table] if c[0] not in {e[0] for e in columns}]
        if extra:
            return f"table {table} has a column the migration does not make: {extra[0]}"
    return ""


def _owned_stamp_in_public(engine: Engine, directory: Path) -> bool:
    """Whether ``public.alembic_version`` holds a revision of this extension's history."""
    from alembic.script import ScriptDirectory

    try:
        owned = {rev.revision for rev in ScriptDirectory(str(directory)).walk_revisions()}
        with engine.connect() as connection:
            if connection.execute(text("SELECT to_regclass('public.alembic_version')")).scalar() is None:
                return False
            stamped = {row[0] for row in connection.execute(text("SELECT version_num FROM public.alembic_version"))}
    except Exception:  # noqa: BLE001 - unreadable: no evidence of a public stamp
        return False
    return bool(stamped) and stamped <= owned


def _compare_base_with_live(engine: Engine, schema: str, directory: Path) -> tuple[str, str]:
    """Whether the tables an unversioned extension already has are what its first revision makes.

    ``("absent", "")`` when none of the first revision's tables exist (nothing to adopt),
    ``("match", "")`` when they are identical (name, type and nullability of every column),
    ``("differs", "<the first difference>")`` otherwise. The first revision is run into a
    scratch schema inside a transaction that is always rolled back, so nothing is left
    behind and the live tables are only read. A revision the check cannot run is reported
    as a difference: adopting is only ever done on evidence.
    """
    import uuid

    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory

    try:
        with engine.connect() as connection:
            live = _live_columns(connection, schema)
    except Exception:  # noqa: BLE001 - unreadable: nothing to adopt; the upgrade reports the real fault
        return "absent", ""
    if not live:
        return "absent", ""
    script = ScriptDirectory(str(directory))
    base = script.get_base()
    if not base:
        return "absent", ""
    module = script.get_revision(base).module
    scratch = f"adopt_{uuid.uuid4().hex[:12]}"
    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            connection.exec_driver_sql(f'CREATE SCHEMA "{scratch}"')
            translated = connection.execution_options(schema_translate_map={schema: scratch, None: scratch})
            with Operations.context(MigrationContext.configure(translated)):
                module.upgrade()
            expected = _live_columns(connection, scratch)
        except Exception as exc:  # noqa: BLE001 - an unrunnable check never adopts
            return "differs", f"its first migration could not be checked ({type(exc).__name__})"
        finally:
            transaction.rollback()
    if not expected or not set(expected) & set(live):
        return "absent", ""
    difference = _first_difference(expected, live)
    return ("differs", difference) if difference else ("match", "")


def current_revision(extension_name: str) -> str:
    """The revision stamped in *extension_name*'s own schema, or ``""``.

    Read from the schema the extension owns, so an extension stamping
    elsewhere reads as unstamped here rather than borrowing another's version.
    """
    from alembic.runtime.migration import MigrationContext

    schema = normalize_extension_name(extension_name)
    try:
        engine, _ = engine_for(extension_name)
        with engine.connect() as connection:
            context = MigrationContext.configure(connection, opts={"version_table_schema": schema})
            return context.get_current_revision() or ""
    except Exception:  # noqa: BLE001
        return ""


def adopt_unqualified_version(connection: Connection, extension_name: str, owned_revisions: set[str]) -> bool:
    """Move an extension's Alembic stamp out of ``public`` into its own schema (ADR-052).

    An extension whose ``env.py`` never passed ``version_table_schema`` stamped
    ``public.alembic_version``. Reading the version from the extension's own schema then
    finds none, so ``provision_extension`` reported "stopped at base" on every start, and
    simply switching the schema would make Alembic replay the first revision over tables that
    already exist. This moves the stamp first and touches nothing else: tables and rows stay.

    Only a stamp this extension owns moves: every revision in ``public.alembic_version`` must
    be one of ``owned_revisions``. A stamp that is anyone else's, or a mixture, is left alone,
    and so is an own-schema stamp that already has a row. Returns True when it moved one.
    """
    schema = normalize_extension_name(extension_name)
    if connection.execute(text("SELECT to_regclass('public.alembic_version')")).scalar() is None:
        return False
    stray = [row[0] for row in connection.execute(text("SELECT version_num FROM public.alembic_version"))]
    if not stray or not set(stray) <= set(owned_revisions):
        return False
    # nosemgrep: avoid-sqlalchemy-text -- schema is normalize_extension_name output ([a-z0-9_]); a schema cannot be bound
    connection.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
    connection.execute(
        # nosemgrep: avoid-sqlalchemy-text -- as above (Semgrep reads the line directly above the finding)
        text(f'CREATE TABLE IF NOT EXISTS "{schema}".alembic_version (version_num varchar(32) NOT NULL PRIMARY KEY)')
    )
    # nosemgrep: avoid-sqlalchemy-text -- as above
    if connection.execute(text(f'SELECT count(*) FROM "{schema}".alembic_version')).scalar():
        return False
    for revision in stray:
        # nosemgrep: avoid-sqlalchemy-text -- as above; the revision is bound
        connection.execute(text(f'INSERT INTO "{schema}".alembic_version (version_num) VALUES (:r)'), {"r": revision})
    connection.execute(text("DELETE FROM public.alembic_version WHERE version_num = ANY(:r)"), {"r": stray})
    if not connection.execute(text("SELECT count(*) FROM public.alembic_version")).scalar():
        connection.execute(text("DROP TABLE public.alembic_version"))
    return True


def _stray_version_schema(engine: Engine, head: str) -> str:
    """Schema holding *head* in an ``alembic_version`` that is not the
    extension's own — usually ``public``, which ADR-052 forbids writing to."""
    query = text(
        "SELECT table_schema FROM information_schema.tables WHERE table_name = 'alembic_version'"
    )
    try:
        with engine.connect() as connection:
            for (candidate,) in connection.execute(query):
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", str(candidate or "")):
                    continue
                stamped = connection.execute(
                    # nosemgrep: avoid-sqlalchemy-text -- candidate matched ^[A-Za-z_][A-Za-z0-9_]*$; a schema cannot be bound
                    text(f'SELECT version_num FROM "{candidate}".alembic_version')
                ).scalar()
                if stamped == head:
                    return str(candidate)
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _migrations_dir_for(extension_name: str) -> Path | None:
    for name, directory in extensions_with_migrations():
        if name == extension_name:
            return directory
    return None


def extensions_with_migrations() -> list[tuple[str, Path]]:
    """``(extension, migrations directory)`` for everything shipping revisions.

    Discovered from the tree, because a registry listing them is a second
    place to update and the first thing to drift.

    The marker is ``migrations/env.py``. An earlier version of this discovery
    globbed ``extensions/builtins/*/alembic.ini`` — one directory short of
    where that file lives, and keyed on a file only ONE extension ships. It
    returned an empty list under every condition while four extensions shipped
    migrations nothing ran: a check incapable of failing.
    """
    import importlib.util

    from axiom.infra.branding import discover_portfolio_members

    packages = ["axiom"]
    for member in discover_portfolio_members():
        packages.append(member.package_name.replace("-", "_"))

    roots: list[Path] = []
    for package in dict.fromkeys(packages):
        spec = importlib.util.find_spec(package)
        if spec is None or not spec.submodule_search_locations:
            continue
        roots.extend(Path(root) for root in spec.submodule_search_locations)
    # Only what ships with Axiom. An installed extension's declared migrations are
    # third-party: they run only through `db migrate upgrade`, once trusted, confined to
    # their schema (axiom.infra.extension_migrations, #2006). Start-up, serve and a store's
    # first use reach the database through this list, so they never run them.
    return scan_migration_roots(roots)


def declared_migration_dirs(
    skip: set[str] | frozenset[str] = frozenset(), extensions: list | None = None
) -> list[tuple[str, Path]]:
    """``(extension, migrations directory)`` from each discovered extension's ``[database]``.

    The manifest block (AEOS 1.0 section 4.x, ADR-052)::

        [database]
        needs_schema = true
        migrations_path = "migrations"   # default

    The tree scan above only reaches the ``axiom`` package and portfolio members, so an
    extension installed as an ordinary package, or in a user or project extensions folder,
    was never migrated (#2006). Its revisions run into its own schema, but only through
    ``axiom.infra.extension_migrations`` (trusted, pinned, confined, audited). A directory
    without ``env.py``, or one outside the extension's own folder, is skipped with a
    warning; a manifest without ``[database]`` contributes nothing. Names in ``skip``
    (already found by the tree scan) are left alone, so a built-in is migrated as before.
    ``extensions`` is an already discovered list, to save a second discovery.
    """
    from axiom.extensions.discovery import discover_extensions
    from axiom.infra.toml_compat import tomllib

    found: list[tuple[str, Path]] = []
    try:
        if extensions is None:
            extensions = discover_extensions()
    except Exception as exc:  # noqa: BLE001 - discovery failing must not stop the built-ins migrating
        log.warning("extension discovery failed; only built-in migrations are visible: %s", exc)
        return found
    for ext in extensions:
        if ext.name in skip:
            continue
        manifest = ext.root / "axiom-extension.toml"
        if not manifest.is_file():
            manifest = ext.root / "neut-extension.toml"
        try:
            database = tomllib.loads(manifest.read_text(encoding="utf-8")).get("database")
        except Exception:  # noqa: BLE001 - discovery already parsed it; a race is not ours to report
            continue
        if not isinstance(database, dict) or not database.get("needs_schema", True):
            continue
        root = ext.root.resolve()
        directory = (ext.root / str(database.get("migrations_path") or "migrations")).resolve()
        if not directory.is_relative_to(root):
            log.warning("%s: [database] migrations_path leaves the extension folder; ignored", ext.name)
            continue
        if not (directory / "env.py").is_file():
            log.warning("%s: [database] declares migrations but %s has no env.py", ext.name, directory)
            continue
        found.append((ext.name, ext.root / directory.relative_to(root)))
    return found


def scan_migration_roots(roots) -> list[tuple[str, Path]]:
    """The scan itself, over explicit roots.

    Separated so it can be tested against a synthetic tree. The version of
    this test that named a real consumer extension passed locally, where that
    package happens to be installed, and failed in CI, where it is not — a
    platform test must not depend on a consumer being present, and Axiom's
    tests must not name domain consumers at all.
    """
    found: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for root in roots:
        for env in Path(root).glob("extensions/builtins/*/migrations/env.py"):
            name = env.parent.parent.name
            if name in seen:
                continue
            seen.add(name)
            found.append((name, env.parent))
    return sorted(found)


@contextmanager
def session_for(extension_name: str) -> Iterator[Session]:
    """Yield a Session scoped to *extension_name*'s schema.

    On enter: ensures the schema exists and sets ``search_path`` to
    ``"<schema>, public"`` on this session's connection so unqualified
    table names resolve to the extension's own schema.

    Commit/rollback is the caller's call. We don't auto-commit on exit —
    that would mask transactional intent. Typical use::

        with session_for("expman") as s:
            do_work(s)
            s.commit()
    """
    get_engine()  # ensures _session_factory is built
    schema = ensure_schema(_engine, extension_name)  # type: ignore[arg-type]
    assert _session_factory is not None  # narrowed by get_engine()
    session = _session_factory()
    # search_path is a property of the CONNECTION, and a session takes a new
    # pooled connection for each transaction: after ``commit()`` the next query
    # can run on a connection that never had this schema's path, and every
    # unqualified table is "does not exist" (2026-10-31: the library's delete
    # forever answered 500 on a live node; the upload path had hit the same thing and
    # been worked around). Set it at the start of EVERY transaction instead.
    # nosemgrep: avoid-sqlalchemy-text -- schema is normalize_extension_name output ([a-z0-9_], <=63); search_path cannot bind a schema
    set_path = f'SET search_path TO "{schema}", public'

    def _on_begin(_session: Session, _transaction: object, connection: object) -> None:
        connection.exec_driver_sql(set_path)  # type: ignore[attr-defined]

    event.listen(session, "after_begin", _on_begin)
    try:
        session.execute(text("SELECT 1"))  # begin now: the path is set before the caller's first query
        yield session
    finally:
        event.remove(session, "after_begin", _on_begin)
        session.close()


def engine_for(extension_name: str) -> tuple[Engine, str]:
    """Return ``(shared engine, schema)`` for an extension.

    Intended for an extension's Alembic ``env.py``::

        from axiom.infra.db import engine_for

        connectable, schema = engine_for("expman")
        with connectable.connect() as conn:
            context.configure(
                connection=conn,
                target_metadata=target_metadata,
                version_table_schema=schema,
                include_schemas=True,
            )
            with context.begin_transaction():
                context.run_migrations()

    Ensures the schema exists before returning so the migration env has a
    home to write its ``alembic_version`` table into.
    """
    engine = get_engine()
    schema = ensure_schema(engine, extension_name)
    return engine, schema


__all__ = [
    "libpq_url",
    "DEFAULT_DB_URL",
    "ensure_schema",
    "engine_for",
    "get_engine",
    "platform_db_url",
    "normalize_extension_name",
    "require_named_driver",
    "session_for",
]
