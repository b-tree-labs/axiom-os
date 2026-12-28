# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""One routine path from a promoted kit verb to a chat tool and a "/" command.

A promoted verb was a named chat tool only on a bound install; an unbound node offered the generic
``data__kit_verbs`` / ``data__kit_verb`` pair, so a question a site had promoted was answered by a
model guessing at a name. Every node now offers each promoted verb the reader may run as a tool of
its own name, through one function (``promoted_verbs.promoted_verb_tools``) that the bound path,
the unbound path and the command catalog all read. The verbs come from the ``data.kit_verbs`` skill,
so a site-held credential sees its own site's verbs and nobody else's (``kit_promotion._held``).

The catalog half is spec-chat-command-catalog-and-predicted-cards.md: ``GET /api/v1/chat/commands``
(SC-1.1 to SC-1.4) and dispatch of a ``/name args`` message without the model (SC-3.1, SC-3.2).
The registry, the kit registry's rows and the clock are seams here; GUARD, the identity gate, the
credential hold, prefill and the chat API are the real ones.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from axiom.extensions.builtins.chat import api, bound_tools, command_catalog, promoted_verbs
from axiom.extensions.builtins.chat import tools as chat_tools
from axiom.extensions.builtins.chat.db_models import Base
from axiom.extensions.builtins.data_platform.kit import host
from axiom.infra import authority, serving_mode, site_authority
from axiom.infra.orchestrator.actions import ActionCategory
from axiom.infra.skills import SkillRegistry, SkillResult, SkillSpec

SITE, OTHER = "site-a", "site-b"
ROWS = [
    {"site": SITE, "name": "rise_by_day", "object": "daily_stats",
     "description": "Average rise across the rig for each day since a date, in degC.",
     "params": {"since": {"type": "date", "default": "2026-09-01", "description": "First day."}},
     "menu": {"label": "Rise by day", "group": "Rig",
              "example": {"title": "Since 1 November", "params": {"since": "2026-11-01"}}}},
    {"site": OTHER, "name": "their_view", "object": "x", "description": "Another site's question.",
     "params": {}, "menu": {}},
]


class _Settings:
    def get(self, key, default=None):
        return default


class _Receipts:
    """A receipt sink that counts what GUARD wrote."""

    def __init__(self):
        self.rows = []

    def __call__(self):
        sink = self

        class _S:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def add(self, row):
                sink.rows.append(row)

            def commit(self):
                pass

        return _S()


def _ok(params, ctx):  # noqa: ARG001
    return SkillResult(ok=True, value={"echo": dict(params)})


def _demo_registry() -> SkillRegistry:
    reg = SkillRegistry()
    for spec in (
        SkillSpec(name="demo.latest", fn=_ok, description="The newest value. More words.",
                  inputs={"channel": "str", "day": "date", "start": "datetime", "end": "datetime"},
                  surfaces=("cli", "agent_tool"), side_effects=False, risk="read"),
        SkillSpec(name="demo.show", fn=_ok, description="Show one thing.", inputs={"what": "str"},
                  surfaces=("mcp",), side_effects=False, risk="read",
                  allowed_principals=("@*:gate",)),
        SkillSpec(name="demo.write", fn=_ok, description="Change a thing.", surfaces=("agent_tool",),
                  side_effects=True, risk="reversible-write"),
        SkillSpec(name="demo.cli_only", fn=_ok, description="Terminal only.", surfaces=("cli",),
                  side_effects=False, risk="read"),
    ):
        reg.register_skill(spec, mutating=spec.side_effects is not False)
    return reg


