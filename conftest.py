# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

# Root conftest — makes shared fixtures available to ALL test directories,
# including colocated extension tests in src/axiom/extensions/builtins/.
#
# Fixtures are defined in tests/conftest.py and re-exported here so that
# pytest discovers them regardless of which testpath a test lives under.

import contextlib
import os
import re
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest

from tests._isolation import REFUSING_DB_URL  # noqa: E402
from tests.conftest import *  # noqa: F401,F403,E402

_ROOT = Path(__file__).resolve().parent

_REFUSING_DB_URL = REFUSING_DB_URL

#: The same roots ``[tool.pytest.ini_options] pythonpath`` names. Kept in step
#: with it by ``tests/test_worktree_isolation.py``, which reads the toml rather
#: than trusting this list.
_SOURCE_ROOTS = (_ROOT / "src", _ROOT / "packages" / "axiom-tests" / "src")


def pytest_configure(config):
    """Make child processes import THIS worktree, not whichever one owns the install.

    ``pythonpath`` in ``pyproject.toml`` puts these roots on ``sys.path`` for
    the test session, so in-process tests correctly exercise the checkout they
    live in. A subprocess inherits ``os.environ`` and nothing else, so it
    resolves ``axiom`` through site-packages — which points at whichever
    worktree last ran ``pip install -e``. Every one of the 100-plus test files
    that spawns ``sys.executable`` was therefore testing that checkout instead
    of its own.

    That is a check that cannot fail, and worse, one that can fail for reasons
    with nothing to do with the code under test: a session editing the anchor
    worktree red-lights every other worktree's pre-push gate, which is how this
    was found.

    Setting ``PYTHONPATH`` here rather than in each test fixes all of them at
    once and needs no per-test discipline. It is set in ``os.environ`` so a
    child gets it whether or not the spawning test remembered to pass ``env``.
    """
    # git exports GIT_DIR and friends into the hooks it runs, and GIT_DIR beats
    # ``cwd=``: a test that commits in a scratch repo commits in the real one
    # instead (the "seed" / ``Test <test@example.com>`` commit, #532).
    # ``tests/conftest.py`` drops them in its own ``pytest_configure``, but that
    # hook is shadowed here by this one, and that file is not loaded at all
    # when a session collects only ``src/`` (the hook's narrowed selection), so
    # the drop must happen here too.
    for var in GIT_DISCOVERY_VARS:  # noqa: F405 — from tests.conftest
        os.environ.pop(var, None)

    roots = [str(p) for p in _SOURCE_ROOTS if p.is_dir()]
    if not roots:  # pragma: no cover — a source tree that is not there
        return
    existing = os.environ.get("PYTHONPATH", "")
    parts = roots + [p for p in existing.split(os.pathsep) if p and p not in roots]
    os.environ["PYTHONPATH"] = os.pathsep.join(parts)

    # The in-process path matters too when pytest is invoked in a way that does
    # not apply the ini setting (``python -m pytest`` from another directory,
    # some IDE runners). Idempotent, and ordered so the worktree wins.
    for root in reversed(roots):
        if root not in sys.path:
            sys.path.insert(0, root)

    # A test run must not write to the operator's capability series. The CLI
    # entry point and both MCP servers arm it at startup, and its default state
    # dir is the real ``~/.axi`` — so a suite that exercises those paths
    # appended test invocations to real usage. That is not just untidy: usage
    # is what removes a capability from the discovery block, so a test run
    # could hide a capability the person had never actually used. Observed
    # doing exactly that (four ``config.validate`` "uses", zero of them real).
    #
    # Set in ``os.environ`` so spawned subprocesses inherit it too. Tests that
    # exercise the series turn it back on with an explicit state dir.
    os.environ["AXIOM_CAPABILITY_TELEMETRY"] = "0"

    # `snapshot_before` guards risky operations (ext install, upgrade, secret
    # rotation) by snapshotting the user state dir -- which, absent
    # AXI_STATE_DIR, is the developer's real ~/.axi. A test that exercises one
    # of those operations must not write a snapshot there. Off for the
    # session; the snapshot tests turn it back on against a temp tree.
    os.environ["AXIOM_SNAPSHOT_BEFORE"] = "0"

    # The once-a-day "this node needs a newer client" check (axiom.infra.node_compat) asks the
    # bound node over the network the first time a read reaches it. Every test that drives a read
    # against an invented node would otherwise try to resolve that host. Off for the session; the
    # node-compat tests turn it back on with a fake node.
    os.environ["AXIOM_NO_NODE_COMPAT"] = "1"

    # The journal's API contribution starts live ingest (a bus subscription and a catch-up
    # ticker) in the process that builds the API router, which is the serving process. A test
    # that builds the router must not start it: a stray start left the singleton subscribed to
    # another test's bus and swallowing another extension's events into the wrong schema. The
    # journal acceptance tests start ingest themselves, on a bus and a schema they control.
    os.environ["AXIOM_JOURNAL_INGEST"] = "0"

    # And point the state dir somewhere disposable. Writes are off above, but
    # READS are not — the discovery block is deliberately independent of the
    # telemetry opt-out — so without this a test that builds an MCP server
    # renders a block from the developer's own ``~/.axi`` and its output varies
    # by machine and by what that person happened to run this week.
    os.environ.setdefault(
        "AXIOM_STATE_DIR", tempfile.mkdtemp(prefix="axiom-test-state-")
    )
    # ``AXIOM_STATE_DIR`` above is the capability series' own variable; the
    # path helpers (`get_user_state_dir`, `get_platform_state_dir`) read
    # ``AXI_STATE_DIR``. Isolating only the first left every store resolved
    # through the helpers pointed at the developer's real ``~/.axi``, in this
    # process and in every CLI subprocess a test spawned. That is how test
    # records reached the real TRIAGE queue: seven ``CANARY`` diagnoses sat in
    # front of every ``axi`` command on the maintainer's Mac (#1520). A test
    # that wants a particular state dir sets its own; one that redirects
    # ``HOME`` to exercise the default must ``delenv("AXI_STATE_DIR")`` too.
    if not os.environ.get("AXI_STATE_DIR") and not os.environ.get("PYTEST_XDIST_WORKER"):
        os.environ["AXI_TEST_CONTROLLER_STATE_DIR"] = tempfile.mkdtemp(prefix="axi-test-state-")
        os.environ["AXI_STATE_DIR"] = os.environ["AXI_TEST_CONTROLLER_STATE_DIR"]
    os.environ.setdefault(
        "AXI_STATE_DIR", tempfile.mkdtemp(prefix="axi-test-state-")
    )
    # One per xdist worker (#1425). The controller runs this first and every
    # worker inherits its environment, so the setdefault above left all workers
    # on ONE state dir. Foreign-credential values live in a single file there
    # (``secrets/foreign-values.json``), and two workers rewriting it at once
    # lost a write: a test read ``KeyError`` for the key it had just stored, a
    # different test each time, never alone. A worker replaces only the dir the
    # controller made for itself; one a person or CI chose is left alone.
    if os.environ.get("PYTEST_XDIST_WORKER") and os.environ.get(
        "AXI_STATE_DIR"
    ) == os.environ.get("AXI_TEST_CONTROLLER_STATE_DIR"):
        os.environ["AXI_STATE_DIR"] = tempfile.mkdtemp(
            prefix=f"axi-test-state-{os.environ['PYTEST_XDIST_WORKER']}-"
        )

    # The lane registry is resolved from HOME, not the state dir (``lane.skills.lanes_path``),
    # so isolating AXI_STATE_DIR left it pointed at the developer's real
    # ``~/.axi/local/lanes.json``. A heartbeat test that ran KEEL's lane tidy then released
    # 39 of the maintainer's real (finished) lanes. Every test gets a registry of its own; a
    # test that wants a particular one sets ``AXIOM_LANES_FILE`` itself.
    os.environ.setdefault(
        "AXIOM_LANES_FILE", str(Path(os.environ["AXI_STATE_DIR"]) / "local" / "lanes.json")
    )

    # And keep foreign-credential VALUES out of the developer's real keychain.
    #
    # `ForeignCredentialStore(tmp_path)` isolates only the metadata index. The
    # values go to `open_default_value_store`, which uses the darwin keychain
    # whenever one is available — so a test handed a `tmp_path` still wrote
    # into the live `axiom-secrets` namespace, beside this machine's actual
    # credentials.
    #
    # It showed up as a failure nobody could reproduce: green on its own, red
    # in the full suite, because parallel workers raced to delete-and-recreate
    # the SAME keychain item and the loser got "already exists". The entry then
    # outlived the run, so every later run started poisoned.
    #
    # `file` is the backend the dev/CI path already degrades to, and several
    # suites set it per-test. Setting it for the session means a test cannot
    # reach the real keychain by forgetting to. `setdefault`, so anyone
    # exercising a real backend open the provider directly, as the keychain
    # provider's own tests do under a throwaway `axiom-test-*` service.
    #
    # Assigned, NOT setdefault: a developer shell that exports a real backend
    # (the vault-agent setup exports `openbao`) would otherwise win, and the
    # suite would read and write that machine's real credential store.
    os.environ["AXIOM_FOREIGN_SECRETS_BACKEND"] = "file"
    # The configuration directory defaults to ``~/.axi/config``: the developer's real one, which holds
    # channel webhooks and the like. A notification test enabled a real Teams channel from it. Tests
    # get a disposable one; a test about configuration sets its own.
    os.environ.setdefault("AXIOM_CONFIG_DIR", tempfile.mkdtemp(prefix="axiom-test-config-"))

    # And pin the terminal width. `cli_format.table` asks the terminal when no
    # width is given, which is right for a person and wrong for an assertion:
    # without this, the same table test passes in an 80-column window and fails
    # in a 120-column one, on the developer's machine only. Same class as
    # FORCE_COLOR, which reddened five tests CI never saw.
    os.environ.setdefault("COLUMNS", "80")

    # And never let a test reach the developer's live database or action ledger by default.
    #
    # With ``AXIOM_DB_URL`` unset, every store falls back to the platform default address, which on a
    # developer's machine is their running local stack with real data in it. Tests that forgot to bind a
    # seam have written fragments, ledger rows and schemas there (three separate times in one week, each
    # found afterwards). So when the person has NOT chosen a database, point the process at an address that
    # refuses connections: a test that forgot fails loudly instead of writing to real data. An explicit
    # ``AXIOM_DB_URL`` (CI's service container, a developer's chosen scratch server) is honoured untouched.
    # The ``real_postgres`` fixtures still reach the server, through ``_postgres_candidate_url`` below.
    if not os.environ.get("AXIOM_DB_URL"):
        os.environ["AXIOM_DB_URL"] = _REFUSING_DB_URL
    # The action ledger is append-only and HMAC-chained: a stray row can never be removed. Default it to a
    # file inside the test state dir; the few tests that exercise the database backend set it themselves.
    os.environ.setdefault("AXIOM_ACTION_LEDGER_BACKEND", "jsonl")

