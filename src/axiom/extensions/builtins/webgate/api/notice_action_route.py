# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``/gate/notices/act/{token}``: where a notice's action link lands (prd-notices NT-AC-1, 2, 6).

On the gate's public mount, because the person opening a link may not be signed in yet.

- ``GET`` shows what the link would do and a confirm button. It never acts and never
  spends the link: mail scanners and previews open every link in a message (NT-AC-2).
- ``POST`` (the confirm button) acts, once, and only for the signed-in person the link was
  sent to. Signed out is 401; someone else is 403 and the link is not spent.
- A used, expired or replaced link answers 410 with a page that says what happened and
  offers the item in the app. Who used it is shown only to a signed-in viewer (NT-AC-6).

The token is never logged: the access log rewrites this path (``http.access_log``).
The appkit confirm page (prd-notices P2.2) replaces this markup; the decisions stay here.
"""

from __future__ import annotations

import html
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from axiom.webauth import session_from_cookies

_HEADERS = {
    "cache-control": "no-store",
    "referrer-policy": "no-referrer",
    "x-robots-tag": "noindex, nofollow",
}

_VERBS = {
    "handle": "Take this item",
    "resolve": "Mark this item resolved",
    "snooze": "Snooze this item",
    "explain": "Mark this item as explained by another cause",
}


def _person(claims: dict | None) -> str:
    """The signed-in person's handle, by the gate's own rule; empty when signed out."""
    if not claims:
        return ""
    from .self_key_route import _principal_of

    return _principal_of(claims)


def register_notice_action_routes(
    router: APIRouter,
    *,
    issuer_of: Callable[[Request], str],
    shell: Callable[..., HTMLResponse],
) -> None:
    from axiom.extensions.builtins.notifications import action_links
    from axiom.extensions.builtins.notifications.times import say_instant

    path = f"{action_links.CONFIRM_PATH}/{{token}}"

    def _claims(request: Request) -> dict | None:
        return session_from_cookies(request.cookies, issuer=issuer_of(request)) or None

    def _page(title: str, inner: str, status: int) -> HTMLResponse:
        resp = shell(title=title, inner=f"<h1>{html.escape(title)}</h1>{inner}", status=status)
        resp.headers.update(_HEADERS)
        return resp

    def _item(view: Any) -> str:
        if not view.item_url:
            return "<p>Open the app to see the item.</p>"
        url = html.escape(view.item_url, quote=True)
        return f'<p><a href="{url}">Open the item in the app</a> ({url})</p>'

    def _settled(view: Any, claims: dict | None) -> HTMLResponse:
        link = view.link
        if view.state == "used":
            who = ""
            if claims and link is not None and link.used_at is not None:
                who = (
                    f"<p>Used by {html.escape(link.used_by)} on "
                    f"{html.escape(say_instant(link.used_at, link.zone))}.</p>"
                )
            return _page(
                "This link has already been used",
                f"<p>Each link works once, so nothing more was done.</p>{who}{_item(view)}",
                410,
            )
        if view.state == "expired":
            when = html.escape(say_instant(link.expires_at, link.zone)) if link else ""
            return _page(
                "This link has expired",
                f"<p>It expired {when}. Nothing was done. Open the item to act on it, "
                f"or ask for a new link.</p>{_item(view)}",
                410,
            )
        if view.state == "superseded":
            return _page(
                "This link was replaced",
                "<p>The node that sends these notices changed since it was issued, so this "
                f"link no longer acts. Nothing was done. Ask for a new link.</p>{_item(view)}",
                410,
            )
        return _page(
            "This link is not one we know",
            "<p>It may have been copied incompletely. Nothing was done.</p>",
            404,
        )

    @router.get(path, tags=["notifications"])
    def show(request: Request, token: str) -> HTMLResponse:
        actions = action_links.notice_actions()
        view = actions.look(token)
        if view.state != "ready":
            return _settled(view, _claims(request))
        link = view.link
        verb = _VERBS.get(link.action, link.action)
        until = ""
        if link.action == "snooze" and link.params.get("until"):
            from datetime import datetime

            until = " until " + say_instant(
                datetime.fromisoformat(str(link.params["until"])), link.zone
            )
        return _page(
            f"{verb}{until}?",
            "<p>Nothing happens until you press the button. This link was sent to one "
            f"person, works once, and expires {html.escape(say_instant(link.expires_at, link.zone))}.</p>"
            f"{_item(view)}"
            f'<form method="post"><button type="submit">{html.escape(verb)}</button></form>',
            200,
        )

    @router.post(path, tags=["notifications"])
    def confirm(request: Request, token: str) -> HTMLResponse:
        actions = action_links.notice_actions()
        claims = _claims(request)
        outcome = actions.confirm(token, person=_person(claims))
        view = outcome.view
        if outcome.result == "done":
            return _page(
                "Done", f"<p>Recorded as you. Nothing more is needed.</p>{_item(view)}", 200
            )
        if outcome.result == "sign_in":
            return _page(
                "Sign in to confirm",
                '<p>Nothing was done. <a href="/gate/login">Sign in</a>, then open the link '
                "again.</p>",
                401,
            )
        if outcome.result == "not_yours":
            return _page(
                "This link was sent to someone else",
                f"<p>Nothing was done, and the link still works for them.</p>{_item(view)}",
                403,
            )
        if outcome.result == "failed":
            return _page(
                "That could not be done",
                f"<p>{html.escape(outcome.detail)}. Nothing was done, and the link still "
                f"works.</p>{_item(view)}",
                409,
            )
        return _settled(view, claims)


__all__ = ["register_notice_action_routes"]