@pytest.fixture
def node(tmp_path, monkeypatch):
    """An unbound node holding a kit registry with two sites' verbs."""
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path))
    monkeypatch.delenv(serving_mode.SAMPLE_DATA_ENV, raising=False)
    monkeypatch.delenv("AXIOM_SERVED_SITES", raising=False)
    monkeypatch.setattr("axiom.extensions.builtins.settings.store.SettingsStore", _Settings)
    monkeypatch.setattr(chat_tools, "_node_database_reachable", lambda: True)
    monkeypatch.setattr(chat_tools, "_skill_registry", _demo_registry)
    ran = []
    monkeypatch.setattr(host, "list_verbs", lambda dsn, *, site: [
        dict(r) for r in ROWS if site is None or r["site"] == site])

    def run(dsn, *, site, name, params=None):
        ran.append((site, name, dict(params or {})))
        return [{"day": "2026-11-01", "rise": 1.5, "unit": "degC"}]

    monkeypatch.setattr(host, "run_registered_verb", run)
    receipts = _Receipts()
    authority._reset_default_tool_context()
    authority.default_tool_context().session_factory = receipts
    promoted_verbs.reset_cache()
    bound_tools.reset_cache()
    yield SimpleNamespace(ran=ran, receipts=receipts)
    authority._reset_default_tool_context()
    promoted_verbs.reset_cache()


@pytest.fixture
def as_site_a():
    token = site_authority.bind_caller_site(SITE)
    yield
    site_authority.unbind_caller_site(token)


# ---- 1. every node offers each promoted verb as its own tool ---------------------------------


def test_an_unbound_node_offers_each_promoted_verb_the_reader_may_read_as_its_own_tool(node, as_site_a):
    offered = chat_tools.get_all_tools()
    assert "rise_by_day" in offered
    assert "their_view" not in offered, "a site-held reader never sees another site's verb"
    tool = offered["rise_by_day"]
    assert tool.description.startswith(ROWS[0]["description"])
    assert tool.category == ActionCategory.READ
    assert tool.parameters["properties"]["since"]["format"] == "date"


def test_running_that_tool_runs_the_verb_held_to_the_readers_site(node, as_site_a):
    result = chat_tools.execute_tool("rise_by_day", {"since": "2026-11-01"})
    assert result["ok"] is True, result
    assert node.ran == [(SITE, "rise_by_day", {"since": "2026-11-01"})]


def test_bound_and_unbound_build_promoted_verb_tools_with_one_function(node, as_site_a, monkeypatch):
    local = chat_tools.get_all_tools()["rise_by_day"]
    monkeypatch.setattr(bound_tools, "_target",
                        lambda: SimpleNamespace(site=SITE, face_url="https://node.example.org"))
    monkeypatch.setattr(bound_tools, "_add_served_reads", lambda found: None)
    seen = []
    real = promoted_verbs.promoted_verb_tools

    def counted(source):
        seen.append(source)
        return real(source)

    monkeypatch.setattr(promoted_verbs, "promoted_verb_tools", counted)
    bound_tools.reset_cache()
    found = bound_tools.bound_tools()
    assert seen == [bound_tools.TOOL_SOURCE_BOUND], "the bound path reads the shared function"
    bound = found.tools["rise_by_day"]
    assert (bound.description, bound.parameters) == (local.description, local.parameters)
    assert found.kit_verbs == {"rise_by_day": "rise_by_day"}


# ---- 2. the command catalog ------------------------------------------------------------------


def _client(principal: str, site: str | None):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool, future=True)
    Base.metadata.create_all(engine)
    api.set_test_engine(engine)
    router = APIRouter(prefix="/api/v1")
    api.register_routes(router, subpath="/chat")
    app = FastAPI()

    @app.middleware("http")
    async def gate(request: Request, call_next):  # the authz seam: verified handle + site
        request.state.principal = principal
        token = site_authority.bind_caller_site(site)
        try:
            return await call_next(request)
        finally:
            site_authority.unbind_caller_site(token)

    app.include_router(router)
    return TestClient(app)


def _names(body):
    return {c["name"] for c in body["commands"]}


