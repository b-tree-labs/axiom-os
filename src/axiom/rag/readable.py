# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Which corpora a request may read: one decision for every surface.

The chat (every surface it serves), MCP retrieval and the HTTP search path each
used to decide this for themselves, and they drifted: a served chat for the
organisation operating the node read the community corpus plus an empty
tenant corpus, while MCP retrieval on the same node read the operator corpus.
:func:`readable_corpora` is the only place the answer is made.

- **The node's own operating organisation** (a home site: ``AXIOM_SITE`` or
  ``AXIOM_HOME_SITES``, :func:`axiom.infra.site_authority.is_home_site`) reads
  the community corpus and the operator corpus (``rag-org``).
- **A guest tenant** reads the community corpus and its own tenant corpus,
  never the operator corpus.
- **No tenant** (a single-tenant install) reads as the operator organisation.
- **The operator at their own terminal** (``operator_local=True``) reads every
  corpus, the node's internal one included, which is what a terminal always had.
- **A node that declares the corpora it serves** (``AXIOM_RAG_SERVED_CORPORA``)
  bounds every one of the above: nothing outside the declaration is read.

Kept free of database imports so the chat scope can import it cheaply.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

#: Names the corpora this node serves, comma-separated. An upper bound on every request.
SERVED_CORPORA_ENV = "AXIOM_RAG_SERVED_CORPORA"

# The corpus names, repeated here rather than imported from ``axiom.rag.store`` (which pulls
# in a database driver); ``test_one_decision_for_readable_corpora`` asserts they agree.
_COMMUNITY = "rag-community"
_OPERATOR = "rag-org"


def served_corpora(env: Mapping[str, str] | None = None) -> tuple[str, ...] | None:
    """The corpora this node declares it serves, or ``None`` when it declares nothing."""
    raw = (env if env is not None else os.environ).get(SERVED_CORPORA_ENV, "")
    names = tuple(n.strip() for n in raw.split(",") if n.strip())
    return names or None


def _tenant_corpus(tenant_id: str) -> str:
    from axiom.rag.store import tenant_corpus

    return tenant_corpus(tenant_id)


def readable_corpora(
    tenant_id: str | None,
    *,
    operator_local: bool = False,
    env: Mapping[str, str] | None = None,
) -> tuple[str, ...] | None:
    """The corpora a request for ``tenant_id`` may read; ``None`` means every corpus.

    ``None`` is returned only for the operator's own terminal on a node that
    declares no served corpora. A malformed tenant id raises ``ValueError``:
    a broken id must never widen a read.
    """
    if operator_local and tenant_id is None:
        base: tuple[str, ...] | None = None
    elif tenant_id is None or _is_home(tenant_id):
        base = (_COMMUNITY, _OPERATOR)
    else:
        base = (_COMMUNITY, _tenant_corpus(tenant_id))
    served = served_corpora(env)
    if served is None:
        return base
    if base is None:
        return served
    return tuple(c for c in base if c in served)


def _is_home(tenant_id: str) -> bool:
    from axiom.infra.site_authority import is_home_site

    return is_home_site(tenant_id)


__all__ = ["SERVED_CORPORA_ENV", "readable_corpora", "served_corpora"]
