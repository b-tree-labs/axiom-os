# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-20261207-1637 slice 2: a kit's transforms on its author's machine.

``kit-try`` runs every tier of a kit on its samples. A kit's ``transforms/*.py`` are a
tier too: each transform runs in the kit's sandbox over the sample readings, chunk by
chunk with the state one chunk hands the next, exactly as a node's derive stage would
call it. It is a dry run: the report says which events the transform would make, and no
event is written. A transform that raises stops the try and names its file, because a
node would record the same failure against the chunk on every pass.

No database: the reader here is a stand-in with the real one's methods.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from axiom.extensions.builtins.data_platform import kit
from axiom.extensions.builtins.data_platform.kit import check, try_derive
from axiom.extensions.builtins.data_platform.kit.project import KitError
from axiom.extensions.builtins.data_platform.skills.kit import _render_events

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)

RUNS = """
from datetime import datetime
from axiom_guest import DerivedEvent, NotNow, transform

@transform("high_level", version="2", roles=("level",), family="alarms", chunk_seconds=3600)
def high(reader, start, end, state, params):
    values = reader.readings(reader.channels("level"), start, end)["value"]
    if values and values[0] == -1.0:
        raise ValueError("a level below zero")
    if values and values[0] == -2.0:
        raise NotNow("the operator log is not in yet")
    began = (state or {}).get("began")
    if values and max(values) > 5.0:
        began = began or start.isoformat()
        return [DerivedEvent(start=datetime.fromisoformat(began), end=None, kind="high")], {"began": began}
    if began:
        return [DerivedEvent(start=datetime.fromisoformat(began), end=start, kind="high")], {}
    return [], {}
"""

NO_FAMILY = """
from axiom_guest import transform

@transform("loose", version="1", roles=("level",))
def loose(reader, start, end, state, params):
    return [], state
"""

OTHER_ROLE = """
from axiom_guest import transform

@transform("flows", version="1", roles=("flow",), family="alarms")
def flows(reader, start, end, state, params):
    return [], state
"""


class StandInReader:
    """The real reader's methods, over one value an hour."""

    site, feed, source_class = "site-a", "rig", "measured"

    def __init__(self, hourly: list[float]) -> None:
        self.hourly = hourly
        self.limit = T0 + len(hourly) * HOUR

    def roles(self):
        return {"level": ("tank.level",)}

    def channels(self, role):
        return self.roles().get(role, ())

    def readings(self, channels, start, end):
        i = int((start - T0) / HOUR)
        if 0 <= i < len(self.hourly):
            yield (start, channels[0], self.hourly[i])

    def buckets(self, channel, start, end, *, seconds=1.0):
        return []

    def units(self):
        return {"tank.level": "m"}


def _kit(tmp_path: Path, files: dict[str, str]):
    root = tmp_path / "site-a"
    kit.init(root, "site-a")
    project = kit.load(root)
    folder = project.folder("transforms")
    folder.mkdir(exist_ok=True)
    for name, text in files.items():
        (folder / name).write_text(text, encoding="utf-8")
    return project


def _walk(project, hourly: list[float], **more):
    reader = StandInReader(hourly)
    with try_derive.open_transforms(project) as found:
        (transform,) = [t for t in found if t.name == "high_level"]
        return try_derive.walk(
            transform,
            reader,
            T0,
            reader.limit - timedelta(microseconds=1),
            file=found.files[transform.name],
            **more,
        )


def test_a_transform_runs_chunk_by_chunk_with_the_state_one_chunk_hands_the_next(tmp_path):
    project = _kit(tmp_path, {"high.py": RUNS})
    got = _walk(project, [1.0, 9.0, 9.0, 1.0, 1.0])
    assert (got["transform"], got["version"], got["family"]) == ("high_level", "2", "alarms")
    assert (got["feed"], got["source_class"], got["chunks"]) == ("rig", "measured", 5)
    # One run of two hours, opened in one chunk and closed by a later one: one event.
    assert got["events"] == 1
    assert got["sample"] == [
        {
            "start": (T0 + HOUR).isoformat(),
            "end": (T0 + 3 * HOUR).isoformat(),
            "kind": "high",
            "label": "",
        }
    ]


