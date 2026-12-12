# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A gold read is about one site unless somebody asked for more.

The defect (2026-12-09): a signed-in person asked the web chat a question, the model
called ``data.series`` with a filter naming a feed and a channel and no site, and the
read covered every tenant on the node. The person's account named no site, so the
session reached ``tenant_scope()`` as an operator would, and ``scope_clause`` added
no site predicate. Two harms from one omission: another tenant's rows were in reach,
and on a large readings table the planner chose an index on the channel alone and the
one-day series timed out, where ``site = '<own site>'`` uses the reading-identity index.

TS-1  a web person is held to their site for the whole turn, tools included
TS-2  an operator's read that names no site reads the node's home site; ``site='*'`` widens
TS-3  a site-bound caller naming another site is still refused
TS-4  the answer's ``method`` says which site it read
TS-5  every generic gold read takes its site from one function

The SQL is captured from a recording cursor, so these run without a database; the
real-database proof for held credentials is
``data_platform/tests/test_a_site_bound_credential_reads_only_its_site_in_gold.py``.
"""

from __future__ import annotations

import json
import logging

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from axiom.extensions.builtins.data_platform import gold_query as gq
from axiom.extensions.builtins.data_platform import table_door as td
from axiom.extensions.builtins.data_platform.skills import gold
from axiom.infra import site_authority as sa
from axiom.infra.principal import PrincipalContext
from axiom.infra.skills import SkillContext, SkillRegistry, SkillResult

HOME = "site-a"
OTHER = "site-b"
FILTER = "feed = 'f1' and channel = 'c1'"

_COLS = [
    ("site", "text"), ("feed", "text"), ("channel", "text"), ("role", "text"),
    ("unit", "text"), ("value", "double precision"), ("ts", "timestamp with time zone"),
    ("rows", "bigint"),
]


class RecordingCursor:
    """Answers the column lookup, returns nothing else, and keeps every statement."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list]] = []
        self._last = ""

    def execute(self, sql, params=None):
        self._last = " ".join(str(sql).split())
        self.calls.append((self._last, list(params or [])))

    def fetchall(self):
        return list(_COLS) if "information_schema" in self._last else []

    def fetchone(self):
        return None

    def reads(self) -> list[tuple[str, list]]:
        """The statements that read rows (not the column lookup)."""
        return [(s, p) for s, p in self.calls if "information_schema" not in s]


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("AXIOM_SITE", HOME)
    monkeypatch.delenv("AXIOM_HOME_SITES", raising=False)
    monkeypatch.delenv("AXIOM_SERVED_SITES", raising=False)
    monkeypatch.delenv("AXIOM_SITE_IDENTITIES", raising=False)
    monkeypatch.setenv("AXIOM_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(gold, "_GUARD", None)
    sa._reset_default_site_context()
    yield
    sa._reset_default_site_context()


@pytest.fixture
def cursor(monkeypatch):
    """Every gold verb's query runs on one recording cursor, skipping only the connection."""
    cur = RecordingCursor()

    def run(params, ctx, fn, **_kw):
        try:
            return SkillResult(ok=True, value=fn(cur))
        except gq.GoldQueryError as exc:
            return SkillResult(ok=False, errors=[str(exc)])

    monkeypatch.setattr(gold, "_run", run)
    return cur


def _ctx(tmp_path, handle="@op:site-a") -> SkillContext:
    return SkillContext(
        registry=SkillRegistry(), state_dir=tmp_path, logger=logging.getLogger("t"),
        principal=PrincipalContext(handle=handle), surface="mcp",
    )


def _series(tmp_path, **extra):
    return gold.series(
        {"table": "signals", "column": "value", "bucket": "1 hour", "time_column": "ts",
         "filter": FILTER, **extra},
        _ctx(tmp_path),
    )


def _site_params(sql: str, params: list) -> list:
    """The values bound to a ``"site" = %s`` / ``"site" IN (...)`` predicate in ``sql``."""
    if '"site" = %s' not in sql and '"site" IN (' not in sql:
        return []
    return [p for p in params if p in (HOME, OTHER)]


class bound:
    def __init__(self, site, *, every_site=False):
        self.site, self.every_site = site, every_site

    def __enter__(self):
        self._tok = sa.bind_caller_site(self.site, every_site=self.every_site)

    def __exit__(self, *exc):
        sa.unbind_caller_site(self._tok)


# ------------------------------------------------------------------- TS-1: the web person


@pytest.fixture
def web(monkeypatch, tmp_path, cursor):
    """The chat API behind the platform's real authz middleware and session resolver.

    The turn runner stands in for the model: it calls ``data.series`` from inside the
    turn's worker thread, which is where the chat loop runs its tools.
    """
    from axiom.extensions.builtins.chat import api
    from axiom.extensions.builtins.chat.db_models import Base
    from axiom.extensions.builtins.http.authz_hook import build_authz_hook, build_session_resolver
    from axiom.extensions.builtins.http.middleware import MiddlewareConfig, install_middleware
    from axiom.governance import Decision, Verdict
    from axiom.webauth.keys import reset_key_store_for_tests

    reset_key_store_for_tests()
    monkeypatch.delenv("AXIOM_VARIANT", raising=False)
    monkeypatch.setenv("AXIOM_VARIANTS_CONFIG", str(tmp_path / "none.toml"))
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool, future=True)
    Base.metadata.create_all(engine)
    api.set_test_engine(engine)
    seen: dict = {}

    def runner(session, content, render, *, tenant_id=None):
        seen["scope"] = sa.tenant_scope()
        seen["result"] = gold.series(
            {"table": "signals", "column": "value", "bucket": "1 hour", "time_column": "ts",
             "filter": FILTER},
            _ctx(tmp_path, handle="@person:gate"),
        )
        return "done"

    api.set_turn_runner(runner)
    hook = build_authz_hook(
        resolve_principal=build_session_resolver(),
        decide_fn=lambda env: Verdict.from_decision(Decision.PERMIT, "ok", "rcpt"),
    )
    app = FastAPI()
    install_middleware(app, MiddlewareConfig(authz=hook))
    router = APIRouter(prefix="/api/v1")
    api.register_routes(router, subpath="/chat")
    app.include_router(router)
    client = TestClient(app)
    try:
        yield client, seen
    finally:
        api.set_test_engine(None)
        api.reset_turn_runner()
        engine.dispose()
        reset_key_store_for_tests()


