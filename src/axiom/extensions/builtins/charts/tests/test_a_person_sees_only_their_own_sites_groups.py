# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A signed-in person held to a site sees that site's groups and no other site's.

A prebuilt group is the node's, offered to every account. On a node that hosts more than one
site that meant a person at one site opened Charts and was shown another site's groups, and
a chart of one drew, because a group's source (an export, a snapshot, a kit) is a file on the
node and is read with no question asked of the caller's scope. The listing and the chart-data
verbs now ask the one site scope (:mod:`axiom.infra.site_scope`), and a site the caller may not
read answers exactly as a site that is not registered here.
"""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.charts import demo, prebuilt, role_groups
from axiom.extensions.builtins.charts import kinds_group as kg
from axiom.extensions.builtins.charts.tests.test_a_role_group_chart_draws_its_series_against_a_reference import (  # noqa: F401
    study,
)
from axiom.extensions.builtins.charts.tests.test_mvp_03_kinds_group import (  # noqa: F401
    _ctx,
    site,
)
from axiom.infra import site_authority as sa


@pytest.fixture
def held():
    """Hold this request to a site, as the authz middleware does for a verified credential."""
    tokens = []

    def _hold(site_id: str) -> None:
        tokens.append(sa.bind_caller_site(site_id, principal="@probe:" + site_id))

    yield _hold
    for token in reversed(tokens):
        sa.unbind_caller_site(token)


def _ids(state) -> list[str]:  # noqa: ANN001
    return [g["id"] for g in prebuilt.listing(state)]


def test_a_person_at_another_site_is_not_shown_this_sites_group(site, held) -> None:  # noqa: F811
    _, state = site
    held("site-b")
    assert "kinds-site-a" not in _ids(state)


def test_the_nodes_own_demo_is_shown_to_everybody(site, held) -> None:  # noqa: F811
    _, state = site
    held("site-b")
    assert _ids(state) == [demo.GROUP_ID]


def test_a_person_at_the_site_sees_its_group_first(site, held) -> None:  # noqa: F811
    _, state = site
    held("site-a")
    assert _ids(state) == ["kinds-site-a", demo.GROUP_ID]


def test_a_caller_held_to_no_site_sees_every_group_as_before(site) -> None:  # noqa: F811
    _, state = site
    assert _ids(state) == ["kinds-site-a", demo.GROUP_ID]


def test_another_sites_chart_answers_as_a_site_that_is_not_registered(site, held) -> None:  # noqa: F811
    cfg, state = site
    spec = kg.build_group(cfg)["graphs"][0]["spec"]
    params = spec["data"]["verb"]["params"]
    held("site-b")
    with pytest.raises(kg.KindsError) as refused:
        kg.resolve_data(params, state_dir=state)
    with pytest.raises(kg.KindsError) as unknown:
        kg.resolve_data({**params, "site": "site-nowhere"}, state_dir=state)
    assert str(refused.value) == str(unknown.value).replace("site-nowhere", "site-a")


def test_the_same_holds_through_the_page_figure_source(site, held) -> None:  # noqa: F811
    from axiom.extensions.builtins.charts.skills import _figure_source

    cfg, state = site
    spec = kg.build_group(cfg)["graphs"][0]["spec"]
    resolve = _figure_source(_ctx(state, "probe@local"))
    assert resolve(spec, spec["data"], None)  # the site's own person, or the terminal, still reads it
    held("site-b")
    with pytest.raises(kg.KindsError, match="no chart-kinds config is registered"):
        resolve(spec, spec["data"], None)


def test_a_role_group_is_listed_and_drawn_for_its_own_site_only(study, held) -> None:  # noqa: F811
    cfg, state = study
    group = role_groups.build_group(cfg, state_dir=state)
    params = group["graphs"][0]["spec"]["data"]["verb"]["params"]
    assert group["id"] in _ids(state)
    assert role_groups.resolve_data(params, state_dir=state)

    held("another-site")
    assert group["id"] not in _ids(state)
    with pytest.raises(role_groups.RoleGroupError) as refused:
        role_groups.resolve_data(params, state_dir=state)
    with pytest.raises(role_groups.RoleGroupError) as unknown:
        role_groups.resolve_data({**params, "site": "site-nowhere"}, state_dir=state)
    assert str(refused.value) == str(unknown.value).replace("site-nowhere", cfg.site)


def test_a_role_group_is_shown_to_a_person_held_to_its_site(study, held) -> None:  # noqa: F811
    cfg, state = study
    held(cfg.site)
    assert f"{role_groups.find_template(cfg.template, base=cfg.base).id}-{cfg.site}" in _ids(state)


def test_a_table_group_is_listed_for_its_own_site_only(tmp_path, held) -> None:
    import json

    from axiom.extensions.builtins.charts import table_groups as tg

    store = tg._store(tmp_path)
    store.mkdir(parents=True)
    (store / "g.json").write_text(json.dumps({"config": {"table_group": {"site": "site-a"}}, "tables": {}}))
    assert [tg._site_of(r) for r in tg.registered_all(tmp_path)] == ["site-a"]
    held("site-b")
    assert tg.registered_all(tmp_path) == []


def test_the_demo_still_draws_for_a_person_held_to_a_site(site, held) -> None:  # noqa: F811
    _, state = site
    held("site-b")
    group = next(g for g in prebuilt.listing(state) if g["id"] == demo.GROUP_ID)
    spec = group["graphs"][0]["spec"]
    assert kg.resolve_data(spec["data"]["verb"]["params"], state_dir=state)


def test_building_another_sites_group_is_refused_the_same_way(site, held) -> None:  # noqa: F811
    from axiom.extensions.builtins.charts.skills import kinds_group

    _, state = site
    held("site-b")
    out = kinds_group({"site": "site-a"}, _ctx(state, "probe@local"))
    assert not out.ok and "no chart-kinds config is registered for site-a" in out.errors[0]


def test_a_role_group_says_the_newest_day_it_holds_readings_for(study) -> None:  # noqa: F811
    cfg, state = study
    group = role_groups.build_group(cfg, state_dir=state)
    assert group["days"], "the fixture holds at least one day"
    assert group["latest_day"] == group["days"][-1]["date"]


def test_the_owners_grant_still_lists_and_draws_every_site(site) -> None:  # noqa: F811
    cfg, state = site
    token = sa.bind_caller_site("site-b", every_site=True, principal="@owner")
    try:
        assert _ids(state) == ["kinds-site-a", demo.GROUP_ID]
        spec = kg.build_group(cfg)["graphs"][0]["spec"]
        assert kg.resolve_data(spec["data"]["verb"]["params"], state_dir=state)
    finally:
        sa.unbind_caller_site(token)


def test_a_person_who_chose_one_site_in_the_selector_is_listed_that_site_only(site) -> None:  # noqa: F811
    _, state = site
    chosen = sa.bind_selected_sites(frozenset({"site-b"}))
    try:
        assert _ids(state) == [demo.GROUP_ID]
    finally:
        sa.unbind_selected_sites(chosen)


def test_what_one_caller_was_matched_is_not_kept_for_the_next(study, held) -> None:  # noqa: F811
    """The index a question is matched against is kept for an hour; whose it is, is asked each time."""
    from axiom.extensions.builtins.charts import prebuilt_match as pm

    cfg, state = study
    pm.clear_cache()
    try:
        assert [g.site for g in pm.index(state, principal="@owner")] == [cfg.site]
        held("another-site")
        assert pm.index(state, principal="@guest") == ()
    finally:
        pm.clear_cache()


def test_an_index_first_asked_by_another_sites_person_still_serves_the_sites_own(study) -> None:  # noqa: F811
    from axiom.extensions.builtins.charts import prebuilt_match as pm

    cfg, state = study
    pm.clear_cache()
    token = sa.bind_caller_site("another-site", principal="@guest")
    try:
        assert pm.index(state, principal="@guest") == ()
    finally:
        sa.unbind_caller_site(token)
    try:
        assert [g.site for g in pm.index(state, principal="@owner")] == [cfg.site]
    finally:
        pm.clear_cache()


def test_another_sites_events_answer_as_a_site_with_none(tmp_path, monkeypatch, held) -> None:
    """A group's event layers are read by site: another site's answer is the one a site with no events gets."""
    from datetime import UTC, datetime

    from axiom.extensions.builtins.charts import event_families as ef
    from axiom.extensions.builtins.charts import timeline_events as te

    start, end = datetime(2026, 9, 10, tzinfo=UTC), datetime(2026, 9, 11, tzinfo=UTC)
    row = {"site": "site-a", "event_id": "e1", "kind": "update", "start_at": start.replace(hour=3),
           "end_at": None, "open": False, "label": "an update", "note": "", "confidence": None, "basis": "ledger",
           "attributes": {}}
    family = next(f for f in ef.core_families())
    seen: list[str] = []

    def reader(site_id, lo, hi, principal):  # noqa: ANN001, ARG001
        seen.append(site_id)
        return [row] if site_id == "site-a" else []

    te.register_source(family.source, reader)
    reg = ef.Registry()
    reg.add(family)
    ask = {"from": start.isoformat(), "to": end.isoformat(), "families": [family.id]}
    try:
        own = te.read_events({**ask, "site": "site-a"}, registry=reg)
        assert own["refused"] is None and len(own["items"]) == 1
        held("site-b")
        seen.clear()
        other = te.read_events({**ask, "site": "site-a"}, registry=reg)
        nowhere = te.read_events({**ask, "site": "site-nowhere"}, registry=reg)
    finally:
        te.unregister_source(family.source)
    assert other["items"] == [] and other == nowhere
    assert "site-a" not in seen, "another site's events are not read at all"


def test_the_http_listing_is_the_callers_own_sites(site, monkeypatch) -> None:  # noqa: F811
    """Over HTTP, as the authz middleware binds the session's site for the request."""
    from types import SimpleNamespace

    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from axiom.extensions.builtins.charts.api import register_routes

    cfg, state = site
    monkeypatch.setenv("AXI_STATE_DIR", str(state))
    monkeypatch.setattr("axiom.infra.paths.get_user_state_dir", lambda: state)
    app = fastapi.FastAPI()
    who = {"site": "", "every": False}

    @app.middleware("http")
    async def _signed_in(request, call_next):  # noqa: ANN001
        request.state.user = SimpleNamespace(email="probe@local")
        token = sa.bind_caller_site(who["site"] or None, every_site=who["every"], principal="@probe")
        try:
            return await call_next(request)
        finally:
            sa.unbind_caller_site(token)

    router = fastapi.APIRouter()
    register_routes(router)
    app.include_router(router, prefix="/api/v1")
    c = TestClient(app)

    def listed() -> list[str]:
        return [g["id"] for g in c.get("/api/v1/charts/groups").json()["prebuilt"]]

    spec = kg.build_group(cfg)["graphs"][0]["spec"]
    who["site"] = "site-a"
    assert listed() == ["kinds-site-a", demo.GROUP_ID]
    assert c.post("/api/v1/charts/render", json={"spec": spec}).status_code == 200
    who["site"] = "site-b"
    assert listed() == [demo.GROUP_ID]
    refused = c.post("/api/v1/charts/render", json={"spec": spec})
    unknown_spec = {**spec, "data": {**spec["data"], "verb": {**spec["data"]["verb"], "params": {
        **spec["data"]["verb"]["params"], "site": "site-nowhere"}}}}
    unknown = c.post("/api/v1/charts/render", json={"spec": unknown_spec})
    # Drawn as the card of a chart that cannot be read, in the words a site not registered here gets.
    assert refused.status_code == unknown.status_code
    assert "no chart-kinds config is registered" in refused.text
    assert refused.json()["svg"] == unknown.json()["svg"].replace("site-nowhere", "site-a")
    who.update(site="site-b", every=True)
    assert listed() == ["kinds-site-a", demo.GROUP_ID]
