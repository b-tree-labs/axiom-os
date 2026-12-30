# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Microsoft Graph mailbox adapter for Outlook.

Folders are move destinations. Categories are labels. The poster is
injected; this module constructs no HTTP client.
"""

from __future__ import annotations

from urllib.parse import quote

from axiom.extensions.builtins.connect.mail.model import MailAccount, MailItem

_GRAPH = "https://graph.microsoft.com/v1.0/me"


class GraphMailAdapter:
    def __init__(self, account: MailAccount, *, poster, resolver) -> None:
        if poster is None or resolver is None:
            raise ValueError("graph mailbox adapter requires an injected poster and token resolver")
        self._account = account
        self._poster = poster
        self._resolver = resolver

    def list(self, account, actor, *, since=None, query=None, page_token=None):
        del actor, since, page_token
        url = f"{_GRAPH}/messages"
        if query:
            url = f"{url}?$search={quote(query)}"
        body = self._json("GET", url)
        rows = body.get("value") if isinstance(body, dict) else None
        return tuple(_item(row, account) for row in rows or [] if isinstance(row, dict))

    def search(self, account, actor, *, query: str = ""):
        return self.list(account, actor, query=query)

    def get(self, account, actor, item_id: str) -> MailItem:
        del actor
        body = self._json("GET", f"{_GRAPH}/messages/{item_id}")
        return _item(body if isinstance(body, dict) else {"id": item_id}, account)

    def label(self, account, actor, item_id, *, add=(), remove=()):
        del actor
        categories = [name for name in add if name not in set(remove)]
        self._json("PATCH", f"{_GRAPH}/messages/{item_id}", json={"categories": categories})
        return MailItem(id=item_id, account=account, labels=tuple(categories))

    def mark_read(self, account, actor, item_id):
        del actor
        self._json("PATCH", f"{_GRAPH}/messages/{item_id}", json={"isRead": True})
        return MailItem(id=item_id, account=account, unread=False)

    def move(self, account, actor, item_id, *, folder=None, hide_label=None):
        del actor, hide_label
        self._json(
            "POST",
            f"{_GRAPH}/messages/{item_id}/move",
            json={"destinationId": folder or ""},
        )
        return MailItem(id=item_id, account=account, folder=folder)

    def draft(self, account, actor, *, item_id=None, subject="", body="", to=(), headers=None):
        del actor, headers
        payload = {
            "subject": subject,
            "body": {"contentType": "Text", "content": body},
            "toRecipients": [{"emailAddress": {"address": addr}} for addr in to],
        }
        if item_id:
            self._json("PATCH", f"{_GRAPH}/messages/{item_id}", json=payload)
            draft_id = item_id
        else:
            created = self._json("POST", f"{_GRAPH}/messages", json=payload)
            draft_id = created.get("id") if isinstance(created, dict) and created.get("id") else "draft"
        return MailItem(id=str(draft_id), account=account, subject=subject, draft=True)

    def thread(self, account, actor, thread_id: str):
        del actor
        bearer = self._resolver(self._account.vault_ref)
        if not isinstance(bearer, str):
            raise TypeError("token resolver must return a bearer")
        inbox = self._request(
            "GET",
            f"{_GRAPH}/messages?$filter=conversationId eq '{quote(thread_id)}'",
            bearer,
        )
        sent = self._request(
            "GET",
            f"{_GRAPH}/mailFolders/sentitems/messages?$filter=conversationId eq '{quote(thread_id)}'",
            bearer,
        )
        rows = []
        for source, folder in ((inbox, None), (sent, "Sent")):
            for row in source.get("value") or []:
                if isinstance(row, dict):
                    item = _item(row, account)
                    rows.append(MailItem(
                        id=item.id, account=account, thread_id=thread_id,
                        subject=item.subject, sender=item.sender, folder=folder or item.folder,
                        headers=item.headers,
                    ))
        return tuple(rows)

    def already_replied(self, account, actor, thread_id: str) -> bool:
        return any((item.folder or "").casefold() == "sent" for item in self.thread(account, actor, thread_id))

    def pending_draft(self, account, item_id):
        del account, item_id
        return None

    def send(self, account, actor, *, item_id=None, subject="", body="", to=()):
        del actor
        if item_id:
            self._json("POST", f"{_GRAPH}/messages/{item_id}/send")
            return MailItem(id=item_id, account=account, subject=subject, draft=False)
        self._json("POST", f"{_GRAPH}/sendMail", json={
            "message": {
                "subject": subject,
                "body": {"contentType": "Text", "content": body},
                "toRecipients": [{"emailAddress": {"address": addr}} for addr in to],
            },
        })
        return MailItem(id="sent", account=account, subject=subject, draft=False)

    def _json(self, method: str, url: str, *, json=None):
        bearer = self._resolver(self._account.vault_ref)
        if not isinstance(bearer, str):
            raise TypeError("token resolver must return a bearer")
        return self._request(method, url, bearer, json=json)

    def _request(self, method: str, url: str, bearer: str, *, json=None):
        headers = {"Authorization": f"Bearer {bearer}"}
        call = getattr(self._poster, method.lower())
        if json is None:
            resp = call(url, headers=headers, timeout=10.0)
        else:
            resp = call(url, json=json, headers=headers, timeout=10.0)
        status = getattr(resp, "status_code", 0)
        if not (200 <= status < 300):
            text = (getattr(resp, "text", "") or "")[:200].replace(bearer, "***")
            raise RuntimeError(f"HTTP {status}: {text}")
        if not hasattr(resp, "json"):
            return {}
        body = resp.json()
        return body if isinstance(body, dict) else {}


def _item(row: dict, account: str) -> MailItem:
    sender = ""
    frm = row.get("from") if isinstance(row.get("from"), dict) else {}
    email = frm.get("emailAddress") if isinstance(frm.get("emailAddress"), dict) else {}
    if email.get("address"):
        sender = str(email["address"])
    headers = {}
    for header in row.get("internetMessageHeaders") or []:
        if isinstance(header, dict) and header.get("name"):
            headers[str(header["name"])] = str(header.get("value") or "")
    return MailItem(
        id=str(row.get("id") or ""),
        account=account,
        subject=str(row.get("subject") or ""),
        sender=sender,
        labels=tuple(row.get("categories") or ()),
        folder=row.get("parentFolderId"),
        unread=not bool(row.get("isRead")),
        headers=headers,
        draft=bool(row.get("isDraft")),
    )
