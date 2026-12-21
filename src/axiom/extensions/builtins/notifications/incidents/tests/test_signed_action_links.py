# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Signed action links: a notice's buttons, safe to put in an email (prd-notices §6 AC).

- NT-AC-1: every action link is bound to one incident, one action, one recipient and one
  tenant, carries the home's epoch, is single use and expires (default 72 hours).
- NT-AC-2: opening a link never acts and never consumes it; only the confirm page's POST
  does. Mail scanners fetch every link in a message, so a GET that acted would act for
  nobody.
- NT-AC-6: a used or expired link says it was used or expired and offers the item in the
  app; it names who used it only after the viewer signs in.

Each row is one test.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from axiom.extensions.builtins.notifications import action_links as al
from axiom.extensions.builtins.notifications.db_models import ActionLinkRow
from axiom.extensions.builtins.notifications.incidents.model import Cause, Unmet
from axiom.extensions.builtins.notifications.incidents.stage import IncidentStage

ANA = "@ana:example"
BO = "@bo:example"
BASE = "https://node.example.org"


def _cause() -> Cause:
    return Cause(
        area="data",
        kind="feed_stale",
        action="data.feed",
        subject="feed-1",
        subject_name="Feed 1",
        error_class="FeedQuiet",
        unmet=(Unmet(id="feed_stale", why="readings stop arriving", fix="Restart it"),),
    )


class _Harness:
    def __init__(self, engine, store, clock) -> None:
        self.clock = clock
        self.stage = IncidentStage(store, clock=clock, deliver=lambda *_: None, kinds={})
        self.links = al.ActionLinkStore(engine=engine, clock=clock)
        self.actions = al.NoticeActions(self.links, self.stage, clock=clock, base_url=BASE)
        self.store = store
        self.incident = store.get(
            self.stage.record(
                _cause(), summary="A feed went quiet.", priority="high", recipient=ANA
            )
        )

    def mint(self, action: str = "handle", **kw) -> str:
        kw.setdefault("recipient", ANA)
        kw.setdefault("tenant", "tenant-a")
        return self.actions.mint(self.incident.id, action, **kw)

    def current(self):
        return self.store.get(self.incident.id)


@pytest.fixture
def h(engine, store, clock):
    return _Harness(engine, store, clock)


@pytest.mark.acceptance("NT-AC-1")
def test_nt_ac_1_a_link_is_bound_single_use_and_expires(h, engine):
    token = h.mint(epoch=3)
    other = h.mint(epoch=3)

    # Unguessable, and nothing that could act is written down: only a hash of the secret.
    assert token != other and len(token.split(".", 1)[1]) >= 40
    with engine.connect() as conn:
        rows = conn.execute(select(ActionLinkRow.__table__)).mappings().all()
    secret = token.split(".", 1)[1]
    assert rows and all(secret not in str(dict(r)) for r in rows)

    # Bound to one incident, one action, one recipient, one tenant, with the home's epoch,
    # and expiring 72 hours after it was issued.
    view = h.actions.look(token)
    assert view.state == "ready"
    link = view.link
    assert (link.incident_id, link.action, link.recipient, link.tenant, link.epoch) == (
        h.incident.id,
        "handle",
        ANA,
        "tenant-a",
        3,
    )
    assert link.expires_at - link.issued_at == timedelta(hours=72)

    # A wrong secret for a real link, and a made-up link, are both just unknown.
    link_id = token.split(".", 1)[0]
    assert h.actions.look(f"{link_id}.{'x' * 43}").state == "unknown"
    assert h.actions.look("nothing.here").state == "unknown"

    # A forwarded link cannot act as someone else, and trying does not spend it.
    assert h.actions.confirm(token, person=BO).result == "not_yours"
    assert h.current().handled_by == ""
    assert h.actions.look(token).state == "ready"

    # Signed in as the recipient it acts, once.
    done = h.actions.confirm(token, person=ANA)
    assert done.result == "done"
    assert h.current().handled_by == ANA
    again = h.actions.confirm(token, person=ANA)
    assert again.result == "used"

    # Single use holds at the store, not only in the caller: a second claim loses.
    third = h.mint()
    third_id = third.split(".", 1)[0]
    assert h.links.claim(third_id, by=ANA, via="email") is True
    assert h.links.claim(third_id, by=ANA, via="email") is False

    # A link issued under an older epoch of the home is refused.
    stale = h.mint(action="resolve", epoch=2)
    h.actions.current_epoch = lambda tenant: 3
    assert h.actions.confirm(stale, person=ANA).result == "superseded"
    assert h.current().state != "resolved"

    # Past 72 hours the link no longer acts.
    late = h.mint(action="resolve", epoch=3)
    h.clock.advance(hours=72, seconds=1)
    assert h.actions.look(late).state == "expired"
    assert h.actions.confirm(late, person=ANA).result == "expired"
    assert h.current().state != "resolved"