def test_SC_1_1_the_catalog_is_the_registry_filter_plus_the_readers_promoted_verbs(node):
    """Read skills on agent_tool or mcp that admit the reader, and the reader's site's verbs."""
    reg = _demo_registry()
    for principal in ("@op:local", "@reader:gate"):
        body = _client(principal, SITE).get("/api/v1/chat/commands").json()
        from axiom.extensions.builtins.mcp.identity_gate import DEFAULT_PATTERNS, principal_admitted

        expected = {
            "/" + name.split(".", 1)[1] for name, spec in reg.specs().items()
            if spec.effective_risk == "read" and {"agent_tool", "mcp"} & set(spec.surfaces or ())
            and principal_admitted(principal, tuple(spec.allowed_principals or DEFAULT_PATTERNS))
        }
        # /help and /commands are the registry's own web commands (what can I do here).
        assert _names(body) == expected | {"/rise_by_day", "/help", "/commands"}, principal
    assert "/write" not in _names(body) and "/cli_only" not in _names(body)


def test_SC_1_1_a_kit_verb_entry_carries_its_menu_params_and_template(node):
    body = _client("@reader:gate", SITE).get("/api/v1/chat/commands").json()
    entry = next(c for c in body["commands"] if c["name"] == "/rise_by_day")
    assert entry["kind"] == "kit_verb" and entry["target"] == f"{SITE}/rise_by_day"
    assert (entry["title"], entry["group"], entry["risk"]) == ("Rise by day", "Rig", "read")
    assert entry["examples"] == [{"title": "Since 1 November", "params": {"since": "2026-11-01"}}]
    assert entry["params_schema"]["properties"]["since"]["format"] == "date"
    assert entry["template"] == "/rise_by_day {{since}}"
    assert set(entry["defaults"]) == set(entry["default_sources"]) == {"since"}


def test_SC_1_2_a_reader_guard_refuses_does_not_see_it_and_listing_writes_no_receipt(node):
    from axiom.extensions.builtins.authz.rules import Rule
    from axiom.governance.intent import IntentPattern
    from axiom.governance.resource import ResourcePattern

    before = len(node.receipts.rows)
    admitted = _names(_client("@op:local", SITE).get("/api/v1/chat/commands").json())
    assert "/latest" in admitted, "negative control: an admitting reader sees it"
    authority.default_tool_context().add_rule(Rule(
        name="deny_latest", intent_pattern=IntentPattern("tool.*"), actor_pattern="*",
        resource_pattern=ResourcePattern("tool://demo__latest"), disposition="deny"))
    refused = _names(_client("@op:local", SITE).get("/api/v1/chat/commands").json())
    assert "/latest" not in refused and "/rise_by_day" in refused
    assert len(node.receipts.rows) == before, "listing is a hint, not a decision: no receipt"


def test_SC_1_3_another_sites_verb_never_appears_for_a_site_held_credential(node):
    assert "/their_view" not in _names(_client("@reader:gate", SITE).get("/api/v1/chat/commands").json())
    # An operator's credential (no site) sees every site's verbs.
    assert "/their_view" in _names(_client("@op:local", None).get("/api/v1/chat/commands").json())


def test_SC_1_4_dates_prefill_in_the_sites_zone_even_where_utc_is_still_yesterday(node, monkeypatch):
    monkeypatch.setenv("AXIOM_SITE_TZ", "Pacific/Auckland")
    monkeypatch.setattr(command_catalog, "_now", lambda: datetime(2026, 12, 4, 15, 0, tzinfo=UTC))
    body = _client("@op:local", SITE).get("/api/v1/chat/commands").json()
    assert body["context"]["timezone"] == "Pacific/Auckland"
    assert body["context"]["day"] == "2026-12-05"
    latest = next(c for c in body["commands"] if c["name"] == "/latest")
    assert latest["defaults"]["day"] == "2026-12-05"
    assert latest["defaults"]["start"] == "2026-12-05T00:00:00+13:00"
    assert latest["defaults"]["end"] == "2026-12-05T04:00:00+13:00"
    assert latest["default_sources"] == {"day": "now", "start": "now", "end": "now"}
    rise = next(c for c in body["commands"] if c["name"] == "/rise_by_day")
    assert rise["defaults"] == {"since": "2026-12-05"}