def test_an_event_still_running_at_the_end_of_the_samples_is_shown_open(tmp_path):
    project = _kit(tmp_path, {"high.py": RUNS})
    got = _walk(project, [1.0, 9.0])
    assert got["sample"] == [
        {"start": (T0 + HOUR).isoformat(), "end": None, "kind": "high", "label": ""}
    ]


def test_a_transform_that_raises_stops_the_try_naming_its_file_and_chunk(tmp_path):
    project = _kit(tmp_path, {"high.py": RUNS})
    with pytest.raises(KitError) as failed:
        _walk(project, [1.0, -1.0])
    said = str(failed.value)
    assert "transforms/high.py" in said and "high_level" in said
    assert (T0 + HOUR).isoformat() in said and "ValueError: a level below zero" in said


def test_a_transform_that_asks_to_wait_is_reported_waiting_not_failed(tmp_path):
    project = _kit(tmp_path, {"high.py": RUNS})
    got = _walk(project, [1.0, -2.0, 9.0])
    assert got["chunks"] == 1 and got["events"] == 0
    assert got["waiting"] == "the operator log is not in yet"


def test_a_long_sample_stops_at_the_chunk_limit_and_says_so(tmp_path):
    project = _kit(tmp_path, {"high.py": RUNS})
    got = _walk(project, [1.0] * 6, max_chunks=4)
    assert got["chunks"] == 4 and "4 chunks" in got["stopped"]


def test_a_transform_whose_roles_no_feed_carries_is_named_with_what_is_missing(tmp_path):
    project = _kit(tmp_path, {"flows.py": OTHER_ROLE})
    with try_derive.open_transforms(project) as found:
        ran, idle = try_derive.dry_run(found, [StandInReader([1.0])], extent=lambda r: (T0, T0))
    assert ran == []
    assert idle == [
        {
            "transform": "flows",
            "why": "no feed in the samples has a channel with the role flow. "
            "Give a channel that role in silver/roles.toml",
        }
    ]


def test_a_kit_with_no_transforms_has_nothing_to_try(tmp_path):
    project = _kit(tmp_path, {})
    with try_derive.open_transforms(project) as found:
        assert found == []


def test_the_check_refuses_a_transform_a_node_could_not_run(tmp_path):
    project = _kit(tmp_path, {"loose.py": NO_FAMILY})
    blocking, _ = check.transform_findings(project)
    assert len(blocking) == 1
    assert "transforms/" in blocking[0] and "loose" in blocking[0] and "family" in blocking[0]


def test_the_check_notes_a_transform_whose_role_the_kit_gives_no_channel(tmp_path):
    project = _kit(tmp_path, {"high.py": RUNS})
    blocking, notes = check.transform_findings(project)
    assert blocking == []
    assert any("high_level" in n and "level" in n and "silver/roles.toml" in n for n in notes)


def test_the_report_reads_as_a_tier_of_its_own_and_says_nothing_was_written(tmp_path):
    project = _kit(tmp_path, {"high.py": RUNS, "flows.py": OTHER_ROLE})
    with try_derive.open_transforms(project) as found:
        reader = StandInReader([1.0, 9.0])
        ran, idle = try_derive.dry_run(
            found, [reader], extent=lambda r: (T0, r.limit - timedelta(microseconds=1))
        )
    text = "\n".join(_render_events({"ran": ran, "idle": idle}))
    assert "nothing is written" in text
    assert "high_level v2 on rig (measured): 1 event in 2 chunks, family alarms" in text
    assert f"high  {(T0 + HOUR).isoformat()} → still running" in text
    assert "! flows did not run: no feed in the samples has a channel with the role flow" in text
    assert _render_events(None) == []
