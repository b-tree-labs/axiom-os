# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A person may be a member of several sites, and acts in one of them at a time.

ADR-130 section 5: memberships link under one identity and never union. A session
names exactly one site, the active one; switching mints a new session for the
other site with that site's roles; a role at one site says nothing at another.

Each test holds real cookies against the gate and asserts what the next request
sees. Nothing here changes how a read is scoped: the proof that a request still
arrives held to one site is the last section, which asks the platform's own
``tenant_scope`` from behind the real authorization middleware.
"""

from __future__ import annotations

import json
import logging
import tempfile
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from fastapi import APIRouter, FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from axiom.extensions.builtins.webgate import skills as gate_skills  # noqa: E402
from axiom.infra.skills import SkillContext, SkillRegistry  # noqa: E402
from axiom.webauth import (  # noqa: E402  # noqa: E402
    SESSION_COOKIE,
    JsonFileUserStore,
    User,
    get_password_hash,
    issue_session_token,
    live,
    load_user_records,
    memberships,
    upsert_user_record,
)
from axiom.webauth import keys as keys_mod  # noqa: E402
from axiom.webauth.jwt import verify_token  # noqa: E402

ANA = "ana@example.org"
ADMIN_A = "admin-a@example.org"
ADMIN_B = "admin-b@example.org"
OWNER = "owner@example.org"
PASSWORD = "Correct-Horse-9"
ISSUER = "http://testserver"
HOME, SECOND, THIRD = "site-a", "site-b", "site-c"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("AXIOM_SITE", HOME)
    monkeypatch.delenv("WEBAUTH_SIGNING_KEY", raising=False)
    monkeypatch.delenv("WEBAUTH_RETIRED_KEYS", raising=False)
    keys_mod.reset_key_store_for_tests()
    live._reset_for_tests()
    yield
    keys_mod.reset_key_store_for_tests()
    live._reset_for_tests()


@pytest.fixture
def accounts(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "gate-users.json"
    monkeypatch.setenv("AXIOM_GATE_USERS_FILE", str(path))
    pw = get_password_hash(PASSWORD)
    upsert_user_record(path, email=ANA, password_hash=pw, name="Ana", roles=["reader"],
                       site=HOME, attributes={"clearance": "internal"})
    upsert_user_record(path, email=ADMIN_A, password_hash=pw, name="A", roles=["site-admin"],
                       site=HOME)
    upsert_user_record(path, email=ADMIN_B, password_hash=pw, name="B", roles=["site-admin"],
                       site=SECOND)
    upsert_user_record(path, email=OWNER, password_hash=pw, name="O", roles=["owner"], site=HOME)
    return path


def _client(accounts: Path) -> TestClient:
    from axiom.extensions.builtins.webgate.api.routers import build_webgate_router

    app = FastAPI()
    app.include_router(build_webgate_router(
        user_store=JsonFileUserStore(accounts), oidc=None, secure_cookies=False))
    return TestClient(app)


def _record(accounts: Path, email: str = ANA) -> dict:
    (rec,) = [r for r in load_user_records(accounts) if r["email"] == email]
    return rec


def _cookie(accounts: Path, email: str = ANA, **kw) -> str:
    return issue_session_token(User(**_record(accounts, email)), issuer=ISSUER, **kw)


def _as(client: TestClient, cookie: str) -> TestClient:
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE, cookie)
    return client


def _session(client: TestClient) -> str:
    """The one session cookie the client holds."""
    (value,) = [c.value for c in client.cookies.jar if c.name == SESSION_COOKIE]
    return value


def _verify(client: TestClient):
    return client.get("/gate/verify")


def _gate(verb: str, params: dict, actor: str = ""):
    reg = SkillRegistry()
    gate_skills.bind(reg)
    ctx = SkillContext(registry=reg, state_dir=Path(tempfile.mkdtemp()),
                       logger=logging.getLogger("t"), actor=actor)
    return reg.invoke(f"gate.{verb}", params, ctx)


def _grant(site: str = SECOND, roles=("contributor",), email: str = ANA):
    result = _gate("member", {"action": "add", "email": email, "site": site, "role": list(roles)})
    assert result.ok, result.errors
    return result


def _switch(client: TestClient, site: str):
    r = client.post("/gate/site", json={"site": site})
    if r.status_code == 200:
        # A browser replaces the cookie; the test client would keep both.
        _as(client, r.cookies[SESSION_COOKIE])
    return r


# ---------------------------------------------------------------------------
# An account with no extra membership is exactly as it was
# ---------------------------------------------------------------------------


def test_an_account_with_no_extra_membership_acts_in_its_home_site_only(accounts):
    client = _as(_client(accounts), _cookie(accounts))
    r = _verify(client)
    assert r.headers["X-Axiom-User-Site"] == HOME and r.headers["X-Axiom-User-Roles"] == "reader"

    refused = _switch(client, SECOND)
    assert refused.status_code == 404
    assert _verify(client).headers["X-Axiom-User-Site"] == HOME


def test_a_session_token_for_home_carries_no_active_site_claim(accounts):
    claims = verify_token(_cookie(accounts), issuer=ISSUER)
    assert memberships.ACTIVE_SITE_CLAIM not in claims


# ---------------------------------------------------------------------------
# Granting, and who may grant
# ---------------------------------------------------------------------------


def test_the_node_operator_grants_a_membership_with_one_command(accounts):
    result = _grant()
    assert any(SECOND in line for line in result.actions_taken)
    held = memberships.memberships_of(_record(accounts).get("attributes"))
    assert held[SECOND].roles == ("contributor",) and held[SECOND].active
    assert held[SECOND].granted_at


def test_a_membership_names_roles_the_node_defines(accounts):
    result = _gate("member", {"action": "add", "email": ANA, "site": SECOND, "role": ["wizard"]})
    assert not result.ok and "wizard" in " ".join(result.errors)


def test_the_list_of_accounts_shows_each_persons_sites(accounts):
    _grant()
    listed = _gate("list", {"resource": "accounts"})
    (ana,) = [it for it in listed.value["items"] if it["email"] == ANA]
    assert ana["memberships"] == [{"site": SECOND, "roles": ["contributor"]}]
    members = _gate("member", {"action": "list", "site": SECOND})
    assert [(m["email"], m["home"]) for m in members.value["items"]] == [
        (ADMIN_B, True), (ANA, False)]


def test_a_sites_own_administrator_adds_a_person_to_that_site(accounts):
    client = _as(_client(accounts), _cookie(accounts, ADMIN_B))
    r = client.post("/gate/members", json={"email": ANA, "site": SECOND, "roles": ["reader"]})
    assert r.status_code == 200, r.text
    held = memberships.memberships_of(_record(accounts).get("attributes"))
    assert held[SECOND].roles == ("reader",) and "admin-b" in held[SECOND].granted_by


def test_an_administrator_of_one_site_cannot_add_a_person_to_another(accounts):
    client = _as(_client(accounts), _cookie(accounts, ADMIN_A))
    r = client.post("/gate/members", json={"email": ANA, "site": SECOND, "roles": ["reader"]})
    assert r.status_code == 403
    assert HOME in r.json()["detail"]
    assert memberships.member_sites(_record(accounts).get("attributes")) == ()


def test_a_reader_cannot_grant_anything(accounts):
    client = _as(_client(accounts), _cookie(accounts))
    r = client.post("/gate/members", json={"email": ANA, "site": HOME, "roles": ["site-admin"]})
    assert r.status_code == 403


def test_the_owner_adds_a_person_to_any_site(accounts):
    client = _as(_client(accounts), _cookie(accounts, OWNER))
    r = client.post("/gate/members", json={"email": ANA, "site": THIRD, "roles": ["reader"]})
    assert r.status_code == 200, r.text
    assert memberships.member_sites(_record(accounts).get("attributes")) == (THIRD,)


# ---------------------------------------------------------------------------
# Switching: one active site, that site's roles, a new session
# ---------------------------------------------------------------------------


def test_a_member_of_two_sites_acts_in_each_after_switching_and_never_in_both(accounts):
    _grant()
    client = _as(_client(accounts), _cookie(accounts))
    home_cookie = _session(client)

    r = _switch(client, SECOND)
    assert r.status_code == 200, r.text
    assert r.json()["site"] == SECOND and r.json()["roles"] == ["contributor"]
    second_cookie = _session(client)
    assert second_cookie and second_cookie != home_cookie

    seen = _verify(client)
    assert seen.headers["X-Axiom-User-Site"] == SECOND
    assert seen.headers["X-Axiom-User-Roles"] == "contributor"

    back = _switch(client, HOME)
    assert back.status_code == 200 and back.json()["roles"] == ["reader"]
    seen = _verify(client)
    assert seen.headers["X-Axiom-User-Site"] == HOME
    assert seen.headers["X-Axiom-User-Roles"] == "reader"


def test_a_third_site_is_refused_and_the_refusal_names_only_the_persons_own_sites(accounts):
    _grant()
    client = _as(_client(accounts), _cookie(accounts))
    r = _switch(client, THIRD)
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert HOME in detail and SECOND in detail and THIRD not in detail
    # The same answer for a site that exists and one that does not.
    assert _switch(client, "no-such-site").json()["detail"] == detail


def test_switching_does_not_make_a_session_fresher_or_longer(accounts):
    _grant()
    first = _cookie(accounts, amr=("pwd", "otp"), auth_time=1_700_000_000)
    client = _as(_client(accounts), first)
    assert _switch(client, SECOND).status_code == 200
    before = verify_token(first, issuer=ISSUER)
    after = verify_token(_session(client), issuer=ISSUER)
    assert after["auth_time"] == before["auth_time"] == 1_700_000_000
    assert after["amr"] == ["pwd", "otp"]
    assert after["exp"] <= before["exp"]
    assert after[memberships.ACTIVE_SITE_CLAIM] == SECOND


def test_a_role_at_home_says_nothing_at_the_other_site(accounts):
    """Classification holds across memberships: nothing held at one site widens another."""
    _grant(email=ADMIN_A, roles=("reader",))
    client = _as(_client(accounts), _cookie(accounts, ADMIN_A))
    assert _switch(client, SECOND).status_code == 200
    assert _verify(client).headers["X-Axiom-User-Roles"] == "reader"
    # Acting in the second site as a reader, the home site's governing role grants nothing.
    r = client.post("/gate/members", json={"email": ANA, "site": SECOND, "roles": ["reader"]})
    assert r.status_code == 403


def test_the_membership_record_is_not_a_fact_about_the_person(accounts):
    from axiom.webauth import session_from_cookies

    _grant()
    client = _as(_client(accounts), _cookie(accounts))
    assert _switch(client, SECOND).status_code == 200
    claims = session_from_cookies({SESSION_COOKIE: _session(client)},
                                  issuer=ISSUER)
    assert claims["attributes"] == {"clearance": "internal"}


def test_the_identity_a_page_reads_lists_the_persons_sites_and_the_active_one(accounts):
    _grant()
    client = _as(_client(accounts), _cookie(accounts))
    me = client.get("/gate/me").json()
    assert me["site"] == HOME
    assert me["sites"] == [
        {"site": HOME, "name": HOME, "home": True, "active": True},
        {"site": SECOND, "name": SECOND, "home": False, "active": False},
    ]
    _switch(client, SECOND)
    me = client.get("/gate/me").json()
    assert me["site"] == SECOND and [s["active"] for s in me["sites"]] == [False, True]


def test_a_person_with_one_site_is_told_of_one_site(accounts):
    me = _as(_client(accounts), _cookie(accounts)).get("/gate/me").json()
    assert me["sites"] == [{"site": HOME, "name": HOME, "home": True, "active": True}]


# ---------------------------------------------------------------------------
# Sign-in lands where the person last acted
# ---------------------------------------------------------------------------


def test_signing_in_again_lands_on_the_site_last_used(accounts):
    _grant()
    client = _as(_client(accounts), _cookie(accounts))
    assert _switch(client, SECOND).status_code == 200

    fresh = _client(accounts)
    r = fresh.post("/gate/session", json={"email": ANA, "password": PASSWORD})
    assert r.status_code == 200, r.text
    seen = _verify(fresh)
    assert seen.headers["X-Axiom-User-Site"] == SECOND
    assert seen.headers["X-Axiom-User-Roles"] == "contributor"


def test_switching_home_is_remembered_too(accounts):
    _grant()
    client = _as(_client(accounts), _cookie(accounts))
    _switch(client, SECOND)
    _switch(client, HOME)
    fresh = _client(accounts)
    fresh.post("/gate/session", json={"email": ANA, "password": PASSWORD})
    assert _verify(fresh).headers["X-Axiom-User-Site"] == HOME


# ---------------------------------------------------------------------------
# Removing a membership ends that site's sessions and nothing else
# ---------------------------------------------------------------------------


def test_removing_a_membership_ends_the_sessions_on_that_site_only(accounts):
    _grant()
    home = _as(_client(accounts), _cookie(accounts))
    other = _as(_client(accounts), _cookie(accounts))
    assert _switch(other, SECOND).status_code == 200

    result = _gate("member", {"action": "remove", "email": ANA, "site": SECOND})
    assert result.ok, result.errors

    assert _verify(other).status_code == 401
    still = _verify(home)
    assert still.status_code == 200 and still.headers["X-Axiom-User-Site"] == HOME
    held = memberships.memberships_of(_record(accounts).get("attributes"))
    assert held[SECOND].revoked_at and not held[SECOND].active


def test_a_removed_member_cannot_switch_back_and_signs_in_at_home(accounts):
    _grant()
    client = _as(_client(accounts), _cookie(accounts))
    _switch(client, SECOND)
    _gate("member", {"action": "remove", "email": ANA, "site": SECOND})

    fresh = _client(accounts)
    fresh.post("/gate/session", json={"email": ANA, "password": PASSWORD})
    assert _verify(fresh).headers["X-Axiom-User-Site"] == HOME
    assert _switch(fresh, SECOND).status_code == 404


def test_granting_again_restores_the_membership(accounts):
    _grant()
    _gate("member", {"action": "remove", "email": ANA, "site": SECOND})
    _grant(roles=("reader",))
    client = _as(_client(accounts), _cookie(accounts))
    assert _switch(client, SECOND).json()["roles"] == ["reader"]


def test_a_malformed_membership_reads_as_no_membership(accounts):
    upsert_user_record(accounts, email=ANA, password_hash=None, overwrite=True,
                       attributes={"clearance": "internal",
                                   memberships.MEMBERSHIPS: {SECOND: "contributor", "": {}}})
    client = _as(_client(accounts), _cookie(accounts))
    assert _verify(client).status_code == 200
    assert _switch(client, SECOND).status_code == 404


def test_a_forged_active_site_claim_ends_the_session(accounts):
    """A token naming a site the account does not hold is no session at all."""
    forged = issue_session_token(User(**_record(accounts)), issuer=ISSUER, active_site=SECOND)
    assert verify_token(forged, issuer=ISSUER)[memberships.ACTIVE_SITE_CLAIM] == SECOND
    assert _verify(_as(_client(accounts), forged)).status_code == 401


# ---------------------------------------------------------------------------
# Keys: one site each, and only a site the person is acting in
# ---------------------------------------------------------------------------


def _decision(accounts: Path, client: TestClient, wanted: str = ""):
    from axiom.extensions.builtins.webgate.api.self_key_route import self_service_decision
    from axiom.webauth import session_from_cookies

    claims = session_from_cookies({SESSION_COOKIE: _session(client)},
                                  issuer=ISSUER)
    return self_service_decision(claims, wanted)


def test_a_key_minted_while_acting_in_a_site_is_for_that_site_with_its_roles(accounts):
    _grant()
    client = _as(_client(accounts), _cookie(accounts))
    _switch(client, SECOND)
    grant = _decision(accounts, client)
    assert grant.site == SECOND and tuple(grant.roles) == ("contributor",)
    # Acting in the second site, a key for home is not on offer: its scopes would be
    # the second site's roles applied to the home site.
    refused = _decision(accounts, client, HOME)
    assert getattr(refused, "status", None) == 403


def test_a_home_session_cannot_mint_a_key_for_a_site_it_is_only_a_member_of(accounts):
    _grant()
    client = _as(_client(accounts), _cookie(accounts))
    assert _decision(accounts, client).site == HOME
    assert getattr(_decision(accounts, client, SECOND), "status", None) == 403


# ---------------------------------------------------------------------------
# The read path is untouched: a request still arrives held to one site
# ---------------------------------------------------------------------------


@pytest.fixture
def held_app(accounts, monkeypatch, tmp_path):
    """A route behind the platform's real authz middleware that reports its own scope."""
    from axiom.extensions.builtins.http.authz_hook import build_authz_hook, build_session_resolver
    from axiom.extensions.builtins.http.middleware import MiddlewareConfig, install_middleware
    from axiom.extensions.builtins.webgate.api.routers import build_webgate_router
    from axiom.governance import Decision, Verdict
    from axiom.infra import site_authority as sa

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
    app.include_router(build_webgate_router(
        user_store=JsonFileUserStore(accounts), oidc=None, secure_cookies=False))
    router = APIRouter(prefix="/api/v1")

    @router.get("/scope")
    def scope(asked: str = ""):
        out = {"held": sa.tenant_scope(), "every_site": sa.caller_reads_every_site()}
        if asked:
            try:
                sa.authorize_site(asked, principal="@person")
                out["asked"] = "read"
            except sa.SiteNotAuthorized as exc:
                out["asked"] = str(exc)
        return out

    app.include_router(router)
    yield TestClient(app)
    sa._reset_default_site_context()


