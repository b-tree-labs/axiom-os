# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A conversation saved without a site belongs to the node's own site.

Two outages had this one cause. The web chat stored a conversation with an empty
site whenever the request's scope was not a single site, and an empty site was
permitted only by an unbounded scope:

- a deploy added a tenants registry, which bounds the scope, and every message to
  an existing conversation answered 404 for five days;
- a signed-in person became held to their own site, and every conversation made
  before that upgrade left their list.

NS-1  one rule, one helper, every conversation route
NS-2  an upgrade keeps history
NS-3  bounding the scope does not refuse the node's own conversations
NS-4  isolation between sites is not weakened
NS-5  a new conversation is stamped with a real site
NS-7  a refusal by site scope is logged

NS-6 (the backfill) is ``test_conversations_with_no_site_are_backfilled.py``.
"""

from __future__ import annotations

import ast
import logging
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from axiom.extensions.builtins.chat import api
from axiom.extensions.builtins.chat.db_models import Base
from axiom.infra import site_authority as sa
from axiom.infra.orchestrator import conversation_site

ALICE = "@alice:local"
OWN = "site-a"
OTHER = "site-b"
PREFIX = "/api/v1/chat"


def _fake_runner(session, content, render, *, tenant_id=None):
    session.add_message("user", content)
    session.add_message("assistant", "ok")
    return "ok"


@pytest.fixture
def chat(monkeypatch, tmp_path):
    for name in ("AXIOM_SERVED_SITES", "AXIOM_SITE", "AXIOM_HOME_SITES", "AXIOM_TENANTS_FILE",
                 "AXIOM_VARIANT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AXIOM_VARIANTS_CONFIG", str(tmp_path / "none.toml"))
    sa._reset_default_site_context()
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True
    )
    Base.metadata.create_all(engine)
    api.set_test_engine(engine)
    monkeypatch.setattr(api, "_principal", lambda request: ALICE)
    monkeypatch.setattr(api, "_turn_runner", _fake_runner)
    router = APIRouter(prefix="/api/v1")
    api.register_routes(router, subpath="/chat")
    app = FastAPI()
    app.include_router(router)
    try:
        yield TestClient(app), router
    finally:
        api.set_test_engine(None)
        api.reset_turn_runner()
        engine.dispose()
        sa._reset_default_site_context()


def _seed(site: str, title: str = "kept") -> str:
    """A conversation as an earlier release stored it: one turn, ``site`` as given."""
    store = api._store()
    s = store.create(site_id=site, principal_id=ALICE)
    s.add_message("user", "question")
    s.add_message("assistant", "answer")
    store.save(s)
    store.rename(s.session_id, title)
    return s.session_id


def _tenants_file(tmp_path, *ids: str) -> str:
    path = tmp_path / "tenants.toml"
    path.write_text("".join(f'[[tenant]]\nid = "{i}"\nname = "{i}"\n\n' for i in ids))
    return str(path)


def _listed(client) -> set[str]:
    r = client.get(PREFIX + "/conversations")
    assert r.status_code == 200, r.text
    return {c["id"] for c in r.json()["conversations"]}


# -- NS-1: every route that names a conversation ----------------------------------------------

#: route (method, path under /chat) -> how to ask it about one conversation, and whether the
#: answer shows the conversation. A route added to the router must be added here or to
#: ``NO_CONVERSATION``; ``test_ns_1_every_route_is_classified`` fails until it is.
def _in_list(r, cid):
    return r.status_code == 200 and cid in {c["id"] for c in r.json()["conversations"]}


def _in_history(r, cid):
    return r.status_code == 200 and cid in {c["id"] for c in r.json()["sessions"]}


def _ok(r, cid):
    return r.status_code < 300


def _subject_set(r, cid):
    # Visible, the conversation is found; the subject named here is not in its log.
    return r.status_code == 200 or r.json() == {"detail": "subject not found"}


def _follow_up(r, cid):
    return r.status_code == 200 and r.json().get("text") == "/next thing"


CONVERSATION_ROUTES = {
    ("GET", "/conversations"):
        (lambda c, cid: c.get(PREFIX + "/conversations"), _in_list),
    ("GET", "/history"):
        (lambda c, cid: c.get(PREFIX + "/history"), _in_history),
    ("GET", "/conversations/{conversation_id}"):
        (lambda c, cid: c.get(f"{PREFIX}/conversations/{cid}"), _ok),
    ("PATCH", "/conversations/{conversation_id}"):  # rename, star, archive, restore
        (lambda c, cid: c.patch(f"{PREFIX}/conversations/{cid}",
                                json={"title": "renamed", "starred": True}), _ok),
    ("DELETE", "/conversations/{conversation_id}"):
        (lambda c, cid: c.delete(f"{PREFIX}/conversations/{cid}"), _ok),
    ("POST", "/conversations/{conversation_id}/messages"):
        (lambda c, cid: c.post(f"{PREFIX}/conversations/{cid}/messages",
                               json={"content": "again"}), _ok),
    # The conversation's subject (the chip): read, set and cleared only when it is visible.
    ("GET", "/conversations/{conversation_id}/subject"):
        (lambda c, cid: c.get(f"{PREFIX}/conversations/{cid}/subject"), _ok),
    ("PUT", "/conversations/{conversation_id}/subject"):
        (lambda c, cid: c.put(f"{PREFIX}/conversations/{cid}/subject", json={"id": "not-in-the-log"}),
         _subject_set),
    ("DELETE", "/conversations/{conversation_id}/subject"):
        (lambda c, cid: c.delete(f"{PREFIX}/conversations/{cid}/subject"), _ok),
    ("POST", "/messages/feedback"):
        (lambda c, cid: c.post(PREFIX + "/messages/feedback",
                               json={"message_id": f"{cid}:1", "rating": "up"}), _ok),
    # Both suggest verbs offer the conversation's follow-up only when it is visible. A hidden
    # conversation is answered like a missing one or another reader's: 200, nothing offered.
    ("POST", "/suggest"):
        (lambda c, cid: c.post(PREFIX + "/suggest",
                               json={"prefix": "", "conversation_id": cid}), _follow_up),
    ("GET", "/suggest"):  # deprecated, kept for released web apps
        (lambda c, cid: c.get(PREFIX + "/suggest", params={"conversation_id": cid}), _follow_up),
}

#: Routes that read or write no stored conversation.
NO_CONVERSATION = {
    ("POST", "/conversations"),  # creates one: NS-5
    ("GET", "/commands"),
    ("POST", "/guest/message"),  # an ephemeral session, never stored
}


def _routes(router) -> set[tuple[str, str]]:
    out = set()
    for route in router.routes:
        for method in route.methods - {"HEAD", "OPTIONS"}:
            out.add((method, route.path.removeprefix(PREFIX)))
    return out


@pytest.mark.acceptance("NS-1")
def test_ns_1_every_route_is_classified(chat):
    _, router = chat
    assert _routes(router) == set(CONVERSATION_ROUTES) | NO_CONVERSATION


@pytest.mark.acceptance("NS-1")
@pytest.mark.parametrize("route", sorted(CONVERSATION_ROUTES), ids=lambda r: f"{r[0]} {r[1]}")
@pytest.mark.parametrize(("stored", "shown"), [("", True), (OWN, True), (OTHER, False)],
                         ids=["no-site", "own-site", "other-site"])
def test_ns_1_every_conversation_route_applies_the_one_rule(chat, monkeypatch, route, stored, shown):
    client, _ = chat
    cid = _seed(stored)
    store = api._store()
    session = store.load(cid, principal=ALICE)
    session.context = {"follow_ups": ["/next thing"]}
    store.save(session)
    monkeypatch.setattr("axiom.extensions.builtins.chat.command_catalog.ghost",
                        lambda prefix, who, follow_ups=(), view=None:
                        {"text": (list(follow_ups) or [""])[0]})
    monkeypatch.setenv("AXIOM_SERVED_SITES", OWN)  # a bounded scope: the node's one site
    ask, showed = CONVERSATION_ROUTES[route]
    response = ask(client, cid)
    assert showed(response, cid) is shown, response.text
    if not shown and "{conversation_id}" in route[1]:
        assert response.status_code == 404
        assert response.json() == {"detail": "conversation not found"}
    if not shown and route[1] == "/suggest":
        missing = ask(client, "never-existed")
        assert (response.status_code, response.json()) == (missing.status_code, missing.json())


@pytest.mark.acceptance("NS-1")
def test_ns_1_no_chat_path_asks_the_scope_about_a_stored_site_itself():
    """The rule lives in ``conversation_site``; a path that calls ``scope.permits`` on a stored
    site, or reads ``_served_site``, has gone round it."""
    chat_dir = Path(api.__file__).parent
    search = chat_dir.parent / "search" / "engine.py"
    offenders = []
    for path in (chat_dir / "api.py", chat_dir / "skills" / "history.py", search):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Attribute) and node.attr == "permits":
                owner = node.value
                if isinstance(owner, ast.Name) and owner.id == "scope":
                    offenders.append(f"{path.name}:{node.lineno} scope.permits")
            if isinstance(node, ast.Name) and node.id == "_served_site":
                offenders.append(f"{path.name}:{node.lineno} _served_site")
    # The search engine's own ``Scope.permits`` is called as ``self.permits``/on other kinds'
    # hits; only the conversation provider is held to the helper.
    conversation_lines = [o for o in offenders if not o.startswith("engine.py")]
    engine_src = search.read_text()
    start = engine_src.index("def conversations(")
    body = engine_src[start:engine_src.index("\ndef ", start + 1)]
    assert conversation_lines == []
    assert "conversation_site.visible(" in body and 'r["site_id"] not in' not in body


@pytest.mark.acceptance("NS-1")
def test_ns_1_own_site_is_the_single_served_site_else_the_declared_home(chat, monkeypatch, tmp_path):
    assert conversation_site.own_site() is None  # nothing declared: a development box
    monkeypatch.setenv("AXIOM_SERVED_SITES", OWN)
    assert conversation_site.own_site() == OWN
    monkeypatch.setenv("AXIOM_SITE", OTHER)
    assert conversation_site.own_site() == OWN  # the one served site wins
    monkeypatch.setenv("AXIOM_SERVED_SITES", f"{OWN},{OTHER}")
    assert conversation_site.own_site() == OTHER  # several served: the declared home
    monkeypatch.delenv("AXIOM_SITE")
    assert conversation_site.own_site() is None  # several served, none declared: no own site
    monkeypatch.delenv("AXIOM_SERVED_SITES")
    monkeypatch.setenv("AXIOM_TENANTS_FILE", _tenants_file(tmp_path, OWN))
    assert conversation_site.own_site() == OWN  # a registry of one is one served site


# -- NS-2: the upgrade that hid history --------------------------------------------------------

@pytest.mark.acceptance("NS-2")
def test_ns_2_history_from_before_the_upgrade_is_listed_and_opens(chat, monkeypatch):
    client, _ = chat
    old = [_seed("", f"old {i}") for i in range(3)]  # created while the scope was unbounded
    assert set(old) <= _listed(client)

    monkeypatch.setenv("AXIOM_SERVED_SITES", OWN)  # the scope becomes bounded to the node's site
    monkeypatch.setenv("AXIOM_SITE", OWN)
    assert set(old) <= _listed(client)

    token = sa.bind_caller_site(OWN, principal=ALICE)  # the person is held to their home site
    try:
        assert set(old) <= _listed(client)
        for cid in old:
            r = client.get(f"{PREFIX}/conversations/{cid}")
            assert r.status_code == 200, r.text
            assert r.json()["message_count"] == 2
        history = client.get(PREFIX + "/history").json()["sessions"]
        assert set(old) <= {s["id"] for s in history}
    finally:
        sa.unbind_caller_site(token)


# -- NS-3: the registry that refused every message ---------------------------------------------

@pytest.mark.acceptance("NS-3")
@pytest.mark.parametrize("tenants", [(OWN,), (OWN, OTHER)], ids=["one-tenant", "two-tenants"])
def test_ns_3_a_tenants_registry_does_not_refuse_the_nodes_own_conversations(
    chat, monkeypatch, tmp_path, tenants
):
    client, _ = chat
    unsited, own, foreign = _seed(""), _seed(OWN), _seed("site-c")

    monkeypatch.setenv("AXIOM_SITE", OWN)
    monkeypatch.setenv("AXIOM_TENANTS_FILE", _tenants_file(tmp_path, *tenants))

    for cid in (unsited, own):
        r = client.post(f"{PREFIX}/conversations/{cid}/messages", json={"content": "hello"})
        assert r.status_code == 200, r.text
    r = client.post(f"{PREFIX}/conversations/{foreign}/messages", json={"content": "hello"})
    assert r.status_code == 404
    assert r.json() == {"detail": "conversation not found"}


# -- NS-4: isolation ---------------------------------------------------------------------------

@pytest.mark.acceptance("NS-4")
def test_ns_4_a_person_held_to_one_site_sees_neither_another_sites_nor_the_nodes_unsited(
    chat, monkeypatch
):
    """On a node serving several sites, a conversation with no site is the home site's. A person
    held to another site does not see it, and never sees a third site's."""
    client, _ = chat
    monkeypatch.setenv("AXIOM_SERVED_SITES", f"{OWN},{OTHER}")
    monkeypatch.setenv("AXIOM_SITE", OWN)
    unsited, at_home, at_other = _seed(""), _seed(OWN), _seed(OTHER)

    token = sa.bind_caller_site(OTHER, principal=ALICE)
    try:
        assert _listed(client) == {at_other}
        for hidden in (unsited, at_home):
            assert client.get(f"{PREFIX}/conversations/{hidden}").status_code == 404
            assert client.post(f"{PREFIX}/conversations/{hidden}/messages",
                               json={"content": "x"}).status_code == 404
    finally:
        sa.unbind_caller_site(token)

    token = sa.bind_caller_site(OWN, principal=ALICE)
    try:
        assert _listed(client) == {unsited, at_home}
        assert client.get(f"{PREFIX}/conversations/{at_other}").status_code == 404
    finally:
        sa.unbind_caller_site(token)


