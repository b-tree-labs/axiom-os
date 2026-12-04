# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Exchange mailbox adapter. The account's transport picks EWS or IMAP.

A product name on the account is not read. Move on IMAP is copy. This
adapter has no delete, expunge, or \\Deleted flag.
"""

from __future__ import annotations

from axiom.extensions.builtins.connect.mail.model import MailAccount, MailItem


class ExchangeMailAdapter:
    def __init__(self, account: MailAccount, *, ews=None, imap=None, resolver=None) -> None:
        self._account = account
        self._resolver = resolver
        if account.transport == "ews":
            if ews is None:
                raise ValueError("ews transport requires an ews client")
            self._kind = "ews"
            self._transport = ews
        elif account.transport == "imap":
            if imap is None:
                raise ValueError("imap transport requires an imap client")
            self._kind = "imap"
            self._transport = imap
        else:
            raise ValueError("exchange account requires transport 'ews' or 'imap'")

    def list(self, account, actor, *, since=None, query=None, page_token=None):
        del actor, since, page_token
        self._touch()
        rows = self._find(query)
        return tuple(self._item(row, account) for row in rows)

    def search(self, account, actor, *, query: str = ""):
        return self.list(account, actor, query=query)

    def get(self, account, actor, item_id: str) -> MailItem:
        del actor
        self._touch()
        if self._kind == "ews":
            raw = self._transport.get_item(item_id)
        else:
            raw = self._transport.fetch(item_id)
        return self._item(raw, account)

    def label(self, account, actor, item_id, *, add=(), remove=()):
        del actor
        self._touch()
        if self._kind == "ews":
            raw = self._transport.set_categories(item_id, list(add), list(remove))
        else:
            raw = self._transport.store(item_id, " ".join(add))
        return self._item(raw, account)

    def mark_read(self, account, actor, item_id):
        del actor
        self._touch()
        if self._kind == "ews":
            raw = self._transport.set_read(item_id)
        else:
            raw = self._transport.store(item_id, "\\Seen")
        return self._item(raw, account)

    def move(self, account, actor, item_id, *, folder=None, hide_label=None):
        del actor, hide_label
        self._touch()
        destination = folder or ""
        if self._kind == "ews":
            raw = self._transport.move_item(item_id, destination)
        else:
            raw = self._transport.copy(item_id, destination)
        return self._item(raw, account)

    def thread(self, account, actor, thread_id: str):
        del actor
        self._touch()
        if not hasattr(self._transport, "sent_items") or not hasattr(self._transport, "thread_items"):
            raise RuntimeError("exchange transport cannot read Sent; failing closed")
        rows = [
            self._item(raw, account) for raw in self._transport.thread_items(thread_id)
        ]
        rows.extend(
            self._item({**raw, "folder": raw.get("folder") or "Sent"}, account)
            for raw in self._transport.sent_items(thread_id)
        )
        return tuple(rows)

    def already_replied(self, account, actor, thread_id: str) -> bool:
        return any((item.folder or "").casefold().replace(" ", "") in {"sent", "sentitems"}
                   for item in self.thread(account, actor, thread_id))

    def pending_draft(self, account, item_id):
        del account, item_id
        return None

    def draft(self, account, actor, *, item_id=None, subject="", body="", to=(), headers=None):
        del actor, headers
        self._touch()
        raw = self._transport.create_draft(item_id, subject, body, tuple(to))
        item = self._item(raw, account)
        return MailItem(
            id=item.id, account=account, subject=item.subject, headers=item.headers, draft=True,
        )

    def send(self, account, actor, *, item_id=None, subject="", body="", to=()):
        del actor
        self._touch()
        raw = self._transport.send_item(item_id, subject, body, tuple(to))
        item = self._item(raw, account)
        return MailItem(
            id=item.id, account=account, subject=subject or item.subject, draft=False,
        )

    def _find(self, query):
        if self._kind == "ews":
            return list(self._transport.find_items(query))
        return list(self._transport.search(query))

    def _touch(self) -> None:
        if self._resolver is not None:
            self._resolver(self._account.vault_ref)

    def _item(self, raw: dict, account: str) -> MailItem:
        headers = dict(raw.get("headers") or {})
        return MailItem(
            id=str(raw.get("id") or ""),
            account=account,
            subject=str(raw.get("subject") or ""),
            sender=str(raw.get("sender") or headers.get("From") or ""),
            folder=raw.get("folder"),
            unread=bool(raw.get("unread", True)),
            headers=headers,
            draft=bool(raw.get("draft", False)),
        )
