# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""`/api/v1/sites` names each site the way the deployment declares it.

The chart page lists sites from this route. It answered ids only, so a deployment's
sites showed as their ids ("site-a") wherever no other lane supplied a name. The names
already live in the deployment's tenant registry (`AXIOM_TENANTS_FILE`, read by
`axiom.infra.tenants`); the route now uses it.

- SN-1: an unbound node labels each site with its declared name.
- SN-2: a site the registry does not name keeps its id as its label.
- SN-3: on a bound node, a label the node gives wins; an empty one falls back to the registry.
"""

from __future__ import annotations

from contextlib import contextmanager

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture
def sites_client(monkeypatch, tmp_path):
    from axiom.extensions.builtins.webapp.api import catalog
    from axiom.extensions.builtins.webapp.catalog import store
    from axiom.infra import site_scope, tenants

    registry = tmp_path / "tenants.toml"
    registry.write_text('[[tenant]]\nid = "site-a"\nname = "Site A, the first"\n')
    monkeypatch.setenv(tenants.TENANTS_FILE_ENV, str(registry))
    tenants._reset_for_tests()
    monkeypatch.setattr(site_scope, "resolve",
                        lambda *a, **k: site_scope.SiteScope(sites=frozenset({"site-a", "site-b"})))

    @contextmanager
    def session():
        yield None

    monkeypatch.setattr(store, "session_scope", session)
    monkeypatch.setattr(store, "read_site_summaries", lambda s: [
        {"site": "site-a", "channels": 2, "rows": 10, "first": "", "last": ""},
        {"site": "site-b", "channels": 1, "rows": 5, "first": "", "last": ""},
    ])
    monkeypatch.setattr(catalog, "_as_of", lambda s: "")

    app = fastapi.FastAPI()
    router = fastapi.APIRouter(prefix="/api/v1")
    catalog.register_catalog_routes(router)
    app.include_router(router)
    yield TestClient(app), catalog, monkeypatch
    tenants._reset_for_tests()


# SN-1, SN-2
def test_an_unbound_node_names_each_site_as_the_deployment_declares(sites_client):
    client, _, _ = sites_client
    rows = {r["site"]: r for r in client.get("/api/v1/sites").json()["sites"]}
    assert rows["site-a"]["label"] == "Site A, the first"
    assert rows["site-b"]["label"] == "site-b"


# SN-3
def test_a_bound_node_keeps_its_own_label_and_fills_an_empty_one(sites_client):
    client, catalog, monkeypatch = sites_client
    monkeypatch.setattr(catalog, "_bound", lambda: True)
    monkeypatch.setattr(catalog, "_forwarded", lambda name, fn: {"served": "node", "value": [
        {"id": "site-a", "label": "", "rows": 10},
        {"id": "site-b", "label": "Site B by the node", "rows": 5},
    ]})
    rows = {r["site"]: r for r in client.get("/api/v1/sites").json()["sites"]}
    assert rows["site-a"]["label"] == "Site A, the first"
    assert rows["site-b"]["label"] == "Site B by the node"
