# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ST-3: a chat turn records how long each of its steps took.

Seen on a served node: "Good morning" took about 17.6 seconds. The model call measured 1.3 to
2.7 seconds and retrieval 0.6 to 3.9, and 9 to 11 seconds before the model call were accounted
for by nothing, because no step of a turn recorded its time. Now every turn records wall time per
step (setup, routing, retrieval, prompt build, each model call, tool calls, persistence) on its
``turn_data``, writes one INFO line summarizing them, and hands the steps so far to the gateway's
trace. Timing code never raises into a turn.
"""

from __future__ import annotations

import logging
import re
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from axiom.extensions.builtins.chat import turn_timings
from axiom.extensions.builtins.chat.agent import ChatAgent
from axiom.extensions.builtins.chat.scope import ChatScope
from axiom.infra.bus import EventBus
from axiom.infra.gateway import CompletionResponse, Gateway
from axiom.infra.orchestrator.session import Session

LINE = re.compile(
    r"^chat turn timings: (?:[a-z_]+=\d+ms )+(?:model_calls=\d+ )?(?:effort=[a-z]+ )?total=\d+ms session=\S*$"
)


# --- the recorder ---------------------------------------------------------------------------


def test_st_3_steps_are_recorded_exclusive_of_the_steps_inside_them():
    """ST-3: a step inside another counts once, so the steps add up to the turn."""
    session = SimpleNamespace(session_id="s-1", context={})
    with turn_timings.turn(session):
        with turn_timings.step("prompt"):
            time.sleep(0.01)
            with turn_timings.step("retrieval"):
                time.sleep(0.03)
    timings = session.context["turn_data"]["timings"]
    assert timings["retrieval"] >= 25
    assert timings["prompt"] < timings["retrieval"]
    assert timings["total"] >= timings["prompt"] + timings["retrieval"]


def test_st_3_each_model_call_is_counted():
    """ST-3: every model call adds to ``model`` and to the count of calls."""
    session = SimpleNamespace(session_id="s-2", context={})
    with turn_timings.turn(session):
        for _ in range(3):
            with turn_timings.step("model"):
                pass
    assert session.context["turn_data"]["timings"]["model_calls"] == 3


def test_st_3_a_step_outside_any_turn_does_nothing():
    """ST-3: with no turn open a step is a no-op and never raises."""
    with turn_timings.step("model"):
        pass
    assert turn_timings.current() is None


def test_st_3_a_nested_turn_joins_the_outer_one_and_logs_once(caplog):
    """ST-3: the web route opens the turn and the agent's own turn joins it: one line per turn."""
    session = SimpleNamespace(session_id="s-3", context={})
    with caplog.at_level(logging.INFO, logger=turn_timings.__name__):
        with turn_timings.turn(session):
            with turn_timings.turn(session):
                with turn_timings.step("model"):
                    pass
            with turn_timings.step("persist"):
                pass
    lines = [
        r.getMessage() for r in caplog.records if r.getMessage().startswith("chat turn timings:")
    ]
    assert len(lines) == 1
    assert LINE.match(lines[0]), lines[0]
    assert "model=" in lines[0] and "persist=" in lines[0] and lines[0].endswith("session=s-3")


def test_st_3_timing_never_raises_into_a_turn(monkeypatch):
    """ST-3: a clock or a session that fails costs the turn nothing."""

    def broken():
        raise RuntimeError("clock")

    monkeypatch.setattr(turn_timings, "_now", broken)
    with turn_timings.turn(object()):
        with turn_timings.step("model"):
            ran = True
    assert ran


def test_st_3_the_body_of_a_turn_still_raises_its_own_errors():
    """ST-3: timing swallows only its own failures, never the turn's."""
    with pytest.raises(ValueError):
        with turn_timings.turn(SimpleNamespace(session_id="s", context={})):
            with turn_timings.step("tools"):
                raise ValueError("the turn's own")


# --- the agent's turn -----------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_node_database(monkeypatch):
    from axiom.extensions.builtins.chat import tools as chat_tools

    monkeypatch.setattr(chat_tools, "_local_data_tools_setting", lambda: "never")


@pytest.fixture
def mock_gateway():
    gw = MagicMock(spec=Gateway)
    gw.available = True
    gw.active_provider = MagicMock()
    gw.active_provider.name = "test"
    gw.active_provider.model = "test-model"
    gw.complete_with_tools.return_value = CompletionResponse(
        text="hello", provider="test", success=True
    )
    return gw