def test_SC_1_6_a_catalog_that_cannot_be_built_is_a_503_never_a_fallback(node, monkeypatch):
    def broken():
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr(chat_tools, "_skill_registry", broken)
    r = _client("@op:local", SITE).get("/api/v1/chat/commands")
    assert r.status_code == 503 and "registry unavailable" in r.text


# ---- 3. dispatch: choosing a command runs it, no model ----------------------------------------


def _frames(text):
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


@pytest.fixture
def no_model(monkeypatch):
    called = []

    def runner(session, content, render, *, tenant_id=None):  # noqa: ARG001
        called.append(content)
        session.add_message("user", content)
        session.add_message("assistant", "a model reply")
        return "a model reply"

    api.set_turn_runner(runner)
    yield called
    api.reset_turn_runner()


def _send(client, text):
    cid = client.post("/api/v1/chat/conversations", json={}).json()["id"]
    r = client.post(f"/api/v1/chat/conversations/{cid}/messages", json={"content": text})
    assert r.status_code == 200, r.text
    return cid, _frames(r.text)


def test_SC_3_1_a_command_message_runs_the_verb_decided_by_guard_and_is_a_result(node, no_model):
    client = _client("@reader:gate", SITE)
    before = len(node.receipts.rows)
    cid, frames = _send(client, "/rise_by_day 2026-11-01")
    assert no_model == [], "the model never saw it"
    assert node.ran == [(SITE, "rise_by_day", {"since": "2026-11-01"})]
    result = next(f["command_result"] for f in frames if "command_result" in f)
    # NS-1: a result records the canonical name, never the alias the reader typed.
    assert result["ok"] is True and result["command"] == f"/{SITE}:rise_by_day"
    assert result["kind"] == "kit_verb" and result["target"] == f"{SITE}/rise_by_day"
    assert result["value"]["rows"][0]["rise"] == 1.5
    assert len(node.receipts.rows) == before + 1, "running it is decided by GUARD, with a receipt"
    messages = client.get(f"/api/v1/chat/conversations/{cid}").json()["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant"]


def test_SC_3_1_named_arguments_work_too(node, no_model):
    _send(_client("@reader:gate", SITE), "/rise_by_day since=2026-10-01")
    assert node.ran == [(SITE, "rise_by_day", {"since": "2026-10-01"})]


@pytest.mark.parametrize("text", ["/nonesuch", "/their_view"])
def test_SC_3_2_an_unknown_or_unavailable_command_says_so_and_offers_help(node, no_model, text):
    _cid, frames = _send(_client("@reader:gate", SITE), text)
    assert no_model == [] and node.ran == []
    result = next(f["command_result"] for f in frames if "command_result" in f)
    assert result["ok"] is False and "/help" in result["errors"][0]


def test_SC_3_2_help_lists_the_readers_commands(node, no_model):
    _cid, frames = _send(_client("@reader:gate", SITE), "/help")
    result = next(f["command_result"] for f in frames if "command_result" in f)
    assert result["ok"] is True and "/rise_by_day" in result["text"]
    assert no_model == []


def test_a_message_that_only_starts_with_a_slash_path_still_goes_to_the_model(node, no_model):
    _send(_client("@reader:gate", SITE), "/etc/hosts looks wrong, why?")
    assert no_model == ["/etc/hosts looks wrong, why?"]


def test_a_skills_declared_menu_shapes_its_catalog_entry(node, monkeypatch):
    """The same [menu] keys, declared on a skill (``SkillSpec.menu``), give its title, group, example."""
    def registry():
        reg = _demo_registry()
        reg.register_skill(SkillSpec(
            name="demo.peak", fn=_ok, description="The peak of a channel.", inputs={"channel": "str"},
            surfaces=("agent_tool",), side_effects=False, risk="read",
            menu={"label": "Peak value", "group": "Readings",
                  "example": {"title": "Peak of one channel", "params": {"channel": "<channel>"}}}),
            mutating=False)
        return reg

    monkeypatch.setattr(chat_tools, "_skill_registry", registry)
    body = _client("@op:local", SITE).get("/api/v1/chat/commands").json()
    entry = next(c for c in body["commands"] if c["name"] == "/peak")
    assert (entry["title"], entry["group"]) == ("Peak value", "Readings")
    assert entry["examples"] == [{"title": "Peak of one channel", "params": {"channel": "<channel>"}}]


