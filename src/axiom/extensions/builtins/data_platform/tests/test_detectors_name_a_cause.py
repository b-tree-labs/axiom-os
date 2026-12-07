# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Every detector says how much its condition matters and names its cause.

the HERALD quality PRD phase 0 (D1, D3). A send with no cause skipped the incident
stage and relied on a 24-hour dedup window, and the detectors run daily, so an unchanged
condition was mailed every day; and the helper defaulted to ``high``, so priority
described nothing.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

from axiom.extensions.builtins.data_platform import _herald

ROOT = Path(_herald.__file__).parent

#: Intents that report a detected condition: these must name a cause so repeats fold.
CONDITIONS = {
    "data.ingest.stale",
    "data.ingest.dormant",
    "data.delivery.unproven",
    "data.refresh.stale",
    "data.backup.stale",
    "data.backup.validate_failed",
    "data.backup.failed",
    "data.dispatch.dead_letter",
}


def _calls():
    for path in sorted(ROOT.rglob("*.py")):
        if "tests" in path.parts or path.name == "_herald.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "publish_event"
            ):
                intent = node.args[0].value if node.args and isinstance(node.args[0], ast.Constant) else None
                names = {k.arg for k in node.keywords}  # ``None`` is a ``**kw`` forward
                yield f"{path.relative_to(ROOT)}:{node.lineno}", intent, names


def test_hq01_the_helper_no_longer_defaults_to_high():
    assert inspect.signature(_herald.publish_event).parameters["priority"].default == "normal"


def test_hq01_no_producer_leaves_its_priority_to_a_default():
    missing = [where for where, _, names in _calls() if "priority" not in names and None not in names]
    assert missing == [], f"state the impact (priority=) at: {missing}"


def test_d3_every_detected_condition_names_a_cause_so_repeats_fold():
    seen = set()
    missing = []
    for where, intent, names in _calls():
        if intent in CONDITIONS:
            seen.add(intent)
            if "cause" not in names:
                missing.append(f"{where} ({intent})")
    assert missing == [], f"pass cause= at: {missing}"
    assert seen == CONDITIONS, f"a condition intent has no call site: {CONDITIONS - seen}"


def test_a_condition_helper_builds_one_cause_per_reason_not_per_subject():
    a = _herald.condition("feed_stale", "feed.arrival", "site / a", "FeedQuiet", why="no new data")
    b = _herald.condition("feed_stale", "feed.arrival", "site / b", "FeedQuiet", why="no new data")
    assert a.fingerprint == b.fingerprint and a.subject != b.subject
    assert a.area == "data"
