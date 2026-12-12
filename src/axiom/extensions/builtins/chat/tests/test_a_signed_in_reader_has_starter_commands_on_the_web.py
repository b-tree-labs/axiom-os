# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A signed-in web reader has starter commands, a list of what they can do, and the turn keeps its own.

The "/" menu (``GET /api/v1/chat/commands``, ``command_catalog``) was empty for a signed-in web
reader on a fresh node: no registry command declared the ``web`` surface, and every skill took the
owner-scoped default (``@*:local``), so the identity gate admitted none of them to a gate session.

* WS-1: the everyday reads (a day of readings, the latest values, a channel over a window, what is
  measured here) declare a menu and admit a signed-in web reader by a declared allowed-principal
  pattern; ``/help`` declares the web. Nothing that writes is admitted.
* WS-2: the catalog for a signed-in reader of site-a on a fresh node holds them, with templates and
  defaults; an anonymous visitor gets none.
* WS-3: a registry command that acts on the conversation (``/send-anyway``, ``/local-only``, the
  held-question buttons) goes to the chat turn, which handles it, never "unknown command".
* WS-4: ``/commands`` (and the top of ``/help``) lists what this person may run, grouped as the menu
  groups them, and, by name and one line only, what exists here that GUARD would refuse them, with
  how to ask for it; an anonymous visitor is told to sign in. The menu's footer counts the second.