@pytest.mark.acceptance("NS-4")
def test_ns_4_with_no_declared_home_an_unsited_conversation_is_no_sites(chat, monkeypatch):
    """Several sites served and no home declared: nobody can say whose it is, so a person held
    to any one site does not see it. A request not narrowed below what the node serves does."""
    client, _ = chat
    monkeypatch.setenv("AXIOM_SERVED_SITES", f"{OWN},{OTHER}")
    unsited = _seed("")
    for site in (OWN, OTHER):
        token = sa.bind_caller_site(site, principal=ALICE)
        try:
            assert unsited not in _listed(client)
            assert client.get(f"{PREFIX}/conversations/{unsited}").status_code == 404
        finally:
            sa.unbind_caller_site(token)
    assert unsited in _listed(client)
    assert client.get(f"{PREFIX}/conversations/{unsited}").status_code == 200


# -- NS-5: new conversations are stamped -------------------------------------------------------

def _created_site(client) -> str:
    r = client.post(PREFIX + "/conversations", json={})
    assert r.status_code == 201, r.text
    return r.json()["site_id"]


@pytest.mark.acceptance("NS-5")
def test_ns_5_a_new_conversation_carries_a_real_site(chat, monkeypatch, tmp_path):
    client, _ = chat
    assert _created_site(client) == ""  # no site anywhere: a development box has none to give

    monkeypatch.setenv("AXIOM_SERVED_SITES", OWN)
    assert _created_site(client) == OWN  # the served site

    monkeypatch.setenv("AXIOM_SERVED_SITES", f"{OWN},{OTHER}")
    monkeypatch.setenv("AXIOM_SITE", OWN)
    token = sa.bind_caller_site(OTHER, principal=ALICE)
    try:
        assert _created_site(client) == OTHER  # the person's home site
    finally:
        sa.unbind_caller_site(token)
    assert _created_site(client) == OWN  # the node's default

    monkeypatch.delenv("AXIOM_SERVED_SITES")
    monkeypatch.setenv("AXIOM_TENANTS_FILE", _tenants_file(tmp_path, OWN, OTHER))
    assert _created_site(client) == OWN  # a registry bounds the scope; still the node's default

    monkeypatch.delenv("AXIOM_TENANTS_FILE")
    assert _created_site(client) == OWN  # unbounded, with a declared site


