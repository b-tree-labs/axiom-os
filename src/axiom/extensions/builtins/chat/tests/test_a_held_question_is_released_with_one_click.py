# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A question the export-control check held can be released from the web chat, in one click.

The defect: the held question lived on the request's scope, so the web chat's next request (a new
scope) found nothing, and a person who replied ``/send-anyway`` three times was told three times
that nothing was held. The message also did not say what was held, why, or what "sent" meant.

- HQ-1: the hold is saved with the conversation (the store the web chat persists to), expires
  (setting ``chat.held_question.expires_minutes``, default 30) and is single-use.
- HQ-2: the message says what was held and why, that nothing was sent, and offers two actions as
  structured suggested actions; choosing one releases the saved question without retyping it.
- HQ-3: ``/answer-on-site`` and ``/send-to-cloud`` are registered commands offered on the web;
  ``/send-anyway`` and ``/local-only on`` still work for one release, marked deprecated.
- HQ-4: a release with nothing held says so plainly, never claims a send, and never asks the person
  to type a release command.
- HQ-5: every release is audited with who released it, which action, and the hold's basis.
- HQ-6: the terminal REPL uses the same saved hold and the same commands.

The model is a stand-in; the store is SQLite in memory.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from axiom.extensions.builtins.chat import held_question
from axiom.extensions.builtins.chat.builtin_commands import ensure_loaded
from axiom.extensions.builtins.chat.command_registry import REGISTRY, CommandContext
from axiom.extensions.builtins.chat.db_models import Base
from axiom.extensions.builtins.chat.headless import HeadlessChat
from axiom.extensions.builtins.chat.providers.sse_render import SseRenderProvider
from axiom.extensions.builtins.chat.user_commands import UserCommandPrompt
from axiom.infra.gateway import CompletionResponse, Gateway
from axiom.infra.orchestrator.session_db import DatabaseSessionStore
from axiom.llm.router import RoutingDecision, RoutingTier

ensure_loaded()

QUESTION = "how is the widget-x assembly tuned"
ON_SITE_LABEL = "Answer with the on-site model"
CLOUD_LABEL = "Send to the cloud model — I've checked it isn't controlled"


@pytest.fixture(autouse=True)
def _no_workspace_declaration(monkeypatch):
    from axiom.llm import local_only

    monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: False)
    monkeypatch.setattr(local_only, "workspace_declared", lambda: False)
    local_only.clear_process()
    yield
    local_only.clear_process()


@pytest.fixture(autouse=True)
def _default_expiry(monkeypatch):
    monkeypatch.setattr(held_question, "_setting", lambda key, default=None: default)


@pytest.fixture
def audit(monkeypatch):
    log = MagicMock()
    monkeypatch.setattr("axiom.infra.audit_log.AuditLog.get", classmethod(lambda cls: log))
    return log


@pytest.fixture
def gateway():
    gw = MagicMock(spec=Gateway)
    gw.available = True
    gw.active_provider = MagicMock()
    gw.active_provider.name = "test"
    gw.active_provider.model = "test-model"
    gw.complete_with_tools.return_value = CompletionResponse(text="ok", provider="test", success=True)
    return gw


@pytest.fixture
def store():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True
    )
    Base.metadata.create_all(engine)
    try:
        yield DatabaseSessionStore(engine=engine)
    finally:
        engine.dispose()


def _keyword_hold(term: str = "widget-x"):
    return RoutingDecision(
        tier=RoutingTier.EXPORT_CONTROLLED,
        reason="export-control keyword match",
        matched_terms=[term],
        keyword_term=term,
        classifier="keyword",
        hold=True,
    )


def _unchecked_hold():
    return RoutingDecision(
        tier=RoutingTier.EXPORT_CONTROLLED,
        reason="classifier unavailable",
        classifier="fallback",
        basis="unchecked",
        hold=True,
    )