def _sign_in(client, *, site):
    from axiom.webauth import User, issue_session_token
    from axiom.webauth.session import session_cookie_name

    user = User(user_id="person-1", email="person@example.org", roles=("viewer",), site=site)
    client.cookies.set(session_cookie_name(), issue_session_token(user, issuer="http://testserver"))


def _turn(client):
    cid = client.post("/api/v1/chat/conversations", json={}).json()["id"]
    reply = client.post(f"/api/v1/chat/conversations/{cid}/messages", json={"content": "the series"})
    assert reply.status_code == 200, reply.text
    frames = [json.loads(line[6:]) for line in reply.text.splitlines() if line.startswith("data: ")]
    assert not any("error" in f for f in frames), frames


@pytest.mark.acceptance("TS-1")
def test_ts_1_a_web_person_whose_account_names_a_site_reads_that_site_in_a_turn(web, cursor):
    client, seen = web
    _sign_in(client, site=OTHER)
    _turn(client)
    assert seen["scope"] == OTHER
    assert seen["result"].ok, seen["result"].errors
    (sql, params), *_ = cursor.reads()
    assert _site_params(sql, params) == [OTHER], sql


@pytest.mark.acceptance("TS-1")
def test_ts_1_a_web_person_whose_account_names_no_site_is_held_to_the_home_site(web, cursor):
    """The production case: an account with no site means this node's own site
    (``User.site``: "None = the node's default site"), never every site."""
    client, seen = web
    _sign_in(client, site=None)
    _turn(client)
    assert seen["scope"] == HOME, "held, as a credential is, not merely defaulted"
    assert seen["result"].ok, seen["result"].errors
    (sql, params), *_ = cursor.reads()
    assert _site_params(sql, params) == [HOME], sql


# --------------------------------------------------------------- TS-2: the operator's default


@pytest.mark.acceptance("TS-2")
def test_ts_2_an_operators_read_naming_no_site_reads_the_home_site(tmp_path, cursor):
    r = _series(tmp_path)
    assert r.ok, r.errors
    (sql, params), *_ = cursor.reads()
    assert _site_params(sql, params) == [HOME], sql


@pytest.mark.acceptance("TS-2")
def test_ts_2_every_site_is_read_only_when_asked_for(tmp_path, cursor):
    r = _series(tmp_path, site="*")
    assert r.ok, r.errors
    for sql, params in cursor.reads():
        assert _site_params(sql, params) == [], sql
    assert "every site" in r.value["provenance"]["method"]


@pytest.mark.acceptance("TS-2")
def test_ts_2_an_operator_naming_a_site_in_the_filter_reads_that_site_only(tmp_path, cursor):
    r = _series(tmp_path, filter=f"site = '{OTHER}' and {FILTER}")
    assert r.ok, r.errors
    (sql, params), *_ = cursor.reads()
    assert _site_params(sql, params) == [OTHER], "the home default must not be ANDed on"


@pytest.mark.acceptance("TS-2")
def test_ts_2_an_owner_grant_without_a_named_site_also_reads_the_home_site(tmp_path, cursor):
    with bound(OTHER, every_site=True):
        r = _series(tmp_path)
    assert r.ok, r.errors
    (sql, params), *_ = cursor.reads()
    assert _site_params(sql, params) == [HOME], sql


