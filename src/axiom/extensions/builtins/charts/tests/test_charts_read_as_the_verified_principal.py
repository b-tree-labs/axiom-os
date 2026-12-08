# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The charts routes read filed tables as the principal the authz seam verified (#2685).

The Library files a table as the seam's handle (``@<slug(sub)>:gate``), and gold keys it by
that handle's site. ``principal_of`` answers the session's raw ``sub``, which names no site,
so a chart that read as it matched no filed table. The routes that read gold for a viewer
read as ``request.state.principal`` and fall back to ``principal_of`` only when no seam ran;
the saved-chart catalog stays keyed by ``principal_of`` so nobody's saved charts move.

- VP-1  registering a table group resolves table names as the verified handle
- VP-2  POST /charts/render draws a filed-table chart as the verified handle
- VP-3  a saved filed-table chart is found under the session's key and drawn as the handle
- VP-4  with no seam, the routes still read as the session's principal (the fallback)
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from axiom.extensions.builtins.charts import prebuilt
from axiom.extensions.builtins.charts import saved as catalog
from axiom.extensions.builtins.charts import table_groups as tg
from axiom.extensions.builtins.charts.tests.test_a_group_draws_from_a_filed_table import COLUMNS, ROWS
from axiom.extensions.builtins.data_platform.filed_tables import site_of

RAW_SUB = "x@example.edu"
HANDLE = "@x_example.edu:gate"
TABLE = {"ref": "library:item-9", "item_id": "item-9", "name": "critical_states", "title": "critical_states",
         "row_count": 3, "filed_by": HANDLE, "filed_at": "2026-12-04T10:00:00Z",
         "version": {"number": 1, "sha256": "cd" * 32}, "site": "gate", "owner": HANDLE}

CONFIG = """
[table_group]
id = "critical-states-gate"
name = "Critical states · Gate"
site = "gate"
kind = "site"
visibility = "shown"

[tables]
m = "critical_states"

[[charts]]
id = "change-vs-load"
kind = "scatter"
table = "m"
title = "Change against load"
subtitle = "Each point one measurement"
x = "load_kw"
y = "change"
group_by = "day"
"""


def _readable(principal: Any) -> bool:
    """Gold's rule, reduced: the table's site is the reader's site and the reader owns it."""
    handle = str(getattr(principal, "handle", principal) or "")
    return site_of(handle, None) == TABLE["site"] and handle == TABLE["owner"]


class _Gold:
    """Stands in for the two served data verbs, keyed the way gold keys a filed table."""

    def __init__(self) -> None:
        self.readers: list[str] = []

    def catalog(self, principal: Any) -> list[dict[str, Any]]:
        return [{**TABLE, "columns": COLUMNS}] if _readable(principal) else []

    def read(self, params: dict[str, Any], principal: str, context: Any = None) -> dict[str, Any]:
        self.readers.append(principal)
        if not _readable(principal):
            raise LookupError(f"no filed table {params.get('dataset')!r} that you can read")
        wanted = params.get("columns") or [c["name"] for c in COLUMNS]
        cols = [c for c in COLUMNS if c["name"] in wanted or c.get("uncertainty_of") in wanted]
        return {"data": {"table": TABLE, "columns": cols,
                         "rows": [{c["name"]: r[c["name"]] for c in cols} for r in ROWS]},
                "units": {c["name"]: c["unit"] for c in cols if c.get("unit")},
                "provenance": {"tier": "gold", "version": TABLE["version"]}}


@pytest.fixture
def node(tmp_path, monkeypatch):
    """A charts router behind a session (raw sub) and, by default, a seam that bound the handle."""
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from axiom.extensions.builtins.charts.api import register_routes

    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("AXI_STATE_DIR", str(state))
    monkeypatch.setattr("axiom.infra.paths.get_user_state_dir", lambda: state)
    gold = _Gold()
    monkeypatch.setattr(tg, "catalog_for", gold.catalog)
    monkeypatch.setattr(tg, "read_table", gold.read)
    seam = {"principal": HANDLE}

    app = fastapi.FastAPI()

    @app.middleware("http")
    async def _signed_in(request, call_next):  # noqa: ANN001
        request.state.user = SimpleNamespace(sub=RAW_SUB)
        if seam["principal"]:
            request.state.principal = seam["principal"]
        return await call_next(request)

    router = fastapi.APIRouter()
    register_routes(router)
    app.include_router(router, prefix="/api/v1")
    config = tmp_path / "group.toml"
    config.write_text(CONFIG)
    return SimpleNamespace(client=TestClient(app), state=state, gold=gold, seam=seam, config=str(config))


def _spec(state) -> dict[str, Any]:
    group = next(g for g in prebuilt.listing(state) if g["id"] == "critical-states-gate")
    return next(g for g in group["graphs"] if g["id"] == "change-vs-load")["spec"]


def _register(node) -> Any:
    return node.client.post("/api/v1/charts/table-group", json={"config": node.config})


def _registered(node) -> None:
    """The group registered by its filer, without the route, so a draw test tests only the draw."""
    tg.register(tg.TableGroupConfig.load(node.config), node.state, principal=HANDLE, catalog=node.gold.catalog)


def test_vp1_registering_resolves_table_names_as_the_verified_handle(node):
    res = _register(node)
    assert res.status_code == 200, res.json()
    assert res.json()["tables"]["m"]["ref"] == "library:item-9"


def test_vp2_render_draws_a_filed_table_chart_as_the_verified_handle(node):
    _registered(node)
    res = node.client.post("/api/v1/charts/render", json={"spec": _spec(node.state), "width": 900})
    assert res.status_code == 200, res.json()
    assert node.gold.readers[-1] == HANDLE
    assert "-30" in res.json()["svg"]


def test_vp3_a_saved_table_chart_is_keyed_by_the_session_and_drawn_as_the_handle(node, monkeypatch):
    from axiom.extensions.builtins.scidisplay.unified_spec import catalog_id

    _registered(node)
    spec = _spec(node.state)
    docs = {RAW_SUB: {"groups": [{"name": "Mine", "graphs": [{"id": "g1", "spec": spec}]}]}}
    monkeypatch.setattr(catalog, "_document", lambda principal: docs.get(principal, {}))

    listed = node.client.get("/api/v1/charts/saved")
    assert listed.status_code == 200 and [c["id"] for c in listed.json()["charts"]] == [catalog_id(spec)]
    drawn = node.client.get(f"/api/v1/charts/saved/{catalog_id(spec)}")
    assert drawn.status_code == 200, drawn.json()
    assert node.gold.readers[-1] == HANDLE
    assert drawn.json()["id"] == catalog_id(spec) and "-30" in drawn.json()["svg"]


def test_vp4_with_no_seam_the_routes_read_as_the_session(node):
    _registered(node)
    node.seam["principal"] = None
    res = node.client.post("/api/v1/charts/render", json={"spec": _spec(node.state), "width": 900})
    assert res.status_code == 200
    assert node.gold.readers[-1] == RAW_SUB
    refused = node.client.post("/api/v1/charts/table-group", json={"config": node.config})
    assert refused.status_code == 422
    assert "no filed table named 'critical_states'" in " ".join(refused.json()["problems"])