class Web:
    """The web chat as ``api._default_turn_runner`` runs it: a new scope per request, the session
    loaded from the store and saved after the turn."""

    def __init__(self, gateway, store, routing):
        self.gateway = gateway
        self.store = store
        self.routing = routing
        self.session = store.create(principal_id="@pat")
        self.frames: list[dict] = []

    def send(self, content: str) -> str:
        session = self.store.load(self.session.session_id, principal="@pat")
        session.principal_id = "@pat"
        headless = HeadlessChat(gateway=self.gateway, turn_deadline=30.0)
        headless.agent._router.classify = MagicMock(return_value=self.routing)
        headless.agent.set_render_provider(SseRenderProvider(self.frames.append))
        scope = headless.new_scope(session=session)
        self.frames.clear()
        reply = headless.turn(content, scope=scope, stream=False)
        self.store.save(session)
        return reply

    def actions(self) -> list[dict]:
        found = [f["suggested_actions"] for f in self.frames if "suggested_actions" in f]
        return found[-1] if found else []


def _tiers(gateway) -> list[str]:
    return [c.kwargs.get("routing_tier") for c in gateway.complete_with_tools.call_args_list]


# --- HQ-1: saved with the conversation, expires, single-use -----------------------------------


def test_hq_1_a_hold_is_saved_with_the_conversation_and_a_later_request_releases_it(
    gateway, store, audit
):
    web = Web(gateway, store, _keyword_hold())
    web.send(QUESTION)  # the first message of the conversation is the one held
    gateway.complete_with_tools.assert_not_called()
    assert store.load(web.session.session_id).context.get(held_question.HELD_KEY), (
        "the hold must be in the stored conversation, not on the request's scope"
    )
    assert web.send("/send-to-cloud") == "ok"
    assert _tiers(gateway) == ["public"]
    sent = gateway.complete_with_tools.call_args.kwargs.get("messages") or gateway.complete_with_tools.call_args.args[0]
    assert QUESTION in str(sent)


def test_hq_1_a_hold_expires_after_the_setting_default_30_minutes(gateway, store, audit, monkeypatch):
    assert held_question.DEFAULT_EXPIRY_MINUTES == 30
    clock = [1_000_000.0]
    monkeypatch.setattr(held_question, "_now", lambda: clock[0])
    web = Web(gateway, store, _keyword_hold())
    web.send(QUESTION)
    clock[0] += 31 * 60
    reply = web.send("/send-to-cloud")
    gateway.complete_with_tools.assert_not_called()
    assert "nothing is held" in reply.lower()


def test_hq_1_the_expiry_is_a_setting(gateway, store, audit, monkeypatch):
    clock = [1_000_000.0]
    monkeypatch.setattr(held_question, "_now", lambda: clock[0])
    monkeypatch.setattr(
        held_question, "_setting",
        lambda key, default=None: 5 if key == held_question.EXPIRY_SETTING else default,
    )
    web = Web(gateway, store, _keyword_hold())
    web.send(QUESTION)
    clock[0] += 6 * 60
    assert "nothing is held" in web.send("/answer-on-site").lower()
    gateway.complete_with_tools.assert_not_called()


def test_hq_1_a_hold_is_single_use(gateway, store, audit):
    web = Web(gateway, store, _keyword_hold())
    web.send(QUESTION)
    assert web.send("/send-to-cloud") == "ok"
    second = web.send("/send-to-cloud")
    assert "nothing is held" in second.lower()
    assert gateway.complete_with_tools.call_count == 1


# --- HQ-2: a plain message, and two actions the page draws as buttons -------------------------


def test_hq_2_a_keyword_hold_names_the_term_says_nothing_was_sent_and_offers_two_actions(
    gateway, store, audit
):
    web = Web(gateway, store, _keyword_hold("widget-x"))
    reply = web.send(QUESTION)
    assert '"widget-x"' in reply
    assert "not sent" in reply.lower()
    actions = web.actions()
    assert [a["label"] for a in actions] == [ON_SITE_LABEL, CLOUD_LABEL]
    assert [a["prompt"] for a in actions] == ["/answer-on-site", "/send-to-cloud"]
    assert all(a.get("id") for a in actions)


def test_hq_2_an_undecided_check_says_the_check_could_not_decide(gateway, store, audit):
    web = Web(gateway, store, _unchecked_hold())
    reply = web.send(QUESTION)
    assert "the check could not decide" in reply.lower()
    assert "not sent" in reply.lower()


