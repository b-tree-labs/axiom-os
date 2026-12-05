# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Where hygiene keeps its state: ``<state root>/agents/keel``.

TIDY was retired into KEEL (ADR-230), and its state directory moves with it.
On first use, anything still under ``agents/tidy`` is moved across, one entry
at a time. Nothing is overwritten and nothing is deleted: an entry KEEL already
has stays where it is in the old directory, and the old directory is removed
only once it is empty.
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

_log = logging.getLogger("axiom.hygiene.state")

AGENT_DIR = "keel"
_OLD_AGENT_DIR = "tidy"


def _migrate(old: Path, new: Path) -> None:
    if not old.is_dir():
        return
    try:
        new.mkdir(parents=True, exist_ok=True)
        for entry in sorted(old.iterdir()):
            target = new / entry.name
            if target.exists() or target.is_symlink():
                _log.warning("hygiene state: %s already exists; left %s in place", target, entry)
                continue
            shutil.move(str(entry), str(target))
        if not any(old.iterdir()):
            old.rmdir()
    except OSError as exc:  # never lose state over a failed move
        _log.warning("hygiene state: could not move %s to %s: %s", old, new, exc)


def state_dir(root: Path) -> Path:
    """``root/agents/keel``, after moving anything left in ``root/agents/tidy``."""
    agents = Path(root) / "agents"
    new = agents / AGENT_DIR
    _migrate(agents / _OLD_AGENT_DIR, new)
    return new


__all__ = ["AGENT_DIR", "state_dir"]
