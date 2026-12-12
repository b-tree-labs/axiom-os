# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""ADR-20261207-1637 slice 2, end to end on a real database.

A kit that carries a normalizer and a transform is submitted to a node that runs kit code,
checked, approved, and then: conform reads the site's bronze with the kit's normalizer,
derive runs the kit's transform over what conform wrote, and its events are stored. Both
pieces of code run in a sandbox; neither is imported into this process.
"""

from __future__ import annotations

import sys
from datetime import timedelta

import pytest

from axiom.extensions.builtins.data_platform import kit
from axiom.extensions.builtins.data_platform.derive import TransformRegistry
from axiom.extensions.builtins.data_platform.kit import host, node_code, sandboxed
from axiom.extensions.builtins.data_platform.kit.bundle import pack

from .test_transforms_derive_from_the_change_feed import D1, HOUR, SITE, _day, _spans

REF = "site-a/level-frame-v1"

NORMALIZER = f'''
import sys

def frame(record):
    sys.modules["kit_normalizer_was_here"] = sys
    row = record["row"]
    out = {{"feed": "loop.live", "channel": "L1", "ts": row["ts"], "value": float(row["v"]),
           "unit": "m", "quality": "ok", "source_class": "measured", "role": "level"}}
    if row.get("complete"):
        out["_complete_through"] = row["complete"]
    yield out

def register_all(registry):
    registry.register("{REF}", frame)
'''

TRANSFORM = '''
import sys
from datetime import datetime
from axiom_guest import DerivedEvent, transform

@transform("kit_high_runs", version="1", roles=("level",), family="levels")
def high_runs(reader, start, end, state, params):
    sys.modules["kit_transform_was_here"] = sys
    since = datetime.fromisoformat(state["since"]) if state and state.get("since") else None
    got = reader.readings(reader.channels("level"), start, end)
    events = []
    for ts, value in zip(got["ts"], got["value"]):
        if value > 5.0 and since is None:
            since = ts
        elif value <= 5.0 and since is not None:
            events.append(DerivedEvent(start=since, end=ts, kind="high", channels=("L1",)))
            since = None
    if since is not None:
        events.append(DerivedEvent(start=since, end=None, kind="high", channels=("L1",)))
    return events, {"since": since.isoformat() if since else None}
'''


@pytest.fixture(autouse=True)
def _a_node_that_runs_kit_code(monkeypatch):
    monkeypatch.setattr(node_code, "enabled", lambda: True)
    monkeypatch.setattr(
        node_code, "open_guest", lambda p, m, offered=None: sandboxed.open_guest(p, m, offered)
    )


def test_a_kit_with_a_normalizer_and_a_transform_ends_as_events(env, tmp_path):
    root = tmp_path / "site-repo"
    kit.init(root, SITE)
    project = kit.load(root)
    for f in project.folder("conform").glob("*.py"):
        f.unlink()
    (project.folder("conform") / "frame.py").write_text(NORMALIZER, encoding="utf-8")
    (project.root / "transforms").mkdir()
    (project.root / "transforms" / "high.py").write_text(TRANSFORM, encoding="utf-8")

    env.land([])  # a first pass, so the node has its silver and gold before a kit arrives
    host.setup(env.dsn)
    sent = host.submit(
        env.dsn,
        pack(project, include_code=True).data,
        caller_site=None,
        principal="@a:contrib",
        home=True,
    )
    assert sent["state"] == "checked", sent["problems"]
    host.approve(env.dsn, sent["id"], approver="@operator:home")

    lines = [line.replace("loop/frame-v1", REF) for line in _day(D1, [(3, 6), (10, 12)])]
    env.land(lines)
    report = env.derive(TransformRegistry())

    assert report["ran"], report
    assert report["kit_code"]["sites"][SITE][0]["transforms"] == ["kit_high_runs"]
    assert _spans(env.events()) == [(3, 6), (10, 12)]
    (first, _) = env.events()
    assert first.start == D1 + 3 * HOUR and first.end - first.start == timedelta(hours=3)
    assert first.derivation["transform"] == "kit_high_runs"
    assert "kit_normalizer_was_here" not in sys.modules
    assert "kit_transform_was_here" not in sys.modules