def test_hq_2_choosing_the_on_site_action_answers_the_saved_question_locally(
    gateway, store, audit
):
    web = Web(gateway, store, _keyword_hold())
    web.send(QUESTION)
    on_site = web.actions()[0]
    assert web.send(on_site["prompt"]) == "ok"  # the button sends its prompt; nobody retypes
    assert _tiers(gateway) == ["export_controlled"]
    sent = gateway.complete_with_tools.call_args.kwargs.get("messages") or gateway.complete_with_tools.call_args.args[0]
    assert QUESTION in str(sent)


# --- HQ-3: plain command names, the old ones kept for a release --------------------------------


def test_hq_3_the_plain_commands_are_registered_and_offered_on_the_web():
    for name in ("/answer-on-site", "/send-to-cloud"):
        cmd = REGISTRY.get(name)
        assert cmd is not None, name
        assert "web" in cmd.surfaces and "repl" in cmd.surfaces, name
    assert "deprecated" in REGISTRY.get("/send-anyway").summary.lower()
    assert "deprecated" in REGISTRY.get("/local-only").subcommands["on"].lower()


def test_hq_3_send_anyway_still_releases_a_web_hold(gateway, store, audit):
    web = Web(gateway, store, _keyword_hold())
    web.send(QUESTION)
    assert web.send("/send-anyway") == "ok"
    assert _tiers(gateway) == ["public"]


# --- HQ-4: nothing held is said plainly -------------------------------------------------------


@pytest.mark.parametrize("line", ["/send-to-cloud", "/answer-on-site", "/send-anyway"])
def test_hq_4_a_release_with_nothing_held_says_so_and_claims_no_send(gateway, store, audit, line):
    web = Web(gateway, store, _keyword_hold())
    reply = web.send(line)
    gateway.complete_with_tools.assert_not_called()  # the model never sees a release command
    low = reply.lower()
    assert "nothing is held" in low
    assert "was sent" not in low and "sending" not in low
    for command in ("/send-to-cloud", "/answer-on-site", "/send-anyway", "/local-only"):
        assert command not in reply, f"told the person to type {command} with nothing held"


# --- HQ-5: every release is audited ------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "change"), [("/send-to-cloud", "send_anyway"), ("/answer-on-site", "answer_on_site")]
)
def test_hq_5_a_release_is_audited_with_who_which_action_and_the_basis(
    gateway, store, audit, line, change
):
    web = Web(gateway, store, _keyword_hold())
    web.send(QUESTION)
    web.send(line)
    released = [
        c.kwargs for c in audit.write_mode_change.call_args_list if c.kwargs["change"] == change
    ]
    assert released, [c.kwargs for c in audit.write_mode_change.call_args_list]
    assert released[-1]["actor"] == "@pat"
    assert released[-1]["basis"] == "keyword"


# --- HQ-6: the terminal uses the same saved hold and the same commands ------------------------


@pytest.mark.parametrize(("line", "tier"), [("/send-to-cloud", "public"), ("/answer-on-site", "export_controlled")])
def test_hq_6_the_repl_releases_the_same_saved_hold_with_the_same_commands(
    gateway, audit, tmp_path, line, tier
):
    from axiom.extensions.builtins.chat.agent import ChatAgent
    from axiom.infra.bus import EventBus
    from axiom.infra.orchestrator.session import Session

    agent = ChatAgent(gateway=gateway, bus=EventBus(log_path=tmp_path / "e.jsonl"), session=Session())
    agent._router.classify = MagicMock(return_value=_keyword_hold())
    agent.turn(QUESTION, stream=False)
    assert agent.session.context.get(held_question.HELD_KEY)  # the same saved hold as the web
    out = REGISTRY.dispatch(line, CommandContext(agent=agent, store=None, surface="repl", line=line))
    assert isinstance(out, UserCommandPrompt) and out.prompt == QUESTION
    assert agent.turn(out.prompt, stream=False) == "ok"
    assert _tiers(gateway) == [tier]
    assert not agent.session.context.get(held_question.HELD_KEY)