@pytest.fixture(autouse=True)
def _no_ambient_credentials(monkeypatch):
    """No test's answer may depend on the developer's shell.

    `ProcessEnvProbe` reports credential material held in THIS process's
    environment — which, under pytest, is whatever the person running the
    suite happens to export. A real `ANTHROPIC_API_KEY` in a maintainer's
    shell silently added a finding to every discovery test, so two vault
    sweep tests counted one credential on CI and two on a laptop.

    Stripped for every test rather than in the handful that noticed: a test
    whose subject is the environment passes or fails for reasons that are
    not in the repository, and the next one written will not know to guard.
    A test that WANTS a credential in the environment sets one itself.
    """
    from axiom.extensions.builtins.secrets.discovery.matchers import match_text

    for key, value in list(os.environ.items()):
        if value and match_text(value):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _project_settings_stay_off_the_checkout(tmp_path_factory, monkeypatch):
    """Project-scope settings never land in the checkout the tests run from.

    ``SettingsStore().set(key, value)`` writes to the *project* file by default, which is
    ``<checkout>/.axi/settings.toml``. A test that flipped ``autonomy.enabled`` on left that file behind,
    so every later test in the checkout (and the checkout itself) read autonomy as ON, and a chaos test
    that asserts damaged settings read as the restrictive value failed for a reason nowhere near its
    subject. Every test gets a private project settings path; a test about project scope points it
    where it wants with its own ``monkeypatch``.
    """
    try:
        from axiom.extensions.builtins.settings import store
    except Exception:  # noqa: BLE001 - a broken import is another test's failure, not this fixture's
        yield
        return
    monkeypatch.setattr(
        store, "_PROJECT_SETTINGS_PATH", tmp_path_factory.mktemp("project-settings") / "settings.toml"
    )
    yield