def test_a_request_is_held_to_the_active_site_and_refused_the_others_by_name(accounts, held_app):
    _grant()
    client = _as(held_app, _cookie(accounts))
    assert client.get("/api/v1/scope").json() == {"held": HOME, "every_site": False}

    assert _switch(client, SECOND).status_code == 200
    seen = client.get("/api/v1/scope", params={"asked": HOME}).json()
    assert seen["held"] == SECOND and seen["every_site"] is False
    # Acting in the second site, the person's own home site is refused like any other.
    assert seen["asked"] != "read" and SECOND in seen["asked"]

    third = client.get("/api/v1/scope", params={"asked": THIRD}).json()
    assert third["asked"] != "read" and SECOND in third["asked"]


def test_the_grant_and_the_switch_are_written_to_the_audit_trail(accounts, tmp_path, monkeypatch):
    seen: list[dict] = []
    from axiom.extensions.builtins.webgate.api import membership_route

    monkeypatch.setattr(membership_route, "_audit", lambda **kw: seen.append(kw))
    owner = _as(_client(accounts), _cookie(accounts, OWNER))
    owner.post("/gate/members", json={"email": ANA, "site": SECOND, "roles": ["reader"]})
    ana = _as(_client(accounts), _cookie(accounts))
    _switch(ana, SECOND)
    kinds = [e["action"] for e in seen]
    assert kinds == ["gate.member.add", "gate.site.switch"]
    assert json.dumps(seen[1]["params"]) == json.dumps({"from": HOME, "to": SECOND})
