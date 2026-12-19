# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The bus log cannot run the disk out: hard size caps, archives, environment-aware limits.

The owner's condition for shipping the bus log (2026-12-09): "make sure we can deterministically
ensure and have proof that we'll roll and archive logs in such a way to prevent runaway disk
consumption, and that the size and timing is environment aware when setting constraints."

- A per-file cap rolls to ``events-<day>-<n+1>.jsonl``; a finished file is gzipped.
- A total cap for ``bus/`` (active plus archives): oldest goes first, and the directory never
  holds more than the cap plus one line.
- Limits are derived from the filesystem the state dir is on and the deployment environment,
  each overridable by env or settings, and each reports where it came from.
- Below a free-space floor the log stops writing (publishing goes on), one finding is raised,
  and it resumes when space returns.
"""

from __future__ import annotations

import gzip
import json
import random
from collections import namedtuple
from datetime import date, timedelta
from pathlib import Path

import pytest

from axiom.infra.bus import Event, EventBus, durable_log, log_files, log_limits

GiB = 1024**3
MiB = 1024**2
KiB = 1024
Usage = namedtuple("Usage", "total used free")


def fake_disk(total: int, free: int | None = None):
    state = {"free": total // 2 if free is None else free}

    def usage(path):
        return Usage(total, total - state["free"], state["free"])

    usage.state = state
    return usage


def limits(max_bytes=256 * KiB, file_bytes=16 * KiB, retention_days=3, min_free_bytes=1 * MiB):
    return log_limits.Limits.explicit(
        max_bytes=max_bytes, file_bytes=file_bytes, retention_days=retention_days,
        min_free_bytes=min_free_bytes,
    )  # fmt: skip


def transport(directory, *, lim=None, day=date(2026, 12, 9), disk=None, findings=None):
    days = {"today": day}
    t = durable_log.DailyLogTransport(
        directory,
        limits=lim or limits(),
        today=lambda: days["today"],
        disk_usage=disk or fake_disk(100 * GiB),
        on_finding=(lambda kind, payload: findings.append((kind, payload)))
        if findings is not None
        else None,
    )
    t.days = days
    return t


def event(n: int, size: int = 200) -> Event:
    return Event(subject="schedule.job.tick", payload={"seq_id": n, "summary": "x" * size}, source="t")


def all_lines(directory: Path) -> list[dict]:
    out: list[dict] = []
    for f in log_files.scan(directory):
        out.extend(json.loads(line) for line in log_files.iter_lines(f, 0))
    return out


# -- derived limits ------------------------------------------------------------------------


def test_limits_are_derived_from_the_filesystem_and_the_environment(tmp_path):
    big = log_limits.resolve(tmp_path, environ={"AXIOM_ENVIRONMENT": "production"},
                             disk_usage=fake_disk(1000 * GiB), settings={})  # fmt: skip
    assert big.max_bytes.value == 2 * GiB  # 1% would be 10 GiB: the ceiling holds
    assert "ceiling" in big.max_bytes.source and big.max_bytes.source.startswith("derived")
    assert big.file_bytes.value == 64 * MiB
    assert big.retention_days.value == 7
    assert "production" in big.retention_days.source
    assert big.min_free_bytes.value == 4 * GiB
    mid = log_limits.resolve(tmp_path, environ={}, disk_usage=fake_disk(50 * GiB), settings={})
    assert mid.max_bytes.value == int(50 * GiB * 0.01)
    assert mid.file_bytes.value == mid.max_bytes.value // 16
    assert mid.retention_days.value == 3 and "development" in mid.retention_days.source
    assert mid.min_free_bytes.value == 1 * GiB
    small = log_limits.resolve(tmp_path, environ={"ENVIRONMENT": "staging"},
                               disk_usage=fake_disk(2 * GiB), settings={})  # fmt: skip
    assert small.max_bytes.value == 64 * MiB  # the floor
    assert small.retention_days.value == 5
    assert small.min_free_bytes.value == 256 * MiB


def test_every_limit_can_be_overridden_by_env_or_settings_and_says_so(tmp_path):
    lim = log_limits.resolve(
        tmp_path,
        environ={"AXIOM_BUS_LOG_MAX_BYTES": "10M", "AXIOM_BUS_LOG_RETENTION_DAYS": "1"},
        disk_usage=fake_disk(1000 * GiB),
        settings={"bus_log.file_bytes": "512K", "bus_log.min_free_bytes": 123456789,
                  "bus_log.max_bytes": 1},  # env wins over settings  # fmt: skip
    )
    assert (lim.max_bytes.value, lim.max_bytes.source) == (10 * MiB, "env AXIOM_BUS_LOG_MAX_BYTES")
    assert (lim.file_bytes.value, lim.file_bytes.source) == (512 * KiB, "setting bus_log.file_bytes")
    assert lim.retention_days.value == 1
    assert lim.min_free_bytes.value == 123456789
    report = lim.to_dict()
    assert set(report["limits"]) == {"max_bytes", "file_bytes", "retention_days", "min_free_bytes"}
    assert report["filesystem"]["total_bytes"] == 1000 * GiB


def test_a_file_cap_above_a_quarter_of_the_total_is_clamped(tmp_path):
    lim = log_limits.resolve(
        tmp_path,
        environ={"AXIOM_BUS_LOG_MAX_BYTES": "1M", "AXIOM_BUS_LOG_FILE_BYTES": "900K"},
        disk_usage=fake_disk(100 * GiB), settings={},
    )  # fmt: skip
    assert lim.file_bytes.value == 256 * KiB
    assert "clamped" in lim.file_bytes.source


# -- roll, archive, prune --------------------------------------------------------------------


def test_the_day_file_rolls_at_its_cap_and_the_finished_file_is_archived(tmp_path):
    t = transport(tmp_path, lim=limits(file_bytes=4 * KiB))
    for n in range(40):
        t.accept(event(n))
    files = log_files.scan(tmp_path)
    active = [f for f in files if not f.archived]
    archived = [f for f in files if f.archived]
    assert len(active) == 1 and active[0].stem == f"events-20261209-{len(files)}"
    assert archived and all(f.path.name.endswith(".jsonl.gz") for f in archived)
    assert [f.n for f in files] == list(range(1, len(files) + 1))
    for f in archived:
        raw = gzip.decompress(f.path.read_bytes())
        assert f.lines == raw.count(b"\n") and f.raw_bytes == len(raw) <= 4 * KiB
    assert [line["payload"]["seq_id"] for line in all_lines(tmp_path)] == list(range(40))


def test_the_day_turning_archives_yesterday_and_starts_at_one(tmp_path):
    t = transport(tmp_path)
    t.accept(event(1))
    t.days["today"] = date(2026, 12, 10)
    t.accept(event(2))
    names = sorted(f.path.name for f in log_files.scan(tmp_path))
    assert names[1] == "events-20261210-1.jsonl"
    assert names[0].startswith("events-20261209-1-1-") and names[0].endswith(".jsonl.gz")


@pytest.mark.parametrize("seed", range(12))
def test_the_directory_never_exceeds_its_cap_plus_one_line(tmp_path, seed):
    rng = random.Random(seed)
    cap = rng.choice([64, 96, 160, 256]) * KiB
    lim = limits(max_bytes=cap, file_bytes=cap // rng.choice([4, 6, 8, 16]))
    t = transport(tmp_path, lim=lim)
    written = 0
    longest = 0
    for n in range(rng.randint(3000, 5000)):
        e = event(n, size=rng.randint(10, 900))
        size = len(durable_log.encode_line(durable_log.record_for(e)))
        longest = max(longest, size)
        t.accept(e)
        written += size
        if rng.random() < 0.02:
            t.days["today"] += timedelta(days=rng.choice([0, 1]))
        assert log_files.dir_bytes(tmp_path) <= cap + longest, n
    assert written > 4 * cap  # far beyond the cap
    kept = log_files.scan(tmp_path)
    assert kept and not any(p.name.startswith(".tmp-") for p in tmp_path.iterdir())


def test_pruning_is_oldest_first_and_records_what_went(tmp_path):
    t = transport(tmp_path, lim=limits(max_bytes=64 * KiB, file_bytes=4 * KiB))
    for n in range(2000):
        t.accept(event(n, size=400))
    kept = log_files.scan(tmp_path)
    pruned = log_files.scan_pruned(tmp_path)
    assert pruned
    assert max(log_files.key_of(s) for s in pruned) < min(f.key for f in kept)
    survivors = [line["payload"]["seq_id"] for line in all_lines(tmp_path)]
    assert survivors == list(range(survivors[0], 2000))  # a contiguous newest tail
    assert sum(lines for lines, _ in pruned.values()) == survivors[0]  # every pruned line counted


def test_the_same_inputs_keep_and_remove_the_same_files(tmp_path):
    def run(directory):
        t = transport(directory, lim=limits(max_bytes=64 * KiB, file_bytes=4 * KiB))
        for n in range(1500):
            t.accept(Event(subject="a.b", payload={"n": n}, timestamp="2026-12-09T00:00:00+00:00",
                           id=f"{n:08x}"))  # fmt: skip
        return (sorted(f.path.name for f in log_files.scan(directory)),
                sorted(log_files.scan_pruned(directory)))  # fmt: skip

    assert run(tmp_path / "one") == run(tmp_path / "two")


def test_retention_age_removes_archives_from_older_days(tmp_path):
    t = transport(tmp_path, lim=limits(retention_days=2))
    t.accept(event(0))
    for offset in (1, 2, 3, 4):
        t.days["today"] = date(2026, 12, 9) + timedelta(days=offset)
        t.accept(event(offset))
    days = sorted({f.day for f in log_files.scan(tmp_path)})
    assert days == [date(2026, 12, 11), date(2026, 12, 12), date(2026, 12, 13)]
    # A marker outlives its file by a day, so the reader can still count it; then it goes too.
    assert {log_files.key_of(s)[0] for s in log_files.scan_pruned(tmp_path)} == {date(2026, 12, 10)}


def test_start_up_archives_what_a_dead_process_left_and_clears_its_scraps(tmp_path):
    tmp_path.mkdir(exist_ok=True)
    (tmp_path / "events-20261208-3.jsonl").write_text('{"id":"a","subject":"a.b"}\n')
    (tmp_path / ".tmp-events-20261208-2-999.gz").write_bytes(b"half a gzip")
    transport(tmp_path)
    names = sorted(p.name for p in tmp_path.iterdir() if p.is_file())
    assert "events-20261208-3-1-27.jsonl.gz" in names
    assert not any(n.startswith(".tmp-") for n in names)


def test_two_transports_on_one_directory_share_the_caps(tmp_path):
    lim = limits(max_bytes=96 * KiB, file_bytes=8 * KiB)
    a, b = transport(tmp_path, lim=lim), transport(tmp_path, lim=lim)
    for n in range(1500):
        (a if n % 3 else b).accept(event(n, size=300))
        assert log_files.dir_bytes(tmp_path) <= 96 * KiB + 1024
    assert len([f for f in log_files.scan(tmp_path) if not f.archived]) == 1


# -- the low-disk guard -----------------------------------------------------------------------


def test_low_disk_stops_writing_raises_one_finding_and_resumes(tmp_path):
    disk = fake_disk(100 * GiB, free=50 * GiB)
    findings: list = []
    bus = EventBus(transport=transport(tmp_path, disk=disk, findings=findings,
                                       lim=limits(file_bytes=4 * KiB, min_free_bytes=1 * GiB)))  # fmt: skip
    got: list[str] = []
    bus.subscribe("schedule.>", lambda s, p: got.append(s))
    bus.publish("schedule.job.tick", {"seq_id": 0})
    disk.state["free"] = 10 * MiB
    for n in range(1, 400):
        bus.publish("schedule.job.tick", {"seq_id": n, "summary": "y" * 100})
    assert len(got) == 400  # publishing never stopped
    assert [k for k, _ in findings] == ["engaged"]
    assert findings[0][1]["free_bytes"] == 10 * MiB
    during = all_lines(tmp_path)
    ticks = [line for line in during if line["subject"] == "schedule.job.tick"]
    assert len(ticks) < 400 and ticks[-1]["payload"]["seq_id"] < 100
    disk.state["free"] = 50 * GiB
    for n in range(400, 600):
        bus.publish("schedule.job.tick", {"seq_id": n})
    assert [k for k, _ in findings] == ["engaged", "resolved"]
    assert findings[1][1]["dropped"] > 0
    after = [line["payload"].get("seq_id") for line in all_lines(tmp_path)
             if line["subject"] == "schedule.job.tick"]  # fmt: skip
    assert after[-1] == 599


def test_the_default_bus_raises_the_finding_on_the_keel_path(tmp_path, monkeypatch):
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path))
    disk = fake_disk(100 * GiB, free=1 * MiB)
    monkeypatch.setattr(log_limits, "disk_usage", disk)
    monkeypatch.setattr(log_files, "disk_usage", disk)
    bus = durable_log.durable_bus(tmp_path)
    seen: list[tuple[str, dict]] = []
    bus.subscribe("keel.>", lambda s, p: seen.append((s, p)))
    for n in range(300):
        bus.publish("schedule.job.tick", {"seq_id": n})
    assert [s for s, _ in seen] == ["keel.escalation"]
    assert seen[0][1]["check"] == "bus_log_low_disk"
    on_disk = [line["subject"] for line in all_lines(tmp_path / "bus")]
    assert on_disk.count("keel.escalation") == 1 and "schedule.job.tick" not in on_disk


def test_one_finding_per_node_even_with_several_processes(tmp_path):
    disk = fake_disk(100 * GiB, free=512 * KiB)  # below the 1 MiB floor
    a_f, b_f = [], []
    a = transport(tmp_path, disk=disk, findings=a_f)
    b = transport(tmp_path, disk=disk, findings=b_f)
    for n in range(200):
        a.accept(event(n))
        b.accept(event(n))
    assert len(a_f) + len(b_f) == 1


# -- the status report ------------------------------------------------------------------------


def test_status_reports_limits_usage_files_oldest_event_and_guard(tmp_path):
    t = transport(tmp_path, lim=limits(file_bytes=4 * KiB))
    for n in range(60):
        t.accept(Event(subject="a.b", payload={"n": n}, timestamp=f"2026-12-09T00:00:{n:02d}+00:00"))
    disk = fake_disk(10 * GiB, free=5 * GiB)
    report = durable_log.status(directory=tmp_path, disk_usage=disk, environ={}, settings={})
    assert report["enabled"] is True
    assert set(report["limits"]) == {"max_bytes", "file_bytes", "retention_days", "min_free_bytes"}
    assert report["limits"]["max_bytes"]["source"].startswith("derived")
    assert report["usage"]["total_bytes"] == log_files.dir_bytes(tmp_path)
    assert report["usage"]["files"] == len(report["files"]) == len(log_files.scan(tmp_path))
    assert report["usage"]["archives"] >= 1
    assert report["oldest_event"] == "2026-12-09T00:00:00+00:00"
    assert report["guard"] == {"engaged": False, "free_bytes": 5 * GiB,
                               "min_free_bytes": report["limits"]["min_free_bytes"]["value"],
                               "marker": False}  # fmt: skip
    low = durable_log.status(directory=tmp_path, disk_usage=fake_disk(10 * GiB, free=1),
                             environ={}, settings={})  # fmt: skip
    assert low["guard"]["engaged"] is True


def test_status_of_a_node_that_never_logged(tmp_path):
    report = durable_log.status(directory=tmp_path / "bus", disk_usage=fake_disk(10 * GiB),
                                environ={}, settings={})  # fmt: skip
    assert report["files"] == [] and report["usage"]["total_bytes"] == 0
    assert report["oldest_event"] is None