@pytest.fixture(autouse=True)
def _each_test_starts_without_an_account_store():
    """The gate's account store is process-wide, and a session now consults it.

    A session is refused once its account is removed or disabled (webauth
    ``_account_still_admits``), checked against the store a process installed.
    Building the gate's router installs one, so without this a test that only
    built a router would leave a store behind and every later test's session
    for an account it never added would be refused, depending on test order.
    """
    yield
    try:
        from axiom.webauth.users import reset_user_store_for_tests
    except Exception:  # noqa: BLE001 - a broken import is another test's failure, not this fixture's
        return
    reset_user_store_for_tests()


@pytest.fixture(autouse=True)
def _each_test_starts_without_a_bound_session():
    """``set_session`` has no matching unbind, and the session id lives in a context variable
    that outlasts the test on its worker.

    ``tests/infra/test_logging.py`` set one and never cleared it, so a later test on the same
    xdist worker that expects ``anonymous`` (the bridge's "the id does not outlive the
    request") failed or passed depending on which tests the worker had run. CI failed on it
    on 2026-11-23. Every test starts and ends with no session bound.

    The trace id is the same kind of context variable and leaked the same way: the same file's
    ``new_trace()`` tests left one bound, and a later logbook test on that worker sealed it into
    its records as ``operation.trace_id`` and no longer matched its goldens (CI, 2026-12-17).
    Every test starts and ends with no trace bound either.
    """
    def _clear():
        try:
            from axiom.infra import trace

            trace.set_session("")
            trace.set_trace("")
        except Exception:  # noqa: BLE001 - a broken import is another test's failure, not this fixture's
            return

    _clear()
    yield
    _clear()


