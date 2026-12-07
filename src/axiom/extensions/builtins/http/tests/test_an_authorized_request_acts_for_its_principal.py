# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A request the authz seam allowed acts for the principal it verified (#2676).

The model gateway attributes a call to the bound actor. A served handler that calls it on
a person's behalf (the OpenAI-compatible ``/v1`` surface, the agent mount) must find that
person bound, in an async handler and in a sync one Starlette runs on its thread pool, and
must never find the node's process identity instead.
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from axiom.extensions.builtins.http.middleware import (
    AuthzDecision,
    MiddlewareConfig,
    install_middleware,
)
from axiom.governance.simple import request_actor_handle


def _app(principal: str) -> FastAPI:
    app = FastAPI()
    install_middleware(
        app,
        MiddlewareConfig(
            request_logging=False,
            authz=lambda _request: AuthzDecision(allow=True, principal=principal),
        ),
    )

    @app.get("/sync")
    def sync_handler():
        return {"actor": list(request_actor_handle())}

    @app.get("/async")
    async def async_handler():
        return {"actor": list(request_actor_handle())}

    return app


def test_a_sync_and_an_async_handler_act_for_the_verified_principal(monkeypatch):
    monkeypatch.setenv("AXIOM_ACTOR", "@process:node")
    client = TestClient(_app("@alice:example"))

    assert client.get("/sync").json() == {"actor": [True, "@alice:example"]}
    assert client.get("/async").json() == {"actor": [True, "@alice:example"]}


def test_the_binding_is_gone_after_the_request(monkeypatch):
    client = TestClient(_app("@alice:example"))
    client.get("/sync")

    assert request_actor_handle() == (False, None)
