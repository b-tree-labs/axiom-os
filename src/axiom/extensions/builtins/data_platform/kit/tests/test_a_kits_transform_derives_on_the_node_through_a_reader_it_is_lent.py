# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-20261207-1637 slice 2: a kit's transforms in the node's derive, behind ``kit_code``.

A kit's ``transforms/*.py`` register with ``axiom_guest.transform``. On the node each runs
in the bundle's sandbox and reads through the reader the runner lends it for one call: that
reader is already held to one site, one feed and the feed's watermark, so the code cannot
ask for anything else. The same three rules as for normalizers hold: a site's transform
runs for that site only, a transform the node's own packages supply is never replaced, and
a failure stays with its site.

No database: the reader here is a stand-in with the real one's methods.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from axiom.extensions.builtins.data_platform import kit
from axiom.extensions.builtins.data_platform.derive import (
    DerivedEvent,
    NotNow,
    Transform,
    TransformRegistry,
)
from axiom.extensions.builtins.data_platform.kit import node_code, sandboxed
from axiom.extensions.builtins.data_platform.kit.project import KitError

T0 = datetime(2026, 1, 1, tzinfo=UTC)

HIGH = """
from datetime import timedelta
from axiom_guest import DerivedEvent, NotNow, transform

@transform("high_level", version="2", roles=("level",), family="alarms", chunk_seconds=3600)
def high(reader, start, end, state, params):
    if params.get("wait"):
        raise NotNow("the operator log is not in yet")
    if params.get("fail"):
        raise ValueError("no threshold was declared")
    if params.get("everything"):
        reader.readings(reader.channels("level"), start, end)
    got = reader.buckets(reader.channels("level")[0], start, end, seconds=60)
    over = [row for row in got if row[3] > 5.0]
    seen = (state or {}).get("seen", 0) + len(over)
    if not over:
        return [], {"seen": seen}
    ev = DerivedEvent(start=over[0][0], end=over[-1][0] + timedelta(seconds=60), kind="high",
                      channels=tuple(reader.channels("level")),
                      attributes={"unit": reader.units().get("tank.level"), "n": len(over)})
    return [ev], {"seen": seen}
"""

NO_FAMILY = """
from axiom_guest import transform

@transform("loose", version="1", roles=("level",))
def loose(reader, start, end, state, params):
    return [], state
"""


class StandInReader:
    """The real reader's methods, over readings held here."""

    site, feed, source_class = "site-a", "rig", "measured"

    def __init__(self, n: int = 3) -> None:
        self.n = n
        self.asked: list[str] = []

    def roles(self):
        return {"level": ("tank.level",)}

    def channels(self, role):
        return self.roles().get(role, ())

    def readings(self, channels, start, end):
        self.asked.append("readings")
        for i in range(self.n):
            yield (start + timedelta(seconds=i), channels[0], float(i))

    def buckets(self, channel, start, end, *, seconds=1.0):
        self.asked.append(f"buckets:{channel}:{seconds}")
        return [
            (start, 60, 1.0, 2.0, 1.5, 1.0, 2.0),
            (start + timedelta(seconds=60), 60, 4.0, 9.0, 6.0, 4.0, 9.0),
        ]

    def units(self):
        return {"tank.level": "m"}


@pytest.fixture(autouse=True)
def _a_node_that_runs_kit_code(monkeypatch):
    monkeypatch.setattr(node_code, "enabled", lambda: True)
    monkeypatch.setattr(
        node_code, "open_guest", lambda p, m, offered=None: sandboxed.open_guest(p, m, offered)
    )


def _kit(tmp_path: Path, site: str, files: dict[str, str]):
    root = tmp_path / site
    kit.init(root, site)
    project = kit.load(root)
    folder = project.folder("transforms")
    folder.mkdir(exist_ok=True)
    for name, text in files.items():
        (folder / name).write_text(text, encoding="utf-8")
    return project


@pytest.fixture
def code(tmp_path):
    project = _kit(tmp_path, "site-a", {"high.py": HIGH})
    with node_code.KitCode(None, transforms=TransformRegistry()) as held:
        held.add("site-a", project.root, bundle=7)
        yield held


def _high(code) -> Transform:
    (transform,) = [t for t in code.transforms_for("site-a") if t.name == "high_level"]
    return transform