@pytest.fixture(autouse=True)
def _each_test_reads_its_own_channel_roles():
    """The channel listing keeps a site's roles in the process for a configured period.

    Two tests that serve different readings under one site name would otherwise see each
    other's roles, depending on which ran first on the worker. Only when the module is
    already imported: this fixture must not import the data platform into every test.
    """
    import sys

    def _clear():
        mod = sys.modules.get("axiom.extensions.builtins.data_platform.skills.friendly")
        if mod is not None:
            mod.reset_role_cache()

    _clear()
    yield
    _clear()


@pytest.fixture(autouse=True)
def _each_test_owns_its_recipient_preferences(monkeypatch):
    """``send()`` reads the process-wide recipient preference store (#2134, #1940).

    ``default_store()`` caches whatever it first resolved: the machine's database when one
    answers, or a store whose engine another test later disposed. Every test after that, on the
    same xdist worker, then sent through it and the send failed with ``OperationalError``
    depending on which tests the worker had run before. A fresh in-memory store per test makes
    what a send resolves a property of the test, not of the worker's history. A test that
    pins its own store (``set_default_store``) does so after this runs and wins.
    """
    try:
        from axiom.extensions.builtins.notifications import preferences
    except Exception:  # noqa: BLE001 - a broken import is another test's failure, not this fixture's
        yield
        return
    monkeypatch.setattr(preferences, "_DEFAULT_STORE", preferences.InMemoryRecipientPreferenceStore())
    yield


