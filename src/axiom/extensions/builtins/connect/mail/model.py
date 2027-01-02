# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Mailbox types, the provider-neutral port, and per-agent grants.

Scopes are read, label, move, draft, and send. Each is denied until a
grant names it for that agent and that account. Delete is not a scope.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, runtime_checkable

SCOPES = frozenset({"read", "label", "move", "draft", "send"})

#: Recommendation only. ``Grants()`` does not apply this, and no agent is
#: named here. DESK is not a mailbox holder of its own; a merge into HERALD
#: is a later change the owner has not asked this code to make.
RECOMMENDED_SPLIT = {
    "clerk": frozenset({"read", "label", "move", "draft"}),
    "herald": frozenset({"send"}),
}

#: Which scope an operation requires. mark_read is a label change on the
#: providers that implement it that way, and a read grant does not allow it.
OPERATION_SCOPE = {
    "list": "read",
    "search": "read",
    "get": "read",
    "thread": "read",
    "already_replied": "read",
    "label": "label",
    "mark_read": "label",
    "move": "move",
    "draft": "draft",
    "send": "send",
}

_SECRET_KEY = re.compile(r"token|secret|password|bearer|api_key", re.IGNORECASE)
_TOKEN_VALUE = re.compile(r"^(ya29\.|eyJ)")


@dataclass(frozen=True)
class MailItem:
    """The one item shape every adapter returns."""

    id: str
    account: str
    subject: str = ""
    sender: str = ""
    labels: tuple[str, ...] = ()
    folder: str | None = None
    unread: bool = True
    headers: dict[str, str] = field(default_factory=dict)
    thread_id: str | None = None
    draft: bool = False
    approved: bool = False
    body: str = ""
    to: tuple[str, ...] = ()
    received_at: datetime | None = None


@dataclass(frozen=True)
class MailAccount:
    """An account's config. The only credential field is a vault reference."""

    account_id: str
    provider: str
    vault_ref: str
    transport: str | None = None
    #: Ignored when choosing an Exchange transport. The transport field decides.
    product: str | None = None

    @classmethod
    def from_mapping(cls, raw: dict) -> MailAccount:
        for key in raw:
            if key in {"vault_ref", "credential_ref"}:
                continue
            if _SECRET_KEY.search(str(key)):
                raise ValueError(
                    f"account config must not carry {key}; store a vault reference"
                )
        ref = raw.get("vault_ref") or raw.get("credential_ref")
        if not isinstance(ref, str) or "://" not in ref or _TOKEN_VALUE.search(ref):
            raise ValueError("account config requires a vault reference, not a token")
        return cls(
            account_id=str(raw["account_id"]),
            provider=str(raw["provider"]),
            vault_ref=ref,
            transport=raw.get("transport"),
            product=raw.get("product"),
        )


@dataclass
class Grants:
    """Scopes per (actor, account). A missing pair is every scope denied."""

    def __init__(self) -> None:
        self._rows: dict[tuple[str, str], frozenset[str]] = {}

    def allow(self, actor: str, account: str, scopes: tuple[str, ...] | list[str]) -> None:
        chosen = tuple(scopes)
        if "delete" in chosen:
            raise ValueError("delete is not a scope")
        unknown = set(chosen) - SCOPES
        if unknown:
            raise ValueError(f"unknown scope {sorted(unknown)}")
        self._rows[(actor, account)] = frozenset(chosen)

    def scopes_for(self, actor: str, account: str) -> frozenset[str]:
        return self._rows.get((actor, account), frozenset())


@dataclass(frozen=True)
class MailResult:
    ok: bool
    value: object = None
    errors: tuple[str, ...] = ()
    scope: str = ""
    operation: str = ""
    item_id: str | None = None
    outcome: str = ""
    provenance: tuple = ()


@runtime_checkable
class MailConnector(Protocol):
    """Provider-neutral mailbox. There is no delete."""

    def list(
        self, account: str, actor: str, *, since=None, query=None, page_token=None,
    ) -> tuple[MailItem, ...]: ...

    def search(self, account: str, actor: str, *, query: str = "") -> tuple[MailItem, ...]: ...

    def get(self, account: str, actor: str, item_id: str) -> MailItem: ...

    def thread(self, account: str, actor: str, thread_id: str) -> tuple[MailItem, ...]: ...

    def already_replied(self, account: str, actor: str, thread_id: str) -> bool: ...

    def label(
        self, account: str, actor: str, item_id: str, *, add=(), remove=(),
    ) -> MailItem: ...

    def mark_read(self, account: str, actor: str, item_id: str) -> MailItem: ...

    def move(
        self, account: str, actor: str, item_id: str, *, folder=None, hide_label=None,
    ) -> MailItem: ...

    def draft(
        self, account: str, actor: str, *, item_id=None, subject="", body="", to=(), headers=None,
    ) -> MailItem: ...

    def send(
        self, account: str, actor: str, *, item_id=None, subject="", body="", to=(),
    ) -> MailItem: ...