# ── the confirm endpoint, through the gate ──────────────────────────────────


@pytest.fixture
def gate(h, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from axiom.extensions.builtins.webgate.api import notice_action_route as route
    from axiom.extensions.builtins.webgate.api.routers import build_webgate_router

    monkeypatch.setattr(al, "notice_actions", lambda: h.actions)
    who: dict = {"claims": None}
    monkeypatch.setattr(route, "session_from_cookies", lambda *_a, **_k: who["claims"])
    app = FastAPI()
    app.include_router(build_webgate_router(oidc=None, secure_cookies=False))

    class _Gate:
        client = TestClient(app)

        @staticmethod
        def sign_in(handle: str | None) -> None:
            local, _, site = (handle or "").lstrip("@").partition(":")
            who["claims"] = (
                {"sub": local, "email": f"{local}@example.org", "site": site} if handle else None
            )

    monkeypatch.setattr(
        route, "_person", lambda claims: f"@{claims['sub']}:{claims['site']}" if claims else ""
    )
    return _Gate


@pytest.mark.acceptance("NT-AC-2")
def test_nt_ac_2_opening_a_link_never_acts_only_the_confirm_post_does(h, gate):
    token = h.mint(action="handle")
    path = f"{al.CONFIRM_PATH}/{token}"

    # A mail scanner opens it, previews it, opens it again: nothing happens.
    gate.sign_in(None)
    for _ in range(3):
        page = gate.client.get(path)
        assert page.status_code == 200
        assert 'method="post"' in page.text
        assert page.headers["cache-control"] == "no-store"
        assert page.headers["referrer-policy"] == "no-referrer"
    assert gate.client.head(path).status_code in (200, 405)
    assert h.current().handled_by == ""
    assert h.actions.look(token).state == "ready"

    # The recipient opens it while signed in: still nothing until they press the button.
    gate.sign_in(ANA)
    assert gate.client.get(path).status_code == 200
    assert h.current().handled_by == ""
    assert h.actions.look(token).state == "ready"

    # Pressing confirm (the POST) acts, and spends the link.
    done = gate.client.post(path)
    assert done.status_code == 200, done.text
    assert h.current().handled_by == ANA
    assert h.actions.look(token).state == "used"

    # A POST with nobody signed in does not act on anyone's behalf.
    fresh = h.mint(action="resolve")
    gate.sign_in(None)
    refused = gate.client.post(f"{al.CONFIRM_PATH}/{fresh}")
    assert refused.status_code == 401
    assert h.current().state != "resolved"
    assert h.actions.look(fresh).state == "ready"


@pytest.mark.acceptance("NT-AC-6")
def test_nt_ac_6_used_and_expired_links_explain_themselves(h, gate):
    from axiom.extensions.builtins.notifications.times import say_instant

    item = f"{BASE}/app#/incidents/{h.incident.id}"
    used = h.mint(action="handle", zone="America/Chicago")
    used_at = h.clock()
    assert h.actions.confirm(used, person=ANA).result == "done"

    # Signed out: it says it was used and offers the item in the app, and names nobody.
    gate.sign_in(None)
    page = gate.client.get(f"{al.CONFIRM_PATH}/{used}")
    assert page.status_code == 410
    assert "already been used" in page.text
    assert item in page.text
    assert "ana" not in page.text.lower()
    assert 'method="post"' not in page.text

    # Signed in: now it says who used it and when, local time first, UTC in parentheses.
    gate.sign_in(BO)
    page = gate.client.get(f"{al.CONFIRM_PATH}/{used}")
    assert ANA in page.text
    assert say_instant(used_at, "America/Chicago") in page.text
    assert "UTC)" in page.text

    # An expired link says so, offers the item, and says how to get a new one.
    late = h.mint(action="resolve", zone="America/Chicago")
    h.clock.advance(hours=73)
    gate.sign_in(None)
    page = gate.client.get(f"{al.CONFIRM_PATH}/{late}")
    assert page.status_code == 410
    assert "expired" in page.text
    assert item in page.text
    assert "new link" in page.text
    assert 'method="post"' not in page.text
    assert gate.client.post(f"{al.CONFIRM_PATH}/{late}").status_code in (401, 410)
    assert h.current().state != "resolved"


def test_a_link_token_in_the_path_never_reaches_the_access_log(h):
    import logging

    from axiom.extensions.builtins.http import access_log

    token = h.mint()
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
        ("10.0.0.1:0", "POST", f"{al.CONFIRM_PATH}/{token}", "1.1", 200), None,
    )  # fmt: skip
    assert access_log.RedactQueryCredentials().filter(record) is True
    line = record.getMessage()
    assert token.split(".", 1)[1] not in line and token.split(".", 1)[0] not in line
    assert f"{al.CONFIRM_PATH}/<redacted>" in line
