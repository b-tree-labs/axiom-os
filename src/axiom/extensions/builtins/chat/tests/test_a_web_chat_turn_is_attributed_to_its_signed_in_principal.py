# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A web chat turn acts for the signed-in person who sent it (#2676).

On a node with a web sign-in, a turn routed to the export-controlled tier was refused as
"no actor could be resolved": the gateway reads the actor from a binding nothing on the
web path ever set, and the turn runs on an executor thread that did not carry one anyway.
These tests drive the real endpoint with a turn that calls the real gateway (the provider
call alone is stubbed) and read the gateway's routing audit.
"""

from __future__ import annotations

import concurrent.futures
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from axiom.extensions.builtins.chat import api
from axiom.extensions.builtins.chat.db_models import Base

EC = "export_controlled"


def _provider():
    from axiom.llm.gateway import LLMProvider

    return LLMProvider(
        name="local-ec",
        endpoint="http://127.0.0.1:1/v1",
        model="test-model",
        uid="uid-local-ec",
        api_key_env="",
        priority=10,
        use_for=["chat", "fallback"],
        routing_tier=EC,
        routing_tags=[],
        requires_vpn=False,
        verify_ssl=True,
        max_tokens_default=0,
    )


@pytest.fixture
def gateway():
    from axiom.llm.gateway import CompletionResponse, Gateway

    with patch.object(Gateway, "_load_config", lambda self: None):
        gw = Gateway()
    gw.providers = [_provider()]
    with patch.object(
        Gateway,
        "_call_provider_with_tools",
        return_value=CompletionResponse(text="ok", provider="local-ec", success=True),
    ):
        yield gw


@pytest.fixture
def records(monkeypatch):
    out: list[dict] = []
    lock = threading.Lock()

    class _Audit:
        def write_routing(self, **kwargs):
            with lock:
                out.append(kwargs)

        def write_vpn(self, **kwargs):
            pass

    from axiom.infra import audit_log

    monkeypatch.setattr(audit_log.AuditLog, "get", classmethod(lambda cls: _Audit()))
    return out


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.delenv("AXIOM_SERVED_SITES", raising=False)
    # The node has a process identity. No web turn may borrow it.
    monkeypatch.setenv("AXIOM_ACTOR", "@process:node")
    # The person is whoever the request says, standing in for the signed-in session.
    monkeypatch.setattr(api, "_principal", lambda request: request.headers.get("x-test-who", ""))
    # A file database with a pool, so each concurrent request gets its own connection. A
    # single shared in-memory connection (StaticPool) is not safe to use from two threads at
    # once and crashed the interpreter in CI when the two turns overlapped.
    engine = create_engine(
        f"sqlite:///{tmp_path / 'chat.db'}", connect_args={"check_same_thread": False}, future=True
    )
    Base.metadata.create_all(engine)
    api.set_test_engine(engine)
    router = APIRouter(prefix="/api/v1")
    api.register_routes(router, subpath="/chat")
    app = FastAPI()
    app.include_router(router)
    try:
        yield TestClient(app)
    finally:
        api.set_test_engine(None)
        engine.dispose()


def _ec_runner(gateway, *, before=None, via_worker=False):
    """A turn that asks the gateway for an export-controlled completion, naming no principal."""

    def call():
        return gateway.complete_with_tools(
            messages=[{"role": "user", "content": "q"}], routing_tier=EC
        )

    def runner(session, content, render, *, tenant_id=None):
        if before:
            before()
        if via_worker:
            # A worker the turn spawns, the way the platform hands work to a thread.
            from axiom.infra.trace import carry_trace

            box: list = []
            t = threading.Thread(target=carry_trace(lambda: box.append(call())))
            t.start()
            t.join()
            resp = box[0]
        else:
            resp = call()
        text = resp.text if resp.success else f"refused:{resp.error}"
        render.stream_text(iter([SimpleNamespace(type="text", text=text)]))
        return text

    return runner


def _conversation(client, who: str) -> str:
    return client.post(
        "/api/v1/chat/conversations", json={"title": "t"}, headers={"x-test-who": who}
    ).json()["id"]


def _send(client, cid: str, who: str):
    return client.post(
        f"/api/v1/chat/conversations/{cid}/messages",
        json={"content": "q"},
        headers={"x-test-who": who},
    )


def test_a_signed_in_persons_ec_turn_proceeds_and_is_attributed_to_them(
    client, gateway, records, monkeypatch
):
    monkeypatch.setattr(api, "_turn_runner", _ec_runner(gateway))
    cid = _conversation(client, "@alice:example")

    r = _send(client, cid, "@alice:example")

    assert r.status_code == 200
    assert '"chunk": "ok"' in r.text
    assert records[-1]["principal"] == "@alice:example"
    assert records[-1]["is_ec"] is True
    assert not records[-1].get("blocked")


def test_an_anonymous_ec_turn_is_refused_and_not_given_the_process_identity(
    client, gateway, records, monkeypatch
):
    monkeypatch.setattr(api, "_turn_runner", _ec_runner(gateway))
    cid = _conversation(client, "")

    r = _send(client, cid, "")

    assert "refused:EC_UNATTRIBUTED" in r.text
    assert records[-1]["block_reason"] == "EC_UNATTRIBUTED"
    assert records[-1]["principal"] is None


def test_a_guest_ec_turn_is_refused(client, gateway, records, monkeypatch):
    monkeypatch.setattr(api, "_turn_runner", _ec_runner(gateway))

    r = client.post("/api/v1/chat/guest/message", json={"message": "q"})

    assert "refused:EC_UNATTRIBUTED" in r.text
    assert records[-1]["principal"] is None


def test_a_worker_the_turn_spawns_acts_for_the_same_person(client, gateway, records, monkeypatch):
    monkeypatch.setattr(api, "_turn_runner", _ec_runner(gateway, via_worker=True))
    cid = _conversation(client, "@alice:example")

    r = _send(client, cid, "@alice:example")

    assert '"chunk": "ok"' in r.text
    assert records[-1]["principal"] == "@alice:example"


def test_two_concurrent_turns_are_each_attributed_to_their_own_person(
    client, gateway, records, monkeypatch
):
    """Both turns are in flight at once on executor threads; neither borrows the other."""
    barrier = threading.Barrier(2, timeout=60)
    monkeypatch.setattr(api, "_turn_runner", _ec_runner(gateway, before=barrier.wait))
    cid_a = _conversation(client, "@alice:example")
    cid_b = _conversation(client, "@bob:example")

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        fa = pool.submit(_send, client, cid_a, "@alice:example")
        fb = pool.submit(_send, client, cid_b, "@bob:example")
        fa.result()
        fb.result()

    assert sorted(r["principal"] for r in records) == ["@alice:example", "@bob:example"]
    assert not any(r.get("blocked") for r in records)


def test_the_binding_does_not_outlive_the_turn(client, gateway, records, monkeypatch):
    from axiom.governance.simple import request_actor_handle

    after: list = []
    monkeypatch.setattr(api, "_turn_runner", _ec_runner(gateway))
    cid = _conversation(client, "@alice:example")
    _send(client, cid, "@alice:example")

    # The executor's threads are reused: a later piece of work on one must start unbound.
    import asyncio

    async def probe():
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, request_actor_handle)

    after.append(asyncio.run(probe()))
    assert after == [(False, None)]


@pytest.fixture(autouse=True)
def _a_node_that_serves_controlled_requests_has_its_audit_key(monkeypatch):
    """A controlled request is refused on a node with no audit key (#2115); these tests are about something else."""
    monkeypatch.setenv("AXIOM_AUDIT_HMAC_KEY", "k" * 32)
