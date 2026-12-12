# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The figure lane's palettes and channel names are served from ``/api/v1``.

A site carried its own chart lane beside the platform's, with its own palette
table (the same names drawing different colours) and its own label routes over
the platform's label store. The browser switched between the two lanes by
serving mode, so a palette or a channel name could differ with the mode. These
routes put both on the platform's one lane, so the site's copy can be deleted.

Acceptance rows (ported from the site lane's tests, in the platform's terms):

- FL-1: ``GET /api/v1/palettes`` answers the one registry: every categorical
  palette under ``palettes`` (the shape the picker reads), plus the
  sequential and diverging scales.
- FL-2: the site's palette names (blues, earth, rainbow) resolve, with the
  registry's colours.
- FL-3: ``GET /api/v1/sites/{site}/labels`` answers what each channel is called
  on that site; a site out of scope is 404, never 403.
- FL-4: an unreadable label store answers no names, not an error.
- FL-5: ``PUT /api/v1/sites/{site}/labels/{feed}/{channel}`` names a channel,
  recording who named it; a channel path with slashes is one channel.
- FL-6: naming needs a caller: unsigned is 401.
- FL-7: a body without a usable label, or a label the store refuses, is 422.
- FL-8: naming a channel on a site out of scope is 404.
"""

from __future__ import annotations

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

IN_SCOPE = "site-a"
OUT_OF_SCOPE = "site-b"


@pytest.fixture
def lane(monkeypatch):
    from axiom.extensions.builtins.webapp import bound_web, views
    from axiom.extensions.builtins.webapp.api import views as views_api
    from axiom.extensions.builtins.webapp.api.catalog import register_catalog_routes
    from axiom.infra import site_scope

    monkeypatch.setattr(bound_web, "forwarding", lambda: False)
    monkeypatch.setattr(site_scope, "resolve",
                        lambda *a, **k: site_scope.SiteScope(sites=frozenset({IN_SCOPE})))

    state = {"labels": {IN_SCOPE: {"feed1:ch1": "Inlet"}}, "writes": [], "who": "@ann:home",
             "broken": False}

    def read_labels(site):
        if state["broken"]:
            raise RuntimeError("no label table yet")
        return dict(state["labels"].get(site, {}))

    def write_label(site, feed, channel, label, *, set_by=""):
        if len(label.strip()) > views.store.MAX_LABEL:
            raise views.store.LabelRefused("too long")
        state["writes"].append((site, feed, channel, label, set_by))

    monkeypatch.setattr(views, "read_labels", read_labels)
    monkeypatch.setattr(views, "write_label", write_label)
    monkeypatch.setattr(views_api, "principal_of", lambda request: state["who"])

    app = fastapi.FastAPI()
    router = fastapi.APIRouter(prefix="/api/v1")
    register_catalog_routes(router)
    app.include_router(router)
    return TestClient(app), state


# FL-1
def test_palettes_answer_the_one_registry(lane):
    from axiom.extensions.builtins.scidisplay import palettes

    client, _ = lane
    body = client.get("/api/v1/palettes").json()
    assert body["palettes"] == {k: list(v) for k, v in palettes.CATEGORICAL.items()}
    assert body["sequential"] == {k: list(v) for k, v in palettes.SEQUENTIAL.items()}
    assert body["diverging"] == {k: list(v) for k, v in palettes.DIVERGING.items()}


# FL-2
def test_the_sites_palette_names_resolve(lane):
    client, _ = lane
    named = client.get("/api/v1/palettes").json()["palettes"]
    for name in ("blues", "earth", "rainbow"):
        assert named[name] and all(c.startswith("#") for c in named[name])


# FL-3
def test_labels_answer_for_a_site_in_scope_and_404_outside(lane):
    client, _ = lane
    ok = client.get(f"/api/v1/sites/{IN_SCOPE}/labels")
    assert ok.status_code == 200
    assert ok.json() == {"site": IN_SCOPE, "labels": {"feed1:ch1": "Inlet"}}
    assert client.get(f"/api/v1/sites/{OUT_OF_SCOPE}/labels").status_code == 404


# FL-4
def test_an_unreadable_label_store_answers_no_names(lane):
    client, state = lane
    state["broken"] = True
    r = client.get(f"/api/v1/sites/{IN_SCOPE}/labels")
    assert r.status_code == 200 and r.json()["labels"] == {}


# FL-5
def test_naming_a_channel_records_who_named_it(lane):
    client, state = lane
    r = client.put(f"/api/v1/sites/{IN_SCOPE}/labels/feed1/rack/2/temp", json={"label": "Rack 2"})
    assert r.status_code == 200
    assert r.json() == {"site": IN_SCOPE, "feed": "feed1", "channel": "rack/2/temp", "saved": True}
    assert state["writes"] == [(IN_SCOPE, "feed1", "rack/2/temp", "Rack 2", "@ann:home")]


# FL-6
def test_naming_needs_a_caller(lane):
    client, state = lane
    state["who"] = ""
    r = client.put(f"/api/v1/sites/{IN_SCOPE}/labels/feed1/ch1", json={"label": "x"})
    assert r.status_code == 401 and state["writes"] == []


# FL-7
def test_a_body_without_a_usable_label_is_refused(lane):
    client, state = lane
    assert client.put(f"/api/v1/sites/{IN_SCOPE}/labels/feed1/ch1", content=b"not json",
                      headers={"content-type": "application/json"}).status_code == 422
    assert client.put(f"/api/v1/sites/{IN_SCOPE}/labels/feed1/ch1",
                      json={"label": "x" * 200}).status_code == 422
    assert state["writes"] == []


# FL-8
def test_naming_on_a_site_out_of_scope_is_404(lane):
    client, state = lane
    r = client.put(f"/api/v1/sites/{OUT_OF_SCOPE}/labels/feed1/ch1", json={"label": "x"})
    assert r.status_code == 404 and state["writes"] == []