def test_a_kits_transform_is_a_transform_the_runner_can_run(code):
    transform = _high(code)
    assert (transform.version, transform.roles, transform.family) == ("2", ("level",), "alarms")
    assert transform.chunk == timedelta(hours=1) and transform.needs_config is False
    assert code.report["site-a"][0]["transforms"] == ["high_level"]


def test_it_reads_through_the_reader_it_is_lent_and_returns_events_and_state(code):
    reader = StandInReader()
    events, state = _high(code).derive(reader, T0, T0 + timedelta(hours=1), {"seen": 4}, {})
    assert events == [
        DerivedEvent(
            start=T0 + timedelta(seconds=60),
            end=T0 + timedelta(seconds=120),
            kind="high",
            channels=("tank.level",),
        )
    ]
    assert dict(events[0].attributes) == {"unit": "m", "n": 1}
    assert state == {"seen": 5}
    assert reader.asked == ["buckets:tank.level:60.0"]


def test_a_transform_that_waits_is_waiting_and_one_that_raises_names_what_it_raised(code):
    transform, reader = _high(code), StandInReader()
    with pytest.raises(NotNow, match="operator log"):
        transform.derive(reader, T0, T0 + timedelta(hours=1), None, {"wait": True})
    with pytest.raises(Exception, match="no threshold was declared") as caught:
        transform.derive(reader, T0, T0 + timedelta(hours=1), None, {"fail": True})
    assert type(caught.value).__name__ == "ValueError"
    events, _ = transform.derive(reader, T0, T0 + timedelta(hours=1), None, {})
    assert len(events) == 1, "the sandbox is still good after a failure"


def test_more_readings_than_one_answer_may_carry_is_refused_and_says_what_to_ask(code, monkeypatch):
    monkeypatch.setattr(node_code, "MAX_READINGS", 2)
    with pytest.raises(KitError, match="buckets"):
        _high(code).derive(StandInReader(n=3), T0, T0 + timedelta(hours=1), None, {"everything": 1})


def test_the_reader_is_lent_for_one_call_and_gone_after_it(code):
    reader = StandInReader()
    _high(code).derive(reader, T0, T0 + timedelta(hours=1), None, {})
    assert code.lent("site-a") is None


def test_a_sites_transform_runs_for_that_site_only(code):
    assert [t.name for t in code.transforms_for("site-a")] == ["high_level"]
    assert code.transforms_for("site-b") == []
    assert code.all() == [], "asked without a site, only the node's own"


def test_the_nodes_own_transform_is_never_replaced(tmp_path):
    own = TransformRegistry()
    theirs = own.register(
        Transform(
            name="high_level",
            version="9",
            roles=("level",),
            family="alarms",
            derive=lambda *a: ([], None),
        )
    )
    project = _kit(tmp_path, "site-a", {"high.py": HIGH})
    with node_code.KitCode(None, transforms=own) as held:
        held.add("site-a", project.root, bundle=7)
        assert held.transforms_for("site-a") == [theirs]
    assert held.report["site-a"][0]["shadowed"] == ["high_level"]


def test_at_submit_a_transform_is_recorded_and_one_with_no_family_is_refused(tmp_path):
    good = _kit(tmp_path, "site-a", {"high.py": HIGH})
    for f in good.folder("conform").glob("*.py"):
        f.unlink()
    said, problems = node_code.inspect(good, taken=frozenset(), taken_transforms=frozenset())
    assert problems == []
    assert said["transforms"] == [
        {"name": "high_level", "version": "2", "roles": ["level"], "family": "alarms"}
    ]
    bad = _kit(tmp_path, "site-b", {"loose.py": NO_FAMILY})
    _said, problems = node_code.inspect(bad, taken=frozenset(), taken_transforms=frozenset())
    assert any("loose" in p and "family" in p for p in problems), problems
    taken = frozenset({"high_level"})
    _said, problems = node_code.inspect(good, taken=frozenset(), taken_transforms=taken)
    assert any("high_level" in p and "already" in p for p in problems), problems


def test_the_runner_asks_for_a_sites_transforms(code):
    from axiom.extensions.builtins.data_platform.derive import runner

    assert [t.name for t in runner.transforms_for(code, "site-a")] == ["high_level"]
    plain = TransformRegistry()
    assert runner.transforms_for(plain, "site-a") == []
