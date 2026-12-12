# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A web chat turn's tool calls read gold as the principal the authz seam verified (#2685).

Seen on a node (0.70.56): signed in as the owner of a filed table, "Show me the critical states
table" answered that no such table could be found, and ``data__table`` failed twice. The table is
filed under the seam's handle (``@<slug(sub)>:gate``) and gold keys it by that handle's site
(``filed_tables.site_of``). Chat's tool calls took their principal from the conversation's own
key (``_principal``), which ignores the seam's verified principal when it is bound as an object,
and fell back to this machine's operator (``@<os-user>:local``) when that key was empty. Read as
the operator, the site is ``local`` and no filed table matches; a guest's turn read as the
operator too.

- CR-1  a turn behind the seam reads a filed table as the verified handle, and the read succeeds
- CR-2  a guest's turn reads as nobody: never as the node's operator or process identity
- CR-3  the conversation stays keyed where it was (``_principal``): nobody's history moves

The real endpoint, the real turn loop and the real ``data.table`` skill run; the model is a
stand-in, and gold's two tables are stood in for by the same site and owner rule.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

HANDLE = "@x_example.edu:gate"
REF = "library:item-9"


@pytest.fixture
def gold(monkeypatch):
    """``data.table``'s gold read, stood in for: the filed table is readable by its owner at its site."""
    from axiom.extensions.builtins.data_platform import filed_tables as ft
    from axiom.extensions.builtins.data_platform.skills import gold as gold_skills
    from axiom.infra.skills import SkillResult

    readers: list[tuple[str, str | None]] = []

    def read(cur, ref, params=None, *, principal, site_scope=None, tiers=None):
        readers.append((principal, site_scope))
        if ft.site_of(principal, site_scope) != "gate" or principal != HANDLE:
            raise ft.NotServed(f"no filed table {ref} that you can read")
        return {"data": {"table": {"ref": REF, "name": "critical_states"}, "columns": [], "rows": [{"n": 1}]},
                "provenance": {"source": REF, "tier": "gold"}}

    monkeypatch.setattr(ft, "read", read)
    monkeypatch.setattr(ft, "render_text", lambda env: "critical_states: 1 row")
    monkeypatch.setattr(gold_skills, "_run", lambda params, ctx, fn, **kw: SkillResult(ok=True, value=fn(None)))
    return readers


@pytest.fixture
def client(monkeypatch, gold):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

    from axiom.extensions.builtins.charts import prebuilt_match as pm
    from axiom.extensions.builtins.chat import agent as agent_mod
    from axiom.extensions.builtins.chat import api
    from axiom.extensions.builtins.chat import tools as chat_tools
    from axiom.extensions.builtins.chat.db_models import Base
    from axiom.extensions.builtins.chat.tools import ActionCategory, ToolDef
    from axiom.extensions.builtins.data_platform.skills import gold as gold_skills
    from axiom.governance.simple import principal_from_handle
    from axiom.infra.gateway import CompletionResponse, Gateway, ToolUseBlock
    from axiom.infra.skills import default_registry

    monkeypatch.delenv("AXIOM_SERVED_SITES", raising=False)
    # The node has a process identity. No web turn may borrow it.
    monkeypatch.setenv("AXIOM_ACTOR", "@process:node")
    monkeypatch.setattr(pm, "enabled", lambda: False)
    offered = {"data__table": ToolDef(name="data__table", description="read a table",
                                      category=ActionCategory.READ,
                                      parameters={"type": "object", "properties": {}})}
    monkeypatch.setattr(agent_mod, "get_all_tools", lambda: offered)
    # The tool call lands on the real skill, with the context chat builds for it.
    monkeypatch.setattr(agent_mod, "execute_tool", lambda name, params: _payload(
        gold_skills.table(params, chat_tools._skill_context(default_registry()))))

    def runner(session, content, render, *, tenant_id=None):
        agent = agent_mod.ChatAgent(gateway=MagicMock(spec=Gateway), session=session)
        agent.set_render_provider(render)
        agent._emit_status = lambda **k: None  # the footer names a model; this one is a stand-in
        rounds = iter([CompletionResponse(text="", provider="t", success=True, tool_use=[
            ToolUseBlock(tool_id="1", name="data__table", input={"dataset": REF})])])
        agent._non_streaming_turn = lambda *a, **k: next(
            rounds, CompletionResponse(text="Here it is.", provider="t", success=True))
        return agent.turn(content, stream=False)

    monkeypatch.setattr(api, "_turn_runner", runner)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
                           future=True)
    Base.metadata.create_all(engine)
    api.set_test_engine(engine)
    app = FastAPI()

    @app.middleware("http")
    async def _seam(request, call_next):  # noqa: ANN001 - the authz seam binds what it verified
        if request.headers.get("x-test-verified"):
            request.state.principal = principal_from_handle(HANDLE)
        return await call_next(request)

    router = APIRouter(prefix="/api/v1")
    api.register_routes(router, subpath="/chat")
    app.include_router(router)
    try:
        yield SimpleNamespace(client=TestClient(app), gold=gold)
    finally:
        api.set_test_engine(None)
        engine.dispose()


def _payload(result) -> dict[str, Any]:
    return {"ok": result.ok, "value": result.value, "errors": list(result.errors), "actions_taken": []}


SEAM = {"x-test-verified": "1"}


def test_cr1_a_turn_behind_the_seam_reads_a_filed_table_as_the_verified_handle(client) -> None:
    cid = client.client.post("/api/v1/chat/conversations", json={"title": "t"}, headers=SEAM).json()["id"]
    res = client.client.post(f"/api/v1/chat/conversations/{cid}/messages",
                             json={"content": "Show me the critical states table"}, headers=SEAM)
    assert res.status_code == 200
    assert client.gold, "the turn made no read"
    assert client.gold[-1][0] == HANDLE, client.gold
    assert '"ok": true' in res.text, res.text


def test_cr2_a_guests_turn_reads_as_nobody_never_as_the_node(client) -> None:
    from axiom.infra.principal import local_handle

    client.client.post("/api/v1/chat/guest/message", json={"message": "Show me the critical states table"})
    assert client.gold == [] or all(who not in (local_handle(), "@process:node") for who, _ in client.gold), \
        client.gold
    assert not any(who == HANDLE for who, _ in client.gold)


def test_cr3_the_conversation_stays_keyed_where_it_was(client, monkeypatch) -> None:
    from axiom.extensions.builtins.chat import api

    cid = client.client.post("/api/v1/chat/conversations", json={"title": "t"}, headers=SEAM).json()["id"]
    client.client.post(f"/api/v1/chat/conversations/{cid}/messages", json={"content": "q"}, headers=SEAM)
    meta = api._store().conversation(cid, "")
    assert meta is not None
    listed = client.client.get("/api/v1/chat/conversations", headers=SEAM).json()
    ids = [c["id"] for c in (listed.get("conversations") if isinstance(listed, dict) else listed)]
    assert cid in ids
