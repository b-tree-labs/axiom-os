# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Grant check in front of every mailbox call. A refusal does not call the connector."""

from __future__ import annotations

from axiom.extensions.builtins.connect.mail.context import (
    ContextAssembler,
    ContextClosed,
    ContextRequest,
)
from axiom.extensions.builtins.connect.mail.model import (
    OPERATION_SCOPE,
    Grants,
    MailItem,
    MailResult,
)

_PARAMS = {
    "list": ("since", "query", "page_token"),
    "search": ("query",),
    "get": ("item_id",),
    "thread": ("thread_id",),
    "already_replied": ("thread_id",),
    "label": ("item_id", "add", "remove"),
    "mark_read": ("item_id",),
    "move": ("item_id", "folder", "hide_label"),
    "draft": ("item_id", "subject", "body", "to", "headers", "thread_id"),
    "send": ("item_id", "subject", "body", "to"),
}
_ITEM_FIRST = frozenset({"get", "label", "mark_read", "move"})
_THREAD_FIRST = frozenset({"thread", "already_replied"})


class MailService:
    def __init__(self, *, grants: Grants, connector, assembler: ContextAssembler | None = None) -> None:
        self._grants = grants
        self._connector = connector
        self._assembler = assembler if assembler is not None else ContextAssembler()
        self._last_provenance: tuple = ()

    def call(self, operation: str | None, *, account: str, actor: str, **kwargs) -> MailResult:
        item_id = kwargs.get("item_id")
        if operation == "delete":
            return MailResult(
                ok=False,
                errors=("delete is not a scope",),
                scope="delete",
                operation="delete",
                item_id=item_id if isinstance(item_id, str) else None,
                outcome="refused",
            )
        scope = OPERATION_SCOPE.get(operation or "")
        if scope is None:
            return MailResult(
                ok=False,
                errors=(f"unknown operation {operation!r}",),
                operation=operation or "",
                outcome="refused",
            )
        held = self._grants.scopes_for(actor, account)
        if scope not in held:
            return MailResult(
                ok=False,
                errors=(f"scope {scope!r} is not granted",),
                scope=scope,
                operation=operation or "",
                item_id=item_id if isinstance(item_id, str) else None,
                outcome="refused",
            )
        provenance: tuple = ()
        if operation == "draft":
            closed = self._assemble(account, actor, held, kwargs)
            if closed is not None:
                return closed
            provenance = self._last_provenance
        if operation == "send":
            guarded = self._verbatim_send(account, kwargs)
            if isinstance(guarded, MailResult):
                return guarded
            kwargs = guarded
        value = _invoke(self._connector, operation or "", account, actor, kwargs)
        if not isinstance(item_id, str):
            item_id = _item_id(value)
        return MailResult(
            ok=True,
            value=value,
            scope=scope,
            operation=operation or "",
            item_id=item_id,
            outcome="allowed",
            provenance=provenance,
        )


    def _assemble(self, account: str, actor: str, held: frozenset[str], kwargs: dict) -> MailResult | None:
        thread_id = kwargs.get("thread_id")
        request = ContextRequest(
            account=account,
            actor=actor,
            thread_id=thread_id if isinstance(thread_id, str) else None,
            scopes_held=held,
        )
        try:
            fragments = self._assembler.assemble(request)
        except ContextClosed as exc:
            return MailResult(
                ok=False,
                errors=(str(exc),),
                scope="draft",
                operation="draft",
                outcome="refused",
            )
        self._last_provenance = tuple(
            fragment.provenance for fragment in fragments if fragment.provenance is not None
        )
        return None

    def _verbatim_send(self, account: str, kwargs: dict) -> dict | MailResult:
        """Send only an approved draft, and only its stored text."""
        item_id = kwargs.get("item_id")
        lookup = getattr(self._connector, "pending_draft", None)
        draft = lookup(account, item_id) if callable(lookup) and isinstance(item_id, str) else None
        if draft is None or not draft.approved:
            return MailResult(
                ok=False,
                errors=("send requires an approved draft",),
                scope="send",
                operation="send",
                item_id=item_id if isinstance(item_id, str) else None,
                outcome="refused",
            )
        for key, stored in (("subject", draft.subject), ("body", draft.body), ("to", draft.to)):
            if key in kwargs and _differs(kwargs[key], stored):
                return MailResult(
                    ok=False,
                    errors=("send is verbatim",),
                    scope="send",
                    operation="send",
                    item_id=draft.id,
                    outcome="refused",
                )
        return {**kwargs, "item_id": draft.id, "subject": draft.subject, "body": draft.body, "to": draft.to}


def _differs(supplied, stored) -> bool:
    if isinstance(stored, tuple):
        return tuple(supplied) != stored
    return supplied != stored


def _invoke(connector, operation: str, account: str, actor: str, kwargs: dict):
    passed = {key: kwargs[key] for key in _PARAMS[operation] if key in kwargs}
    method = getattr(connector, operation)
    if operation in _ITEM_FIRST:
        item_id = passed.pop("item_id")
        return method(account, actor, item_id, **passed)
    if operation in _THREAD_FIRST:
        thread_id = passed.pop("thread_id")
        return method(account, actor, thread_id, **passed)
    return method(account, actor, **passed)


def _item_id(value) -> str | None:
    if isinstance(value, MailItem):
        return value.id
    if isinstance(value, tuple) and value and isinstance(value[0], MailItem):
        return value[0].id
    return None
