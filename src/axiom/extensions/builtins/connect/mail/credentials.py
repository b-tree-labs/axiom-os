# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Resolve a mailbox credential through the vault outbound path.

``outbound_call`` is the plaintext-credential site. Its resolver is what
this function calls. Tests pass their own callable and never reach here,
so a token is not read from config, argv, or a committed file.
"""

from __future__ import annotations


def resolve_vault_bearer(vault_ref: str) -> str:
    """Return the bearer for ``vault_ref``. The value is not logged."""
    from axiom.extensions.builtins.vault import outbound

    value = outbound._default_credential_resolver(vault_ref)
    if not value:
        raise PermissionError(f"vault reference {vault_ref!r} did not resolve")
    return value
