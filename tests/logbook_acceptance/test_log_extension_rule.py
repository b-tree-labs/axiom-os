# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Rule 4 of PRD attestation 6g (ADR-292): an extension reads and writes logs only through the
public calls (``axiom.log``) and the log's doors; never a log's tables, never
``gold.log_record_index``. No database: this reads source."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

BUILTINS = Path(__file__).resolve().parents[2] / "src" / "axiom" / "extensions" / "builtins"

#: What reaches under the doors: the chain's tables and models, the gold views and the index.
FORBIDDEN = re.compile(
    r"\b(attest_records|attest_chain_heads|attest_drafts|attest_presentations|attest_anchors|"
    r"attest_subscription_cursors|AttestRecord|AttestChainHead|AttestSubscriptionCursor|"
    r"log_record_index|log_record_index_state|gold\.log_records)\b"
    r"|attest\.(store|db_models|gold)\b|attest import [^\n]*\b(store|db_models|gold)\b"
)

#: The log's own extension.
ALLOWED_EXTENSIONS = {"attest"}
#: Files that reach a log's tables today, each with why, so the list can only shrink: the guard
#: fails when a file here no longer needs its entry. A new reader uses a door, never a line here.
KNOWN = {
    "journal/service.py": "the journal indexes Axiom's own records across lanes; moves onto a door",
    "journal/sources.py": "the journal reads the chain heads to index records; moves onto a door",
    "journal/rows.py": "names the journal source 'attest_records' as a label; it reads no table",
    "schedule/items.py": "the agenda reads open intervals; moves onto the obligations door",
}


def _lines(path):
    return [(n, line) for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1)
            if FORBIDDEN.search(line)]  # fmt: skip


def _sources():
    for path in sorted(BUILTINS.glob("*/**/*.py")):
        rel = path.relative_to(BUILTINS)
        if rel.parts[0] in ALLOWED_EXTENSIONS or "tests" in path.parts or path.name.startswith("test_"):
            continue
        yield rel.as_posix(), path


@pytest.mark.acceptance("LOG-WS-D1")
def test_ws_d1_no_extension_reaches_a_logs_tables_or_the_index_directly():
    found = [f"{rel}:{n}: {line.strip()[:100]}" for rel, path in _sources() if rel not in KNOWN
             for n, line in _lines(path)]  # fmt: skip
    assert not found, (
        "an extension reads and writes logs through axiom.log and the log's doors, never its tables:\n"
        + "\n".join(found)
    )


@pytest.mark.acceptance("LOG-WS-D1")
def test_ws_d1_a_known_exception_that_is_fixed_leaves_the_list():
    stale = [rel for rel in KNOWN if not _lines(BUILTINS / rel)]
    assert not stale, f"{stale} no longer reach a log's tables: remove them from KNOWN"


@pytest.mark.acceptance("LOG-WS-D1")
def test_ws_d1_the_guard_sees_a_violation(tmp_path):
    """The pattern is not vacuous: it matches each way in."""
    for line in (
        "from axiom.extensions.builtins.attest import store",
        "from axiom.extensions.builtins.attest.db_models import AttestRecord",
        'text("SELECT * FROM gold.log_record_index")',
        "select(AttestChainHead.seq)",
        'conn.execute("SELECT 1 FROM attest_records")',
    ):
        assert FORBIDDEN.search(line), line
