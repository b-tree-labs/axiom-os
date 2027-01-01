# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""In-memory mailbox. Drafting does not send. Nothing here deletes."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from axiom.extensions.builtins.connect.mail.model import MailItem


class MemoryMailConnector:
    def __init__(self) -> None:
        self._items: dict[str, dict[str, MailItem]] = {}
        self._drafts: dict[str, dict[str, MailItem]] = {}
        self._sent: dict[str, list[MailItem]] = {}
        self._seq = 0

    def add(self, item: MailItem) -> None:
        self._items.setdefault(item.account, {})[item.id] = item

    def draft_items(self, account: str) -> tuple[MailItem, ...]:
        return tuple(self._drafts.get(account, {}).values())

    def sent_items(self, account: str) -> tuple[MailItem, ...]:
        return tuple(self._sent.get(account, ()))

    def list(
        self, account: str, actor: str, *, since=None, query=None, page_token=None,
    ) -> tuple[MailItem, ...]:
        del actor, page_token
        return self._visible(account, since=since, query=query)

    def search(self, account: str, actor: str, *, query: str = "") -> tuple[MailItem, ...]:
        del actor
        return self._visible(account, query=query)

    def thread(self, account: str, actor: str, thread_id: str) -> tuple[MailItem, ...]:
        del actor
        rows = [
            item for item in self._items.get(account, {}).values()
            if item.thread_id == thread_id
        ]
        rows.extend(
            item for item in self._sent.get(account, ())
            if item.thread_id == thread_id
        )
        return tuple(rows)

    def already_replied(self, account: str, actor: str, thread_id: str) -> bool:
        return any(_in_sent(item) for item in self.thread(account, actor, thread_id))

    def pending_draft(self, account: str, item_id: str | None) -> MailItem | None:
        if not item_id:
            return None
        return self._drafts.get(account, {}).get(item_id)

    def note_approval(self, account: str, item_id: str) -> MailItem:
        """Record a person's approval. This is not a mailbox scope."""
        item = self._drafts[account][item_id]
        updated = replace(item, approved=True)
        self._drafts[account][item_id] = updated
        return updated

    def get(self, account: str, actor: str, item_id: str) -> MailItem:
        del actor
        found = self._items.get(account, {}).get(item_id)
        if found is None:
            found = self._drafts.get(account, {}).get(item_id)
        if found is None:
            raise KeyError(item_id)
        return found

    def label(
        self, account: str, actor: str, item_id: str, *, add=(), remove=(),
    ) -> MailItem:
        del actor
        item = self.get(account, "", item_id)
        labels = tuple(label for label in item.labels if label not in set(remove))
        labels = labels + tuple(label for label in add if label not in labels)
        updated = replace(item, labels=labels)
        self._items.setdefault(account, {})[item_id] = updated
        return updated

    def mark_read(self, account: str, actor: str, item_id: str) -> MailItem:
        del actor
        updated = replace(self.get(account, "", item_id), unread=False)
        self._items.setdefault(account, {})[item_id] = updated
        return updated

    def move(
        self, account: str, actor: str, item_id: str, *, folder=None, hide_label=None,
    ) -> MailItem:
        del actor
        item = self.get(account, "", item_id)
        labels = item.labels
        if hide_label:
            labels = tuple(label for label in labels if label != hide_label)
        updated = replace(item, folder=folder or item.folder, labels=labels)
        self._items.setdefault(account, {})[item_id] = updated
        return updated

    def draft(
        self, account: str, actor: str, *, item_id=None, subject="", body="", to=(),
        headers=None, thread_id=None,
    ) -> MailItem:
        del actor
        recipients = tuple(to)
        if item_id and item_id in self._drafts.get(account, {}):
            current = self._drafts[account][item_id]
            updated = replace(
                current,
                subject=subject or current.subject,
                body=body or current.body,
                to=recipients or current.to,
                headers=dict(headers or current.headers),
                thread_id=thread_id or current.thread_id,
                approved=False,
            )
            self._drafts[account][item_id] = updated
            return updated
        self._seq += 1
        item = MailItem(
            id=item_id or f"draft-{self._seq}",
            account=account,
            subject=subject,
            body=body,
            to=recipients,
            headers=dict(headers or {}),
            thread_id=thread_id,
            draft=True,
            approved=False,
        )
        self._drafts.setdefault(account, {})[item.id] = item
        return item

    def send(
        self, account: str, actor: str, *, item_id=None, subject="", body="", to=(),
    ) -> MailItem:
        del actor
        recipients = tuple(to)
        if item_id and item_id in self._drafts.get(account, {}):
            draft = self._drafts[account].pop(item_id)
            sent = replace(
                draft,
                draft=False,
                subject=subject or draft.subject,
                body=body or draft.body,
                to=recipients or draft.to,
                folder=draft.folder or "Sent",
            )
        else:
            self._seq += 1
            sent = MailItem(
                id=item_id or f"sent-{self._seq}",
                account=account,
                subject=subject,
                body=body,
                to=recipients,
                folder="Sent",
                draft=False,
            )
        self._sent.setdefault(account, []).append(sent)
        return sent

    def _visible(self, account: str, *, since=None, query=None) -> tuple[MailItem, ...]:
        rows = list(self._items.get(account, {}).values())
        if isinstance(since, datetime):
            rows = [
                item for item in rows
                if item.received_at is None or item.received_at >= since
            ]
        if query:
            needle = query.casefold()
            rows = [
                item for item in rows
                if needle in item.subject.casefold() or needle in item.sender.casefold()
            ]
        return tuple(rows)


def _in_sent(item: MailItem) -> bool:
    folder = (item.folder or "").casefold().replace(" ", "")
    labels = {label.casefold() for label in item.labels}
    return folder in {"sent", "sentitems"} or "sent" in labels
