# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The ``memory-store`` connector kind: providers over the absorb adapters (ADR-20261204-0239 D6).

Each absorb adapter already reads one tool's memory read-only and returns candidates with a
source coordinate. :class:`AbsorbProvider` gives it the two things the sync runner adds:
``fingerprint`` (a cheap stamp of the store) and ``health`` (is the store on this machine).
Nothing here names a vendor except the harness label the adapters already carry.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: Stores that need no configuration: they live in a fixed place under the home folder.
#: The rules-file tools (Cursor, Cline, Continue, Roo) keep rules in each project, so they
#: join once a project folder is named.
DEFAULT_HARNESSES = ("claude-code", "codex", "gemini-cli")
ROOTED_HARNESSES = ("cursor", "cline", "continue", "roo")


class AbsorbProvider:
    """A memory-store provider backed by an absorb adapter."""

    def __init__(self, adapter: Any) -> None:
        self._adapter = adapter
        self.harness = adapter.harness
        self.account = getattr(adapter, "account", "local")

    def scan(self):
        return self._adapter.scan()

    def fingerprint(self) -> dict[str, str] | None:
        fp = getattr(self._adapter, "fingerprint", None)
        return fp() if callable(fp) else None

    def health(self) -> str:
        expected = list(getattr(self._adapter, "expected_locations", []) or [])
        if expected and not any(Path(loc).exists() for loc in expected):
            return "absent"
        fp = self.fingerprint()
        if fp is not None and not fp and not expected:
            return "absent"
        return "present"


@dataclass(frozen=True)
class MemoryStoreConnection:
    harness: str
    account: str = "local"
    roots: tuple[str, ...] = ()
    home: str | None = None


def build_provider(conn: MemoryStoreConnection, principal: str | None = None) -> AbsorbProvider:
    """The provider for one connection. Raises ``ValueError`` for an unknown harness.

    A connection that names no account (or the placeholder ``local``) imports under
    ``principal``'s account, the same rule ``memory absorb`` applies: recall refuses a
    memory from an account the person does not hold.
    """
    from axiom.extensions.builtins.memory.skills.absorb import _build_adapter, import_account

    account = import_account(conn.account, principal) if principal else conn.account
    params: dict[str, Any] = {"harness": conn.harness, "account": account}
    if conn.roots:
        params["roots"] = list(conn.roots)
    if conn.home:
        params["home"] = conn.home
    return AbsorbProvider(_build_adapter(params))


def default_connections(
    *, rooted: dict[str, list[str]] | None = None, home: str | None = None
) -> list[MemoryStoreConnection]:
    """The connections offered without any setup, plus any rules-file tools with project folders."""
    out = [MemoryStoreConnection(h, home=home) for h in DEFAULT_HARNESSES]
    for harness, roots in (rooted or {}).items():
        if harness in ROOTED_HARNESSES and roots:
            out.append(MemoryStoreConnection(harness, roots=tuple(roots), home=home))
    return out


__all__ = [
    "DEFAULT_HARNESSES",
    "ROOTED_HARNESSES",
    "AbsorbProvider",
    "MemoryStoreConnection",
    "build_provider",
    "default_connections",
]