# ---------------------------------------------------------------- TS-3: still refused


@pytest.mark.acceptance("TS-3")
def test_ts_3_a_site_bound_caller_naming_another_site_is_refused(tmp_path, cursor):
    with bound(HOME):
        in_filter = _series(tmp_path, filter=f"site = '{OTHER}' and {FILTER}")
        as_argument = _series(tmp_path, site=OTHER)
        every = _series(tmp_path, site="*")
    for r in (in_filter, as_argument, every):
        assert not r.ok
        assert HOME in r.errors[0], r.errors
    assert OTHER in in_filter.errors[0] and OTHER in as_argument.errors[0]
    assert cursor.reads() == [], "refused before any row was read"


# ---------------------------------------------------------------- TS-4: provenance


@pytest.mark.acceptance("TS-4")
def test_ts_4_the_method_names_the_site_read_and_why(tmp_path, cursor):
    home = _series(tmp_path)
    every = _series(tmp_path, site="*")
    with bound(OTHER):
        held = _series(tmp_path)
    assert f"site = {HOME!r}" in home.value["provenance"]["method"]
    assert "home site" in home.value["provenance"]["method"]
    assert f"site = {OTHER!r}" in held.value["provenance"]["method"]
    assert "held to the credential's site" in held.value["provenance"]["method"]
    assert "every site" in every.value["provenance"]["method"]


# ------------------------------------------------------------------ TS-5: one function


def _verbs(tmp_path):
    ctx = _ctx(tmp_path)
    return {
        "aggregate": lambda **x: gold.aggregate(
            {"table": "signals", "column": "value", "fn": "count", "filter": FILTER, **x}, ctx),
        "series": lambda **x: _series(tmp_path, **x),
        "compare": lambda **x: gold.compare({"role": "temperature", "bucket": "1 hour", **x}, ctx),
        "roles": lambda **x: gold.roles({**x}, ctx),
    }


@pytest.mark.acceptance("TS-5")
@pytest.mark.parametrize("verb", ["aggregate", "series", "compare", "roles"])
def test_ts_5_every_generic_gold_read_defaults_to_the_home_site(tmp_path, cursor, verb):
    call = _verbs(tmp_path)[verb]
    r = call()
    assert r.ok, r.errors
    reads = cursor.reads()
    assert reads and all(_site_params(s, p) == [HOME] for s, p in reads), reads
    cursor.calls.clear()
    wide = call(site="*")
    assert wide.ok, wide.errors
    assert all(_site_params(s, p) == [] for s, p in cursor.reads())


def _relation():
    cols = {n: td.ColumnInfo(n, t, n in ("site", "ts")) for n, t in _COLS}
    return td.Relation(table="signals", oid=1, columns=cols, indexes=(), key=(),
                       estimated_rows=None, hypertable=False)


def _table_spec(where=None):
    from axiom.extensions.builtins.scidisplay import table_spec as ts

    doc = {
        "schema_version": "2.0", "kind": "rows", "title": "Readings",
        "source": {"type": "verb", "verb": "data.table", "args": {"dataset": "signals"}},
        "columns": [{"id": "ts", "label": "Time", "sortable": True, "type": "time"},
                    {"id": "site", "label": "Site", "sortable": True},
                    {"id": "value", "label": "Value", "sortable": True}],
        "window": {"offset": 0, "limit": 50, "cursor": None},
    }
    if where:
        doc["filter"] = {"where": where}
    return ts.parse_document(doc)


@pytest.mark.acceptance("TS-5")
def test_ts_5_the_table_door_takes_the_same_rule(tmp_path):
    """``data.table`` and ``data.profile`` build their SQL in ``table_door.build_query``."""
    scope = gold._site_read({})
    q = td.build_query(_relation(), _table_spec(), site_scope=scope)
    assert '"site" = %s' in " ".join(q.where) and HOME in q.params
    assert any("home site" in d for d in q.described)

    named = td.build_query(_relation(), _table_spec([{"column": "site", "op": "eq", "value": OTHER}]),
                           site_scope=scope)
    assert HOME not in named.params and OTHER in named.params

    wide = td.build_query(_relation(), _table_spec(), site_scope=gold._site_read({"site": "*"}))
    assert HOME not in wide.params and any("every site" in d for d in wide.described)


@pytest.mark.acceptance("TS-5")
def test_ts_5_the_gold_verbs_read_the_site_through_one_function():
    """No verb asks ``tenant_scope`` itself: the one resolver is ``gold._site_read``."""
    import inspect

    source = inspect.getsource(gold)
    assert source.count("tenant_scope(") == 1, "only _site_scope reads the credential directly"
    for verb in ("aggregate", "series", "compare", "roles", "table", "profile"):
        body = inspect.getsource(getattr(gold, verb))
        assert "_site_read(params)" in body, f"{verb} builds its own site scope"
