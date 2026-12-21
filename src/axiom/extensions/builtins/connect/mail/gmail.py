# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Gmail mailbox adapter.

Reuses the send-only provider's token exchange, MIME builder, and send
URL. The HTTP poster is injected. This module does not register an
email provider, so HERALD's send path stays the one it already is.
"""

from __future__ import annotations

from urllib.parse import urlencode

from axiom.extensions.builtins.connect.mail.model import MailAccount, MailItem
from axiom.extensions.builtins.notifications.channels.email.base import EmailMessage
from axiom.extensions.builtins.notifications.channels.email.gmail import (
    GmailEmailProvider,
    _build_raw,
)

_GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"


class GmailMailAdapter:
    def __init__(self, account: MailAccount, *, poster, resolver) -> None:
        if poster is None or resolver is None:
            raise ValueError("gmail mailbox adapter requires an injected poster and token resolver")
        self._account = account
        self._poster = poster
        self._resolver = resolver

    def list(self, account, actor, *, since=None, query=None, page_token=None):
        del actor, since
        params = {}
        if query:
            params["q"] = query
        if page_token:
            params["pageToken"] = page_token
        url = f"{_GMAIL}/messages"
        if params:
            url = f"{url}?{urlencode(params)}"
        body = self._json("GET", url)
        rows = body.get("messages") if isinstance(body, dict) else None
        return tuple(
            MailItem(id=row["id"], account=account, thread_id=row.get("threadId"))
            for row in rows or []
            if isinstance(row, dict) and row.get("id")
        )

    def search(self, account, actor, *, query: str = ""):
        return self.list(account, actor, query=query)

    def get(self, account, actor, item_id: str) -> MailItem:
        del actor
        url = f"{_GMAIL}/messages/{item_id}?format=full"
        body = self._json("GET", url)
        headers = _headers(body if isinstance(body, dict) else {})
        return MailItem(
            id=item_id,
            account=account,
            subject=headers.get("Subject", ""),
            sender=headers.get("From", ""),
            headers=headers,
            thread_id=body.get("threadId") if isinstance(body, dict) else None,
            unread="UNREAD" in set((body or {}).get("labelIds") or []),
        )

    def label(self, account, actor, item_id, *, add=(), remove=()):
        del account, actor
        self._json("POST", f"{_GMAIL}/messages/{item_id}/modify", json={
            "addLabelIds": list(add),
            "removeLabelIds": list(remove),
        })
        return MailItem(id=item_id, account=self._account.account_id, labels=tuple(add))

    def mark_read(self, account, actor, item_id):
        del account, actor
        self._json("POST", f"{_GMAIL}/messages/{item_id}/modify", json={
            "removeLabelIds": ["UNREAD"],
        })
        return MailItem(id=item_id, account=self._account.account_id, unread=False)

    def move(self, account, actor, item_id, *, folder=None, hide_label=None):
        del account, actor, folder
        # Gmail has no folders. Hiding a label is a modify, not a move.
        label = hide_label or "INBOX"
        self._json("POST", f"{_GMAIL}/messages/{item_id}/modify", json={
            "removeLabelIds": [label],
        })
        return MailItem(id=item_id, account=self._account.account_id)

    def draft(self, account, actor, *, item_id=None, subject="", body="", to=(), headers=None):
        del actor, headers
        message = _message(subject, body, to)
        payload = {"message": {"raw": _build_raw(message)}}
        if item_id:
            url = f"{_GMAIL}/drafts/{item_id}"
            self._json("PUT", url, json=payload)
            draft_id = item_id
        else:
            created = self._json("POST", f"{_GMAIL}/drafts", json=payload)
            draft_id = created.get("id") if isinstance(created, dict) and created.get("id") else "draft"
        return MailItem(id=str(draft_id), account=account, subject=subject, draft=True)

    def thread(self, account, actor, thread_id: str):
        del actor
        bearer = self._bearer()
        body = self._request("GET", f"{_GMAIL}/threads/{thread_id}", bearer)
        sent_q = urlencode({"q": "in:sent"})
        sent = self._request("GET", f"{_GMAIL}/messages?{sent_q}", bearer)
        return _thread_items(account, thread_id, body, sent)

    def already_replied(self, account, actor, thread_id: str) -> bool:
        return any(_is_sent(item) for item in self.thread(account, actor, thread_id))

    def pending_draft(self, account, item_id):
        del account, item_id
        # Approval is not a Gmail label. Without that record, send stays closed.
        return None

    def send(self, account, actor, *, item_id=None, subject="", body="", to=()):
        del actor
        bearer = self._bearer()
        provider = GmailEmailProvider(access_token=bearer, poster=self._poster)
        provider.send(_message(subject, body, to))
        return MailItem(id=item_id or "sent", account=account, subject=subject, draft=False)

    def _bearer(self) -> str:
        material = self._resolver(self._account.vault_ref)
        if isinstance(material, str):
            return material
        if not isinstance(material, dict):
            raise TypeError("token resolver must return a bearer or a token bundle")
        provider = GmailEmailProvider(
            access_token=material.get("access_token") or material.get("bearer"),
            refresh_token=material.get("refresh_token"),
            client_id=material.get("client_id"),
            client_secret=material.get("client_secret"),
            poster=self._poster,
        )
        token = provider._bearer()
        if not isinstance(token, str) or not token:
            raise RuntimeError("token exchange returned no bearer")
        return token

    def _json(self, method: str, url: str, *, json=None):
        return self._request(method, url, self._bearer(), json=json)

    def _request(self, method: str, url: str, bearer: str, *, json=None):
        headers = {"Authorization": f"Bearer {bearer}"}
        call = getattr(self._poster, method.lower())
        if json is None:
            resp = call(url, headers=headers, timeout=10.0)
        else:
            resp = call(url, json=json, headers=headers, timeout=10.0)
        return _checked(resp, bearer)


def _message(subject: str, body: str, to) -> EmailMessage:
    recipients = tuple(to) or ("mailbox@example.com",)
    return EmailMessage(
        to=recipients,
        subject=subject or "",
        from_address="mailbox@example.com",
        body_text=body or "(empty)",
    )


def _checked(resp, bearer: str):
    status = getattr(resp, "status_code", 0)
    if not (200 <= status < 300):
        text = (getattr(resp, "text", "") or "")[:200].replace(bearer, "***")
        raise RuntimeError(f"HTTP {status}: {text}")
    body = resp.json() if hasattr(resp, "json") else {}
    return body if isinstance(body, dict) else {}


def _is_sent(item: MailItem) -> bool:
    folder = (item.folder or "").casefold()
    labels = {label.casefold() for label in item.labels}
    return folder == "sent" or "sent" in labels


def _thread_items(account: str, thread_id: str, body: dict, sent: dict) -> tuple[MailItem, ...]:
    found: dict[str, MailItem] = {}
    for row in body.get("messages") or []:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        labels = tuple(row.get("labelIds") or ())
        item = MailItem(
            id=str(row["id"]),
            account=account,
            thread_id=thread_id,
            labels=labels,
            folder="Sent" if "SENT" in labels else None,
        )
        found[item.id] = item
    for row in sent.get("messages") or []:
        if not isinstance(row, dict) or row.get("threadId") != thread_id or not row.get("id"):
            continue
        item_id = str(row["id"])
        if item_id in found:
            current = found[item_id]
            found[item_id] = MailItem(
                id=current.id, account=account, thread_id=thread_id,
                labels=current.labels, folder="Sent",
            )
        else:
            found[item_id] = MailItem(id=item_id, account=account, thread_id=thread_id, folder="Sent")
    return tuple(found.values())


def _headers(body: dict) -> dict[str, str]:
    payload = body.get("payload") if isinstance(body, dict) else None
    rows = payload.get("headers") if isinstance(payload, dict) else None
    out = {}
    for row in rows or []:
        if isinstance(row, dict) and row.get("name"):
            out[str(row["name"])] = str(row.get("value") or "")
    return out