@pytest.fixture(autouse=True)
def _availability_ledgers_are_per_test(monkeypatch, tmp_path):
    """Boots and changes a test "records" must not land in this machine's real
    ledgers.

    ADR-182 attributes a node's downtime to Axiom when it overlaps a recorded
    change, and to power when a boot has no clean stop before it, so a test run
    that wrote fake updates or boots there would misattribute every outage on
    the developer's machine.
    """
    monkeypatch.setenv("AXI_BOOT_LEDGER", str(tmp_path / "boots.jsonl"))
    monkeypatch.setenv("AXI_CHANGE_LEDGER", str(tmp_path / "changes.jsonl"))


@pytest.fixture(autouse=True)
def _memory_layer_on_an_in_memory_seam():
    """The memory layer's runtime store is Postgres (ADR-174); tests run on a seam.

    Every test gets a fresh in-memory SQLite session provider for the ledger and
    concept graph, and a SQLite factory for the recall corpus, so nothing needs a
    server and nothing leaks between tests. SQLite is allowed here and nowhere
    else. A test that wants the real database binds it itself (see
    ``tests/memory/test_pg_ledger.py``); ``reset_provider`` in its teardown also
    clears this one.
    """
    import contextlib

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from axiom.infra.tasks.models import Base as TasksBase
    from axiom.infra.tasks.store import seam as tasks_seam
    from axiom.memory import pg_store, stores
    from axiom.memory.pg_models import Base

    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    TasksBase.metadata.create_all(engine)
    factory = sessionmaker(engine)

    @contextlib.contextmanager
    def provider():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    def sqlite_recall(base):
        from axiom.rag.sqlite_store import SQLiteRAGStore

        return SQLiteRAGStore(f"sqlite:///{base / 'recall.db'}")

    from axiom.extensions.builtins.classroom.classroom_local_index import seam as classroom_seam
    from axiom.rag import store_factory

    @contextlib.contextmanager
    def refuse():
        # The classroom index is Postgres full-text search; no SQLite stand-in tests the same thing.
        # Falling through to the default address would write to whatever database is running there
        # (a developer's local stack), so a test that needs the index must ask for ``real_postgres``.
        raise RuntimeError(
            "this test uses the classroom search index, which needs a real Postgres: "
            "request the real_postgres fixture"
        )
        yield  # pragma: no cover

    pg_store.set_provider(provider)
    tasks_seam.set_provider(provider)
    classroom_seam.set_provider(refuse)
    stores.set_recall_factory(sqlite_recall)
    store_factory.allow_sqlite_for_tests(True)
    yield
    store_factory.allow_sqlite_for_tests(False)
    classroom_seam.reset_provider()
    tasks_seam.reset_provider()
    pg_store.reset_provider()
    stores.set_recall_factory(None)
    engine.dispose()


# CREATE/DROP DATABASE cannot take a bound parameter. The name is minted in
# this process; anything else is refused before it can reach the statement.
_TEST_DB_NAME = re.compile(r"^axiom_test_[0-9]+_[0-9a-f]{8}$")


def checked_test_database_name(name: str) -> str:
    """Return ``name`` when it is one this fixture minted."""
    if not _TEST_DB_NAME.fullmatch(name or ""):
        raise RuntimeError(f"refusing to create or drop a database named {name!r}")
    return name


