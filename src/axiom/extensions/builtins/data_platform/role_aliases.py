# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The other names a site gives its roles and channels, read as data.

People, and the models that ask on their behalf, name a quantity by the common word for it, and
a site's role for that quantity is spelled some other way. A read that answers "no such role"
costs a turn, and a platform that guessed which role was meant would be wrong at the next site.
So a site declares its aliases, and nothing here knows any.

``<state_dir>/role-aliases/<site>.json``, beside the site's other declarations (``site_rules``)::

    {"aliases": {"<the name people say>": "<a role or a channel this site has>"}}

A name matches an alias ignoring case and punctuation, as a site's own names do
(``site_names``). An alias points at one role or one channel that exists at the site; one that
points at nothing is not followed, and the read answers as it would have without it. A file that
is missing declares nothing. A file that is malformed declares nothing and is logged: a read is
never failed by a declaration it did not need.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from axiom.infra.paths import get_user_state_dir

log = logging.getLogger(__name__)

#: Directory under the state dir holding one declaration per site.
ALIASES_DIR = "role-aliases"
#: How a result says a name was resolved through one.
RESOLVED_BY = "an alias this site declares"


def _key(name: str) -> str:
    return re.sub(r"[^0-9a-z]+", "", str(name or "").lower())


def declaration_path(site: str, state_dir: Path | str | None) -> Path:
    """Where ``site``'s declaration would be. Not required to exist."""
    root = Path(state_dir).expanduser() if state_dir else get_user_state_dir()
    return root / ALIASES_DIR / f"{site}.json"


def aliases_for_site(site: str, state_dir: Path | str | None = None) -> dict[str, str]:
    """``{alias, case and punctuation removed: the role or channel it names}`` for ``site``."""
    path = declaration_path(site, state_dir)
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log.warning("role aliases for %s were not read (%s): %s", site, path, exc)
        return {}
    declared = raw.get("aliases") if isinstance(raw, dict) else None
    if not isinstance(declared, dict):
        log.warning("role aliases for %s (%s) must hold an object named 'aliases'", site, path)
        return {}
    return {_key(alias): str(name) for alias, name in declared.items() if _key(alias) and name}


def resolve(site: str, name: str, state_dir: Path | str | None = None) -> str | None:
    """The role or channel ``name`` is declared to mean at ``site``, or ``None``."""
    return aliases_for_site(site, state_dir).get(_key(name))


__all__ = ["ALIASES_DIR", "RESOLVED_BY", "aliases_for_site", "declaration_path", "resolve"]
