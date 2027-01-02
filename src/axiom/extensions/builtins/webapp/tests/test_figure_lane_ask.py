# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A question about a chart is answered on ``/api/v1``, through the platform's own model.

A site's chart lane forwarded "ask" to a model address configured for that site, beside
the platform's own chat. Here the question goes through the same path the browser's chat
uses (the process gateway, a headless turn with its authorization, audit and deadline),
scoped to the site the chart belongs to, and carrying what the person was looking at.

Acceptance rows (the site lane's ask tests in the platform's terms, plus the platform's
own boundary):

- FA-1: the question reaches the model with the chart's context: the site (on the session
  and in the prompt), the channels, the window and what the person saw; the answer cites
  that context.
- FA-2: the prompt holds the answer to the site's chart data, and says to say so when the
  data does not answer it.
- FA-3: a model fault is an answer about the fault, never a 500.
- FA-4: with no model configured the answer is one plain sentence naming the fix.
- FA-5: a body that is not JSON, or an empty question, is 422.
- FA-6: a site out of scope is 404, and nothing reaches the model.
- FA-7: what the person saw is bounded before it is sent.
"""

from __future__ import annotations

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

IN_SCOPE = "site-a"
OUT_OF_SCOPE = "site-b"


@pytest.fixture
def lane(monkeypatch):
    from axiom.extensions.builtins.chat import api as chat_api
    from axiom.extensions.builtins.webapp import bound_web
    from axiom.extensions.builtins.webapp.api import views as views_api
    from axiom.extensions.builtins.webapp.api.catalog import register_catalog_routes
    from axiom.extensions.builtins.webapp.catalog import figure_ask
    from axiom.infra import site_scope

    monkeypatch.setattr(bound_web, "forwarding", lambda: False)
    monkeypatch.setattr(site_scope, "resolve",
                        lambda *a, **k: site_scope.SiteScope(sites=frozenset({IN_SCOPE})))
    monkeypatch.setattr(views_api, "principal_of", lambda request: "@ann:home")

    state = {"calls": [], "reply": "the inlet held steady", "raise": None, "ready": (True, "")}

    def runner(session, user_input, render, *, tenant_id=None):
        state["calls"].append({"site": session.site_id, "principal": session.principal_id,
                               "prompt": user_input})
        if state["raise"] is not None:
            raise state["raise"]
        return state["reply"]

    chat_api.set_turn_runner(runner)
    monkeypatch.setattr(figure_ask, "model_ready", lambda: state["ready"])

    app = fastapi.FastAPI()
    router = fastapi.APIRouter(prefix="/api/v1")
    register_catalog_routes(router)
    app.include_router(router)
    yield TestClient(app), state
    chat_api.reset_turn_runner()


def _ask(client, site=IN_SCOPE, **body):
    body.setdefault("question", "was the inlet steady?")
    return client.post(f"/api/v1/sites/{site}/ask", json=body)


# FA-1
def test_the_question_reaches_the_model_with_the_chart_context(lane):
    client, state = lane
    r = _ask(client, channels=["feed1:inlet", "feed1:outlet"], t_from="2026-12-01T08:00:00Z",
             t_to="2026-12-01T18:00:00Z", context="Inlet 41.2 C at 12:00")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["answer"] == "the inlet held steady"
    call = state["calls"][0]
    assert call["site"] == IN_SCOPE and call["principal"] == "@ann:home"
    for piece in (IN_SCOPE, "feed1:inlet", "feed1:outlet", "2026-12-01T08:00:00Z",
                  "2026-12-01T18:00:00Z", "Inlet 41.2 C at 12:00", "was the inlet steady?"):
        assert piece in call["prompt"]
    assert body["cited"] == {"site": IN_SCOPE, "channels": ["feed1:inlet", "feed1:outlet"],
                             "window": {"t_from": "2026-12-01T08:00:00Z",
                                        "t_to": "2026-12-01T18:00:00Z"}}


# FA-2
def test_the_prompt_holds_the_answer_to_the_sites_chart_data(lane):
    client, state = lane
    _ask(client)
    prompt = state["calls"][0]["prompt"]
    assert "only from this site's chart data" in prompt
    assert "say so" in prompt


# FA-3
def test_a_model_fault_is_an_answer_not_a_500(lane):
    client, state = lane
    state["raise"] = RuntimeError("upstream timed out")
    r = _ask(client)
    assert r.status_code == 200
    assert r.json()["ok"] is False and "could not answer" in r.json()["answer"]


# FA-4
def test_with_no_model_the_answer_names_the_fix(lane):
    client, state = lane
    state["ready"] = (False, "")
    r = _ask(client)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False and "connect list" in body["answer"]
    assert state["calls"] == []


# FA-5
def test_a_bad_body_is_422(lane):
    client, _ = lane
    assert client.post(f"/api/v1/sites/{IN_SCOPE}/ask", content=b"not json").status_code == 422
    assert _ask(client, question="   ").status_code == 422


# FA-6
def test_a_site_out_of_scope_is_404_and_nothing_reaches_the_model(lane):
    client, state = lane
    assert _ask(client, site=OUT_OF_SCOPE).status_code == 404
    assert state["calls"] == []


# FA-7
def test_what_the_person_saw_is_bounded(lane):
    from axiom.extensions.builtins.webapp.catalog import figure_ask

    client, state = lane
    _ask(client, context="x" * (figure_ask.MAX_CONTEXT_CHARS * 3))
    assert state["calls"][0]["prompt"].count("x") <= figure_ask.MAX_CONTEXT_CHARS
