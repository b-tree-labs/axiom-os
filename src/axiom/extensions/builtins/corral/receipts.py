# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""One receipt per lookup, whatever its outcome (spec-model-corral section 6, ADR-126).

A receipt holds the request's typed fields (never prompt text), the copy the records came from,
every candidate, every removal with its code, the scores, the decision, the mode and the time
taken. It is written through a sink. The default sink appends one JSON line per receipt to the
node's state directory (``corral/receipts/<day>.jsonl``); a typed-decision writer in the
receipts extension can replace it without changing a caller.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

DECISION_TYPE = "corral.lookup"
FIELDS = ("policy", "request", "copy", "candidates", "removed", "scores", "decision", "mode", "latency_ms")


class ReceiptSink(Protocol):
    def write(self, receipt: Mapping[str, Any]) -> None: ...


class JsonlSink:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def write(self, receipt: Mapping[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        day = str(receipt.get("at", ""))[:10] or datetime.now(UTC).date().isoformat()
        line = json.dumps(dict(receipt), sort_keys=True, default=str) + "\n"
        fd = os.open(self.root / f"{day}.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o640)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(line)

    def read(self, receipt_id: str) -> dict[str, Any] | None:
        for f in sorted(self.root.glob("*.jsonl"), reverse=True):
            for line in f.read_text(encoding="utf-8").splitlines():
                if f'"{receipt_id}"' in line:
                    row = json.loads(line)
                    if row.get("receipt") == receipt_id:
                        return row
        return None


def default_sink(state_dir: Path | None = None) -> JsonlSink:
    if state_dir is None:
        from axiom.infra.paths import get_user_state_dir

        state_dir = get_user_state_dir()
    return JsonlSink(Path(state_dir) / "corral" / "receipts")


def new_id() -> str:
    return f"crl_{uuid.uuid4().hex[:20]}"


def build(receipt_id: str, *, at: datetime, **fields: Any) -> dict[str, Any]:
    missing = [f for f in FIELDS if f not in fields]
    if missing:
        raise ValueError(f"a corral.lookup receipt needs {missing}")
    return {"receipt": receipt_id, "decision_type": DECISION_TYPE, "at": at.isoformat(),
            **{k: fields[k] for k in FIELDS}}


__all__ = ["DECISION_TYPE", "FIELDS", "JsonlSink", "ReceiptSink", "build", "default_sink", "new_id"]
