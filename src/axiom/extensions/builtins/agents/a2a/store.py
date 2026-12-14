# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Axiom's own record of agent-to-agent traffic, in neutral form.

Kept by the seam, not by any provider, so that switching providers loses
nothing: sent messages, offers and their last known state, received messages,
held items and the audit all live here as JSON lines in the vocabulary of
:mod:`.vocabulary`. Message text is stored only in ``outbox`` and ``inbox``;
the audit carries ids, principals and verdicts, never content.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

_lock = threading.Lock()
FILES = ("audit", "outbox", "inbox", "held", "offers")


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class A2AStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, name: str) -> Path:
        if name not in FILES:
            raise ValueError(name)
        return self.root / f"{name}.jsonl"

    def append(self, name: str, record: dict[str, Any]) -> dict[str, Any]:
        rec = {"at": _now(), **record}
        with _lock, self._path(name).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True, ensure_ascii=False) + "\n")
        return rec

    def read(self, name: str) -> list[dict[str, Any]]:
        p = self._path(name)
        if not p.exists():
            return []
        out = []
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    def audit(self, op: str, **fields: Any) -> dict[str, Any]:
        return self.append("audit", {"op": op, **fields})
