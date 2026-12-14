# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Seam for the context assembled before a draft.

A provider declares the mailbox scopes it needs, returns a fragment with
provenance, and fails closed. No provider is built here. Thread, Sent,
tickets, the principal record, calendar, docs, CRM, repos, and other
agents plug in behind this interface later.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from axiom.extensions.builtins.connect.mail.model import SCOPES

#: Kinds a later provider may fill. None of these classes exist yet.
CONTEXT_KINDS = (
    "thread",
    "sent",
    "tickets",
    "principal",
    "calendar",
    "docs",
    "crm",
    "repos",
    "agents",
)


class ContextClosed(Exception):
    """A provider could not be used. The draft must not be written."""


@dataclass(frozen=True)
class ContextRequest:
    account: str
    actor: str
    thread_id: str | None
    scopes_held: frozenset[str]


@dataclass(frozen=True)
class ContextProvenance:
    provider: str
    scopes: frozenset[str]
    source: str


@dataclass(frozen=True)
class ContextFragment:
    ok: bool
    provider: str
    provenance: ContextProvenance | None
    text: str = ""
    error: str = ""


@runtime_checkable
class ContextProvider(Protocol):
    """One pluggable source. ``scopes`` is what it reads. It does not send."""

    name: str

    def scopes(self) -> frozenset[str]: ...

    def provide(self, request: ContextRequest) -> ContextFragment: ...


class ContextAssembler:
    """Run every provider. One failure rejects the whole assembly."""

    def __init__(self, providers: tuple[ContextProvider, ...] = ()) -> None:
        self._providers = tuple(providers)

    def assemble(self, request: ContextRequest) -> tuple[ContextFragment, ...]:
        fragments: list[ContextFragment] = []
        for provider in self._providers:
            name = getattr(provider, "name", "") or "provider"
            try:
                declared = frozenset(provider.scopes())
            except Exception as exc:
                raise ContextClosed(f"{name} failed closed") from exc
            if not declared <= SCOPES:
                raise ContextClosed(f"{name} failed closed")
            if not declared <= request.scopes_held:
                raise ContextClosed(f"{name} failed closed")
            try:
                fragment = provider.provide(request)
            except Exception as exc:
                raise ContextClosed(f"{name} failed closed") from exc
            if (
                not isinstance(fragment, ContextFragment)
                or not fragment.ok
                or fragment.provenance is None
                or fragment.provenance.provider != name
                or frozenset(fragment.provenance.scopes) != declared
                or not fragment.provenance.source
            ):
                raise ContextClosed(f"{name} failed closed")
            fragments.append(fragment)
        return tuple(fragments)