# -- NS-7: a refusal is visible ----------------------------------------------------------------

@pytest.mark.acceptance("NS-7")
def test_ns_7_a_refusal_by_site_scope_is_logged_with_route_reason_and_ids(chat, monkeypatch, caplog):
    client, _ = chat
    foreign = _seed(OTHER, "a private title")
    monkeypatch.setenv("AXIOM_SERVED_SITES", OWN)
    with caplog.at_level(logging.WARNING, logger=api.__name__):
        r = client.post(f"{PREFIX}/conversations/{foreign}/messages",
                        json={"content": "secret words"})
    assert r.status_code == 404
    [record] = [x for x in caplog.records if "site scope" in x.getMessage()]
    text = record.getMessage()
    assert record.levelno == logging.WARNING
    assert "POST /conversations/{conversation_id}/messages" in text
    assert "reason=site_out_of_scope" in text
    assert foreign in text and OTHER in text and ALICE in text
    assert "secret words" not in text and "a private title" not in text

    caplog.clear()
    monkeypatch.setenv("AXIOM_SERVED_SITES", f"{OWN},{OTHER}")
    unsited = _seed("")
    token = sa.bind_caller_site(OWN, principal=ALICE)
    try:
        with caplog.at_level(logging.WARNING, logger=api.__name__):
            assert client.get(f"{PREFIX}/conversations/{unsited}").status_code == 404
    finally:
        sa.unbind_caller_site(token)
    assert any("reason=no_own_site" in x.getMessage() for x in caplog.records)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=api.__name__):
        assert client.get(f"{PREFIX}/conversations/never-existed").status_code == 404
    assert not [x for x in caplog.records if "site scope" in x.getMessage()]  # missing is not a refusal