def test_st_3_an_agent_turn_records_route_retrieval_prompt_and_model(
    mock_gateway, tmp_path, caplog
):
    """ST-3: a terminal or headless turn records its own steps and logs one line."""
    agent = ChatAgent(
        gateway=mock_gateway, bus=EventBus(log_path=tmp_path / "e.jsonl"), session=Session()
    )
    scope = ChatScope(session=Session())
    with caplog.at_level(logging.INFO, logger=turn_timings.__name__):
        agent.turn("What does the report say about the limit?", stream=False, scope=scope)
    timings = scope.session.context["turn_data"]["timings"]
    for name in ("route", "retrieval", "prompt", "model", "total"):
        assert name in timings, timings
    assert timings["model_calls"] == 1
    lines = [
        r.getMessage() for r in caplog.records if r.getMessage().startswith("chat turn timings:")
    ]
    assert len(lines) == 1 and LINE.match(lines[0]), lines
    assert lines[0].endswith(f"session={scope.session.session_id}")
    # The trace hook was handed the steps before the model call.
    assert mock_gateway.note_steps.called


def test_st_3_small_talk_records_no_retrieval_time_worth_the_name(mock_gateway, tmp_path):
    """ST-3 with ST-1: "Good morning" spends nothing on retrieval."""
    agent = ChatAgent(
        gateway=mock_gateway, bus=EventBus(log_path=tmp_path / "e.jsonl"), session=Session()
    )
    scope = ChatScope(session=Session())
    agent.turn("Good morning", stream=False, scope=scope)
    timings = scope.session.context["turn_data"]["timings"]
    assert timings.get("retrieval", 0) < 50
    assert scope.session.context["turn_data"]["retrieval"] == "conversation"


# --- the web chat route ---------------------------------------------------------------------


def test_st_3_the_web_chat_route_times_setup_turn_and_persistence(monkeypatch, tmp_path, caplog):
    """ST-3: the composed web path (send_message) is covered, where the unexplained seconds were."""
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

    from axiom.extensions.builtins.chat import api
    from axiom.extensions.builtins.chat.db_models import Base

    monkeypatch.delenv("AXIOM_SERVED_SITES", raising=False)
    monkeypatch.delenv("AXIOM_VARIANT", raising=False)
    monkeypatch.setenv("AXIOM_VARIANTS_CONFIG", str(tmp_path / "none.toml"))
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True
    )
    Base.metadata.create_all(engine)
    api.set_test_engine(engine)

    def runner(session, content, render, *, tenant_id=None):
        with turn_timings.step("model"):
            time.sleep(0.02)
        session.add_message("user", content)
        render.stream_text(iter([SimpleNamespace(type="text", text="ok")]))
        session.add_message("assistant", "ok")
        return "ok"

    api.set_turn_runner(runner)
    monkeypatch.setattr(api, "_principal", lambda request: "@alice:local")
    try:
        router = APIRouter(prefix="/api/v1")
        api.register_routes(router, subpath="/chat")
        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)
        cid = client.post("/api/v1/chat/conversations", json={}).json()["id"]
        with caplog.at_level(logging.INFO, logger=turn_timings.__name__):
            client.post(
                f"/api/v1/chat/conversations/{cid}/messages", json={"content": "Good morning"}
            )
    finally:
        api.set_test_engine(None)
        api.reset_turn_runner()
        engine.dispose()
    lines = [
        r.getMessage() for r in caplog.records if r.getMessage().startswith("chat turn timings:")
    ]
    assert len(lines) == 1, lines
    assert LINE.match(lines[0]), lines[0]
    assert "model=" in lines[0] and "persist=" in lines[0] and lines[0].endswith(f"session={cid}")


# --- the gateway trace ----------------------------------------------------------------------


def test_st_3_the_steps_reach_the_gateway_trace(monkeypatch):
    """ST-3: a turn's steps so far ride on the trace of its model call (an optional key)."""
    from axiom.infra.tracing.in_memory_provider import InMemoryTraceProvider
    from axiom.llm import gateway as gw

    monkeypatch.setenv("ST3_FAKE_KEY", "sk-test-not-real")
    with patch.object(gw.Gateway, "_load_config", lambda self: None):
        g = gw.Gateway()
    g.providers = [
        gw.LLMProvider(
            name="m",
            endpoint="https://llm.example.internal/v1",
            model="m-1",
            uid="u",
            api_key_env="ST3_FAKE_KEY",
            priority=1,
            use_for=["chat"],
            routing_tier="public",
        )
    ]
    mem = InMemoryTraceProvider()
    g.set_tracer(mem)
    g._call_provider_with_tools = lambda provider, *a, **k: gw.CompletionResponse(
        text="hi", provider=provider.name, model=provider.model, success=True
    )
    with g.turn(surface="app"):
        g.note_steps({"route": 3, "retrieval": 600, "prompt": 9000})
        g.complete_with_tools(
            [{"role": "user", "content": "hi"}], system="s", routing_tier="public"
        )
    [trace] = mem.traces
    [gen] = mem.get_generations(trace["id"])
    assert gen["metadata"]["step_ms"] == {"route": 3, "retrieval": 600, "prompt": 9000}