"""

from __future__ import annotations

import json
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
from axiom.extensions.builtins.mcp.identity_gate import DEFAULT_PATTERNS, principal_admitted
from axiom.infra import authority, serving_mode, site_authority
from axiom.infra.skills import SkillRegistry, SkillResult, SkillSpec

SITE, OTHER = "site-a", "site-b"
READER = "@reader:gate"
STARTERS = {"data.show": "/show", "data.latest": "/latest", "data.series": "/series",
            "data.channels": "/channels"}
OTHER_SITE_VERB = {"site": OTHER, "name": "their_view", "object": "x",
                   "description": "Another site's question.", "params": {}, "menu": {}}


class _Settings:
    def get(self, key, default=None):
        return default


def _data_registry() -> SkillRegistry:
    from axiom.extensions.builtins.data_platform import skills as data_skills

    reg = SkillRegistry()
    data_skills.bind(reg)
    return reg


def _ok(params, ctx):  # noqa: ARG001
    return SkillResult(ok=True, value={"echo": dict(params)})


@pytest.fixture
def node(tmp_path, monkeypatch):
    """A fresh, unbound node: no site policy, no promoted verbs for site-a, the open GUARD posture."""
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path))
    monkeypatch.delenv(serving_mode.SAMPLE_DATA_ENV, raising=False)
    monkeypatch.delenv("AXIOM_SERVED_SITES", raising=False)
    monkeypatch.delenv("AXIOM_GATE_PRINCIPAL_CONTEXT", raising=False)
    monkeypatch.setattr("axiom.extensions.builtins.settings.store.SettingsStore", _Settings)
    monkeypatch.setattr(chat_tools, "_node_database_reachable", lambda: True)
    monkeypatch.setattr(chat_tools, "_skill_registry", _data_registry)
    monkeypatch.setattr(host, "list_verbs", lambda dsn, *, site: [
        dict(r) for r in (OTHER_SITE_VERB,) if site is None or r["site"] == site])
    monkeypatch.setattr(command_catalog, "_site_admin", lambda: None, raising=False)
    authority._reset_default_tool_context()
    authority.default_tool_context().session_factory = None
    promoted_verbs.reset_cache()
    bound_tools.reset_cache()
    yield SimpleNamespace()
    authority._reset_default_tool_context()
    promoted_verbs.reset_cache()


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
        if principal:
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


def _frames(text):
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


@pytest.fixture
def no_model():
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


def _result(frames):
    return next(f["command_result"] for f in frames if "command_result" in f)


# ---- WS-1: the starter reads opt in, by declaration -------------------------------------------


def test_WS_1_the_starter_reads_declare_a_menu_and_admit_a_signed_in_web_reader():
    specs = _data_registry().specs()
    for capability in STARTERS:
        spec = specs[capability]
        assert spec.effective_risk == "read", capability
        assert principal_admitted(READER, tuple(spec.allowed_principals or DEFAULT_PATTERNS)), capability
        assert principal_admitted("@op:local", tuple(spec.allowed_principals)), "the owner keeps it"
        menu = spec.menu or {}
        assert menu.get("label") and menu.get("group"), capability
        assert menu.get("example", {}).get("title") and menu["example"].get("params"), capability


def test_WS_1_a_web_reader_is_admitted_to_reads_only():
    admitted = [name for name, spec in _data_registry().specs().items()
                if principal_admitted(READER, tuple(spec.allowed_principals or DEFAULT_PATTERNS))]
    assert set(STARTERS) <= set(admitted)
    specs = _data_registry().specs()
    assert all(specs[n].effective_risk == "read" for n in admitted), admitted


def test_WS_1_the_pattern_follows_the_gate_session_context(monkeypatch):
    monkeypatch.setenv("AXIOM_GATE_PRINCIPAL_CONTEXT", "portal")
    spec = _data_registry().specs()["data.latest"]
    assert principal_admitted("@reader:portal", tuple(spec.allowed_principals))
    assert not principal_admitted(READER, tuple(spec.allowed_principals))


def test_WS_1_help_declares_the_web_surface():
    from axiom.extensions.builtins.chat.builtin_commands import ensure_loaded
    from axiom.extensions.builtins.chat.command_registry import REGISTRY

    ensure_loaded()
    assert "web" in REGISTRY.get("/help").surfaces
    assert REGISTRY.get("/help").risk == "read"


# ---- WS-2: the catalog on a fresh node ---------------------------------------------------------


def test_WS_2_a_signed_in_reader_of_site_a_gets_the_starters_with_templates_and_defaults(node):
    body = _client(READER, SITE).get("/api/v1/chat/commands").json()
    names = _names(body)
    assert set(STARTERS.values()) | {"/help", "/commands"} <= names, names
    assert "/their_view" not in names, "never another site's command"
    by_name = {c["name"]: c for c in body["commands"]}
    show = by_name["/show"]
    assert show["title"] == "A day of readings" and show["risk"] == "read"
    assert show["template"].startswith("/show {{target}}")
    assert show["defaults"]["day"] == body["context"]["day"]
    assert show["examples"][0]["params"]
    assert by_name["/latest"]["title"] == "The latest values"
    assert by_name["/series"]["title"] == "A channel over a window"
    assert by_name["/channels"]["title"] == "What is measured here"
    assert all(c["risk"] == "read" for c in body["commands"])


def test_WS_2_an_anonymous_visitor_gets_no_commands(node):
    body = _client("", SITE).get("/api/v1/chat/commands").json()
    assert body["commands"] == []


# ---- WS-3: a command with its own chat handler goes to the turn --------------------------------


@pytest.fixture
def conversation_command(monkeypatch):
    """A registry command that acts on the conversation (it has a chat handler), declared for the web."""
    from axiom.extensions.builtins.chat import command_registry as cr
    from axiom.extensions.builtins.chat.builtin_commands import ensure_loaded

    ensure_loaded()
    monkeypatch.setattr(cr.REGISTRY, "_by_name", dict(cr.REGISTRY._by_name))
    monkeypatch.setattr(cr.REGISTRY, "_order", list(cr.REGISTRY._order))
    cr.REGISTRY.register(cr.Command(
        "/release-held", "Release the held question.", "Model & routing",
        lambda ctx, args: ctx.agent.scope, mutates=True,
        surfaces=cr.ALL_SURFACES | {"web"}))
    cr.REGISTRY.register(cr.Command("/termread", "A terminal read.", "Session", lambda ctx, args: "x"))


@pytest.mark.parametrize("text", ["/release-held", "/send-anyway", "/local-only on"])
def test_WS_3_a_registry_command_with_a_chat_handler_goes_to_the_chat_turn(
        node, no_model, conversation_command, text):
    _cid, frames = _send(_client(READER, SITE), text)
    assert no_model == [text], "the chat turn received it"
    assert not any("command_result" in f for f in frames), "never answered 'unknown command'"


def test_WS_3_a_read_the_web_does_not_offer_is_still_not_a_command_here(node, no_model, conversation_command):
    _cid, frames = _send(_client(READER, SITE), "/termread")
    assert no_model == []
    assert _result(frames)["ok"] is False and "/help" in _result(frames)["errors"][0]


# ---- WS-4: what can I do here ------------------------------------------------------------------


def _three_and_two() -> SkillRegistry:
    reg = SkillRegistry()
    for name, label, group in (("demo.one", "First thing", "Readings"),
                               ("demo.two", "Second thing", "Readings"),
                               ("demo.three", "Third thing", "Records")):
        reg.register_skill(SkillSpec(
            name=name, fn=_ok, description=f"{label}. With more words.", inputs={"secret_param": "str"},
            surfaces=("agent_tool",), side_effects=False, risk="read", allowed_principals=("@*:gate",),
            menu={"label": label, "group": group,
                  "example": {"title": f"{label}, once", "params": {"secret_param": "x"}}}),
            mutating=False)
    return reg


@pytest.fixture
def refused_two(node, monkeypatch):
    from axiom.extensions.builtins.authz.rules import Rule
    from axiom.governance.intent import IntentPattern
    from axiom.governance.resource import ResourcePattern

    monkeypatch.setattr(chat_tools, "_skill_registry", _three_and_two)
    ctx = authority.default_tool_context()
    ctx.add_rule(Rule(name="deny_two", intent_pattern=IntentPattern("tool.*"), actor_pattern="*",
                      resource_pattern=ResourcePattern("tool://demo__two"), disposition="deny"))
    ctx.add_rule(Rule(name="propose_three", intent_pattern=IntentPattern("tool.*"), actor_pattern="*",
                      resource_pattern=ResourcePattern("tool://demo__three"), disposition="propose"))


def test_WS_4_commands_lists_three_runnable_and_two_requestable_with_how_to_ask(
        refused_two, no_model, monkeypatch):
    monkeypatch.setattr(command_catalog, "_site_admin", lambda: {"principal": "@pat:gate", "name": "Pat Admin"}, raising=False)
    _cid, frames = _send(_client(READER, SITE), "/commands")
    result = _result(frames)
    assert no_model == [] and result["ok"] is True
    value = result["value"]
    runnable = [c["name"] for g in value["runnable"] for c in g["commands"]]
    assert sorted(runnable) == ["/commands", "/help", "/one"]
    groups = {g["group"]: [c["name"] for c in g["commands"]] for g in value["runnable"]}
    assert groups["Readings"] == ["/one"]
    one = next(c for g in value["runnable"] for c in g["commands"] if c["name"] == "/one")
    assert one["title"] == "First thing" and one["example"] == "/one secret_param=x"
    requestable = {c["name"]: c for c in value["requestable"]}
    assert set(requestable) == {"/two", "/three"}
    for entry in requestable.values():
        assert set(entry) == {"name", "title", "why", "request"}, "a name and one line, nothing more"
        assert "Pat Admin" in entry["request"]
    assert requestable["/three"]["why"] == "needs a person's approval"
    assert requestable["/two"]["why"] == "not open to you"
    assert "secret_param" not in json.dumps(value["requestable"]), "never a refused command's parameters"
    assert "/their_view" not in json.dumps(value), "never another site's command"
    text = result["text"]
    assert "/one" in text and "/two" in text and "Pat Admin" in text
    assert text.index("/one") < text.index("/two"), "what you can run comes first"


def test_WS_4_with_nobody_named_it_says_who_administers_the_node(refused_two, no_model):
    _cid, frames = _send(_client(READER, SITE), "/commands")
    for entry in _result(frames)["value"]["requestable"]:
        assert "administers this node" in entry["request"]


def test_WS_4_help_shows_the_same_list_at_its_top(refused_two, no_model):
    client = _client(READER, SITE)
    _cid, commands = _send(client, "/commands")
    _cid, helped = _send(client, "/help")
    assert _result(helped)["ok"] is True
    assert _result(helped)["text"].startswith(_result(commands)["text"])


def test_WS_4_the_menu_footer_counts_what_needs_access(refused_two):
    body = _client(READER, SITE).get("/api/v1/chat/commands").json()
    assert {"/two", "/three"}.isdisjoint(_names(body)), "a refused command is never in the menu"
    assert body["access"] == {"more_need_access": 2, "footer": "2 more need access — /commands"}


def test_WS_4_an_anonymous_visitor_is_told_how_to_sign_in(refused_two, no_model):
    _cid, frames = _send(_client("", SITE), "/commands")
    result = _result(frames)
    assert result["value"]["runnable"] == [] and result["value"]["requestable"] == []
    assert "sign in" in result["text"].lower()
    body = _client("", SITE).get("/api/v1/chat/commands").json()
    assert body["access"]["more_need_access"] == 0 and "sign in" in body["access"]["footer"].lower()
