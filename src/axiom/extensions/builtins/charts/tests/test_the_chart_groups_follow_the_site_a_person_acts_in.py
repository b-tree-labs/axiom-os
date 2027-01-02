# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The chart groups a person is listed follow the site their session acts in.

A person can hold a membership in a second site and act in one site at a time
(:mod:`axiom.webauth.memberships`). Behind the platform's real authz middleware, the group
listing and a chart's draw answer for the site the session is acting in: the home site's groups
at home, the second site's after switching, and never the site that was left.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from fastapi import APIRouter, FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from axiom.extensions.builtins.charts import demo  # noqa: E402
from axiom.extensions.builtins.charts import kinds_group as kg  # noqa: E402
from axiom.extensions.builtins.charts.tests.test_mvp_03_kinds_group import site  # noqa: E402, F401
from axiom.extensions.builtins.webgate.tests.test_a_person_acts_in_one_of_their_sites_at_a_time import (  # noqa: E402, F401
    HOME,
    OWNER,
    SECOND,
    _as,
    _cookie,
    _grant,
    _isolated,
    _switch,
    accounts,
)
from axiom.webauth import JsonFileUserStore  # noqa: E402


@pytest.fixture
def node(site, accounts, monkeypatch, tmp_path):  # noqa: F811
    """The chart routes and the sign-in routes behind the real authz middleware; ``site`` registered site-a's group."""
    from axiom.extensions.builtins.charts.api import register_routes
    from axiom.extensions.builtins.http.authz_hook import build_authz_hook, build_session_resolver
    from axiom.extensions.builtins.http.middleware import MiddlewareConfig, install_middleware
    from axiom.extensions.builtins.webgate.api.routers import build_webgate_router
    from axiom.governance import Decision, Verdict
    from axiom.infra import site_authority as sa

    cfg, state = site
    assert cfg.site == HOME
    monkeypatch.setenv("AXI_STATE_DIR", str(state))
    monkeypatch.setattr("axiom.infra.paths.get_user_state_dir", lambda: state)
    monkeypatch.delenv("AXIOM_VARIANT", raising=False)
    monkeypatch.setenv("AXIOM_VARIANTS_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.delenv("AXIOM_SERVED_SITES", raising=False)
    sa._reset_default_site_context()
    hook = build_authz_hook(
        resolve_principal=build_session_resolver(),
        decide_fn=lambda env: Verdict.from_decision(Decision.PERMIT, "ok", "rcpt"),
    )
    app = FastAPI()
    install_middleware(app, MiddlewareConfig(authz=hook))
    app.include_router(build_webgate_router(user_store=JsonFileUserStore(accounts), oidc=None, secure_cookies=False))
    router = APIRouter(prefix="/api/v1")
    register_routes(router)
    app.include_router(router)
    yield TestClient(app), kg.build_group(cfg)["graphs"][0]["spec"]
    sa._reset_default_site_context()


def _listed(client: TestClient) -> list[str]:
    answer = client.get("/api/v1/charts/groups")
    assert answer.status_code == 200, answer.text
    return [g["id"] for g in answer.json()["prebuilt"]]


def _drawn(client: TestClient, spec: dict) -> str:
    answer = client.post("/api/v1/charts/render", json={"spec": spec})
    assert answer.status_code == 200, answer.text
    return answer.json()["svg"]


def test_the_listing_and_the_draw_follow_the_site_the_session_acts_in(accounts, node) -> None:  # noqa: F811
    client, spec = node
    _grant()
    _as(client, _cookie(accounts))
    assert _listed(client) == [f"kinds-{HOME}", demo.GROUP_ID]
    assert "no chart-kinds config is registered" not in _drawn(client, spec)

    assert _switch(client, SECOND).status_code == 200
    assert _listed(client) == [demo.GROUP_ID]
    assert f"no chart-kinds config is registered for &#x27;{HOME}&#x27;" in _drawn(client, spec)

    assert _switch(client, HOME).status_code == 200
    assert _listed(client) == [f"kinds-{HOME}", demo.GROUP_ID]


def test_the_owner_is_listed_every_sites_groups_whatever_site_the_account_is_at(accounts, node) -> None:  # noqa: F811
    from axiom.webauth import load_user_records, upsert_user_record

    client, spec = node
    (rec,) = [r for r in load_user_records(accounts) if r["email"] == OWNER]
    upsert_user_record(accounts, email=OWNER, password_hash=rec["password_hash"], name="O", roles=["owner"],
                       site=SECOND, overwrite=True)
    _as(client, _cookie(accounts, OWNER))
    assert _listed(client) == [f"kinds-{HOME}", demo.GROUP_ID]
    assert "no chart-kinds config is registered" not in _drawn(client, spec)