def _postgres_candidate_url() -> str:
    from axiom.infra.db import DEFAULT_DB_URL

    candidates = [os.environ.get(v, "") for v in ("AXIOM_PG_TEST_URL", "AXIOM_DB_URL")]
    candidates = [c for c in candidates if c != _REFUSING_DB_URL]  # the guard is not a server to use
    url = next((c for c in candidates if c.startswith("postgresql")), DEFAULT_DB_URL)
    return url.replace("postgresql://", "postgresql+psycopg2://", 1)


@contextlib.contextmanager
def _temporary_postgres_database():
    """Create a throwaway database on the reachable server and drop it afterwards.

    Tests that need a real Postgres never touch the server's own database: a developer's local
    stack has real data in it, and a test run must not add rows or schemas there. The server is
    whichever ``AXIOM_PG_TEST_URL`` / ``AXIOM_DB_URL`` / default DSN names. Locally the test skips
    when none is reachable; on CI it fails, because a skipped test cannot fail and this is the
    coverage that proves the production store works.
    """
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    base = make_url(_postgres_candidate_url())
    name = f"axiom_test_{os.getpid()}_{uuid4().hex[:8]}"
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as connection:
            checked = checked_test_database_name(name)
            # nosemgrep: avoid-sqlalchemy-text -- checked matches axiom_test_<pid>_<8 hex>; a database name cannot be bound
            connection.execute(text(f'CREATE DATABASE "{checked}"'))
    except Exception as exc:  # noqa: BLE001
        message = f"Postgres not reachable or cannot create a test database: {exc}"
        if os.environ.get("CI"):
            pytest.fail(message)
        pytest.skip(message)
    scratch = base.set(database=name)
    try:
        own = create_engine(scratch, isolation_level="AUTOCOMMIT")
        with own.connect() as connection:
            connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        own.dispose()
    except Exception:  # noqa: BLE001
        pass  # tests that need pgvector will say so; the memory ledger does not
    admin.dispose()  # do not hold a connection across a long session: the server drops idle ones
    try:
        yield scratch.render_as_string(hide_password=False)
    finally:
        closer = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
        try:
            with closer.connect() as connection:
                checked = checked_test_database_name(name)
                # nosemgrep: avoid-sqlalchemy-text -- checked matches axiom_test_<pid>_<8 hex>; a database name cannot be bound
                connection.execute(text(f'DROP DATABASE IF EXISTS "{checked}" WITH (FORCE)'))
        finally:
            closer.dispose()


@pytest.fixture(scope="session")
def _scratch_postgres_url():
    """One throwaway database per session (and per xdist worker), shared by its tests."""
    with _temporary_postgres_database() as url:
        yield url


@pytest.fixture
def fresh_postgres(monkeypatch):
    """A throwaway database for ONE test, for tests whose subject is global to the database
    (a health report over every corpus, say) and so cannot share the session's."""
    with _temporary_postgres_database() as url:
        monkeypatch.setenv("AXIOM_DB_URL", url)
        yield url


@pytest.fixture
def real_postgres(monkeypatch, _scratch_postgres_url):
    """A real Postgres for tests that cross a process boundary or prove the migration.

    A subprocess (an MCP server over stdio, a CLI) cannot see the in-process seam, so it
    needs a database. This binds the session's throwaway database (see
    ``_scratch_postgres_url``), so nothing else on the server is touched. Locally the test
    skips when no server is reachable; **on CI it fails instead**, because a skipped test
    cannot fail and this is the coverage that proves the production store works. Binding it
    unbinds the default seam and the SQLite recall factory for this test.
    """
    from axiom.extensions.builtins.classroom.classroom_local_index import seam as classroom_seam
    from axiom.infra.tasks.store import seam as tasks_seam
    from axiom.memory import pg_store, stores

    monkeypatch.setenv("AXIOM_DB_URL", _scratch_postgres_url)
    pg_store.reset_provider()
    tasks_seam.reset_provider()
    classroom_seam.reset_provider()
    stores.set_recall_factory(None)
    yield _scratch_postgres_url