# ---- 4. the terminal's registry and completion engine, on the web ----------------------------


@pytest.fixture
def web_command(monkeypatch):
    """A registry command that declares the web surface, and one that does not."""
    from axiom.extensions.builtins.chat import command_registry as cr
    from axiom.extensions.builtins.chat.builtin_commands import ensure_loaded
    from axiom.extensions.builtins.chat.follow_ups import CommandResult, FollowUp

    ensure_loaded()
    monkeypatch.setattr(cr.REGISTRY, "_by_name", dict(cr.REGISTRY._by_name))
    monkeypatch.setattr(cr.REGISTRY, "_order", list(cr.REGISTRY._order))
    cr.REGISTRY.register(cr.Command(
        "/ping", "Answer pong.", "Session",
        lambda ctx, args: CommandResult("pong " + " ".join(args),
                                        [FollowUp("/rise_by_day 2026-11-01", "see the rise")]),
        surfaces=frozenset({"repl", "web"})))
    cr.REGISTRY.register(cr.Command("/termonly", "Terminal only.", "Session", lambda ctx, args: "x"))


def test_a_registry_command_that_declares_web_is_in_the_catalog_and_runs_there(node, no_model, web_command):
    client = _client("@reader:gate", SITE)
    body = client.get("/api/v1/chat/commands").json()
    ping = next(c for c in body["commands"] if c["name"] == "/ping")
    assert (ping["kind"], ping["title"], ping["template"]) == ("chat", "Answer pong", "/ping")
    assert "/termonly" not in _names(body), "a command that does not declare web is not offered there"
    _cid, frames = _send(client, "/ping hello")
    result = next(f["command_result"] for f in frames if "command_result" in f)
    assert result["ok"] is True and result["text"].startswith("pong hello")
    assert result["follow_ups"] == [{"command": "/rise_by_day 2026-11-01", "why": "see the rise"}]
    assert no_model == []


def test_ghost_text_on_the_web_comes_from_the_terminals_engine_over_the_same_catalog(node, monkeypatch):
    monkeypatch.setenv("AXIOM_SITE_TZ", "Pacific/Auckland")
    monkeypatch.setattr(command_catalog, "_now", lambda: datetime(2026, 12, 4, 15, 0, tzinfo=UTC))
    client = _client("@reader:gate", SITE)

    def ghost(prefix, **extra):
        r = client.get("/api/v1/chat/suggest", params={"prefix": prefix, **extra})
        assert r.status_code == 200, r.text
        return r.json()

    named = ghost("/ri")
    assert (named["ghost"], named["completion"]) == ("se_by_day", "/rise_by_day")
    assert named["suggestions"][0]["value"] == "/rise_by_day"
    assert ghost("/rise_by_day ")["ghost"] == "2026-12-05", "the next argument's prefilled default"
    assert ghost("/their")["ghost"] == "", "another site's verb is never completed"
    assert ghost("hello there")["ghost"] == "", "prose is never completed"
    assert ghost("")["ghost"] == "", "nothing to offer before anything has run"


def test_an_empty_prompt_ghosts_the_follow_up_the_last_result_offered(node, no_model, web_command):
    client = _client("@reader:gate", SITE)
    cid, _frames = _send(client, "/ping")
    after = client.get("/api/v1/chat/suggest", params={"prefix": "", "conversation_id": cid}).json()
    assert after["completion"] == "/rise_by_day 2026-11-01" and after["source"] == "follow-up"
    other = _client("@someone:gate", SITE).get(
        "/api/v1/chat/suggest", params={"prefix": "", "conversation_id": cid}).json()
    assert other["completion"] == "", "another reader's conversation offers nothing"
