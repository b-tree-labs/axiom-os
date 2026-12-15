# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Transforms derive events from what conform changed (ADR-20261207-1924 D4, D5).

Conform runs, records what it changed and how far each feed is complete; the
derive pass runs after it. These tests drive both, against a real TimescaleDB,
with one small detector: a stretch of readings above a site's threshold is an
event. The detector is a stand-in; what is tested is the stage around it.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import psycopg
import pytest

from axiom.extensions.builtins.data_platform.conformance import SILVER_DDL, NormalizerRegistry
from axiom.extensions.builtins.data_platform.conformance import change_feed as cf
from axiom.extensions.builtins.data_platform.conformance.runner import run_conform
from axiom.extensions.builtins.data_platform.conformance.watermarks import WATERMARKS_TABLE
from axiom.extensions.builtins.data_platform.derive import (
    DerivedEvent,
    NotNow,
    Transform,
    TransformRegistry,
    store,
)
from axiom.extensions.builtins.data_platform.derive.runner import run_derive

SCHEMA_REF = "loop/frame-v1"
CONNECTOR = "loop"
SITE = "site-a"
FEED = "loop.live"
D1 = datetime(2026, 10, 1, tzinfo=UTC)
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)


def _normalize(rec):
    row = rec["row"]
    out = {
        "feed": FEED, "channel": "L1", "ts": row["ts"], "value": float(row["v"]),
        "unit": "m", "quality": "ok", "source_class": "measured", "role": "level",
    }  # fmt: skip
    if row.get("complete"):
        out["_complete_through"] = row["complete"]
    yield out


def _line(at: datetime, v: float, complete: datetime | None = None) -> str:
    row = {"ts": at.isoformat(), "v": v}
    if complete:
        row["complete"] = complete.isoformat()
    return json.dumps({
        "item_id": at.isoformat(), "schema_ref": SCHEMA_REF,
        "row_hash": hashlib.sha256(at.isoformat().encode()).hexdigest(), "row": row,
    })  # fmt: skip


def _day(day: datetime, highs: list[tuple[float, float]], *, complete: bool = True) -> list[str]:
    """One reading an hour for a day: 9.0 inside each ``(from_hour, to_hour)``, else 1.0."""
    done = day + DAY if complete else None
    return [
        _line(day + h * HOUR, 9.0 if any(a <= h < b for a, b in highs) else 1.0, done)
        for h in range(24)
    ]


def _high_runs(reader, start, end, state, params):
    """A stretch of ``level`` readings above ``params['above']`` is one ``high`` event."""
    since = datetime.fromisoformat(state["since"]) if state and state.get("since") else None
    events = []
    for ts, _channel, value in reader.readings(reader.channels("level"), start, end):
        if value > params["above"] and since is None:
            since = ts
        elif value <= params["above"] and since is not None:
            events.append(DerivedEvent(since, ts, "high", channels=("L1",)))
            since = None
    if since is not None:
        events.append(DerivedEvent(since, None, "high", channels=("L1",)))
    return events, {"since": since.isoformat() if since else None}


def _transform(version: str = "1", derive=_high_runs, name: str = "high_runs") -> Transform:
    return Transform(name=name, version=version, roles=("level",), family="levels", derive=derive)


@pytest.fixture
def env(timescale_dsn, tmp_path, monkeypatch):
    from axiom.extensions.builtins.data_platform.agents.plinth.connectors import (
        ConnectorConfig,
        save_connector,
    )

    with psycopg.connect(timescale_dsn, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS silver CASCADE")
        c.execute("DROP SCHEMA IF EXISTS gold CASCADE")
        for table in (WATERMARKS_TABLE, cf.CHANGES_TABLE, cf.WATERMARKS_TABLE, store.CURSORS_TABLE,
                      store.CHECKPOINTS_TABLE, store.FAILURES_TABLE):  # fmt: skip
            c.execute(f"DROP TABLE IF EXISTS {table}")
        for stmt in SILVER_DDL:
            c.execute(stmt)
    state = tmp_path / "state"
    (state / "transforms").mkdir(parents=True)
    root = tmp_path / "bronze"
    root.mkdir()
    save_connector(
        ConnectorConfig(name=CONNECTOR, kind="push", site=SITE, bronze_root=str(root),
                        params={"schema_ref": SCHEMA_REF}),
        state_dir=state,
    )  # fmt: skip
    normalizers = NormalizerRegistry()
    normalizers.register(SCHEMA_REF, _normalize)
    monkeypatch.setenv(cf.FLAG_ENV, "on")
    registry = TransformRegistry()
    registry.register(_transform())
    files = {"n": 0}

    def land(lines: list[str]) -> None:
        files["n"] += 1
        path = root / CONNECTOR / "_rows" / "2026-10-01" / f"f{files['n']:03d}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(line + "\n" for line in lines))
        run_conform(bronze_root=root, dsn=timescale_dsn, state_dir=state, registry=normalizers)

    def configure(above: float = 5.0, *, approved: bool = True, version: int = 1) -> None:
        (state / "transforms" / "site-a-high-runs.toml").write_text(
            f'site = "{SITE}"\ntransform = "high_runs"\nid = "site-a/levels"\nversion = {version}\n'
            + ('approved_by = "the site lead, 2026-12-01"\n' if approved else "")
            + f"[params]\nabove = {above}\n"
        )

    def derive(reg: TransformRegistry | None = None, **kw):
        return run_derive(dsn=timescale_dsn, state_dir=state, registry=reg or registry, **kw)

    def events(*, retired: bool = False):
        where = "" if retired else "WHERE retired_at IS NULL"
        with psycopg.connect(timescale_dsn) as c:
            return [
                SimpleNamespace(start=r[0], end=r[1], open=r[2], version=r[3], provisional=r[4],
                                derivation=r[5], id=r[6], retired_by=r[7])
                for r in c.execute(
                    "SELECT start_at, end_at, open, transform_version, provisional, derivation, "
                    f"event_id, retired_by_run FROM {store.EVENTS_TABLE} {where} ORDER BY start_at, "
                    "transform_version"
                )
            ]  # fmt: skip

    return SimpleNamespace(state=state, land=land, configure=configure, derive=derive, events=events,
                           dsn=timescale_dsn, registry=registry)  # fmt: skip


def _spans(events) -> list[tuple[int, int | None]]:
    """Events as (start hour, end hour) from D1."""
    hours = lambda t: None if t is None else int((t - D1) / HOUR)  # noqa: E731
    return [(hours(e.start), hours(e.end)) for e in events]


def test_a_stretch_above_the_threshold_becomes_an_event(env):
    env.configure()
    env.land(_day(D1, [(3, 6), (10, 12)]))
    report = env.derive()
    assert report["ran"] and report["feeds"][0]["chunks"] == 1
    assert _spans(env.events()) == [(3, 6), (10, 12)]
    (first, _) = env.events()
    assert not first.open and not first.provisional
    assert first.derivation["config"] == {"id": "site-a/levels", "version": "1", "approved": True}
    assert first.derivation["deposits"] == [f"{CONNECTOR}/_rows/2026-10-01/f001.jsonl"]


def test_a_site_that_has_declared_no_configuration_gets_no_events(env):
    env.land(_day(D1, [(3, 6)]))
    report = env.derive()
    assert report["not_configured"] == [{"site": SITE, "feed": FEED, "transform": "high_runs"}]
    assert env.events() == [] and report["feeds"] == []


def test_a_feed_with_no_watermark_is_not_derived_and_the_report_says_so(env):
    env.configure()
    env.land(_day(D1, [(3, 6)], complete=False))
    report = env.derive()
    assert report["waiting_for_watermark"] == [
        {"site": SITE, "feed": FEED, "source_class": "measured"}
    ]
    assert env.events() == []


def test_an_event_still_running_at_the_watermark_is_open_and_a_later_pass_closes_it(env):
    env.configure()
    env.land(_day(D1, [(20, 24)]))
    env.derive()
    (running,) = env.events()
    assert running.open and running.end is None and _spans([running]) == [(20, None)]
    env.land(_day(D1 + DAY, [(0, 2)]))
    env.derive()
    (closed,) = env.events()
    assert closed.id == running.id, "one event across two days, not two halves"
    assert not closed.open and _spans([closed]) == [(20, 26)]


def test_a_second_pass_with_nothing_new_derives_nothing(env):
    env.configure()
    env.land(_day(D1, [(3, 6)]))
    env.derive()
    again = env.derive()
    assert again["feeds"][0]["chunks"] == 0 and _spans(env.events()) == [(3, 6)]


def test_a_late_correction_replaces_its_day_and_retires_what_is_no_longer_found(env):
    env.configure()
    for n in range(4):
        env.land(_day(D1 + n * DAY, [(3, 6)]))
    env.derive()
    before = env.events()
    assert _spans(before) == [(3, 6), (27, 30), (51, 54), (75, 78)]
    # Day 2 is delivered again, corrected: its stretch never happened.
    env.land([_line(D1 + DAY + h * HOUR, 1.5, D1 + 2 * DAY) for h in range(24)])
    report = env.derive()
    assert report["feeds"][0]["chunks"] == 1, (
        "what day 2 hands forward did not change: days 3, 4 are left"
    )
    assert _spans(env.events()) == [(3, 6), (51, 54), (75, 78)]
    gone = [e for e in env.events(retired=True) if e.retired_by]
    assert _spans(gone) == [(27, 30)] and gone[0].retired_by == report["run_id"]
    assert [e.id for e in env.events()] == [before[0].id, before[2].id, before[3].id]


def test_a_correction_that_changes_what_follows_goes_on_until_it_stops_differing(env):
    env.configure()
    env.land(_day(D1, [(20, 24)]))
    env.land(_day(D1 + DAY, [(0, 2)]))
    env.land(_day(D1 + 2 * DAY, [(5, 6)]))
    env.derive()
    assert _spans(env.events()) == [(20, 26), (53, 54)]
    # Day 1 corrected: the stretch that ran over midnight never started.
    env.land([_line(D1 + h * HOUR, 1.5, D1 + DAY) for h in range(24)])
    report = env.derive()
    assert report["feeds"][0]["chunks"] == 2, "day 1, and day 2 because day 1 now hands it nothing"
    assert _spans(env.events()) == [(24, 26), (53, 54)]


def test_events_from_an_unapproved_configuration_are_provisional(env):
    env.configure(approved=False)
    env.land(_day(D1, [(3, 6)]))
    env.derive()
    (ev,) = env.events()
    assert ev.provisional and ev.derivation["config"]["approved"] is False
    with psycopg.connect(env.dsn) as c:
        row = c.execute(f"SELECT provisional, attributes FROM {store.EVENTS_VIEW}").fetchone()
    assert row[0] is True and row[1]["provisional"] is True


def test_one_transform_failing_does_not_stop_another(env):
    env.configure()
    env.land(_day(D1, [(3, 6)]))

    def broken(reader, start, end, state, params):
        raise RuntimeError("always")

    reg = TransformRegistry()
    reg.register(
        Transform(name="a_broken", version="1", roles=("level",), family="levels",
                  derive=broken, needs_config=False)
    )  # fmt: skip
    reg.register(_transform())
    report = env.derive(reg)
    by_name = {f["transform"]: f for f in report["feeds"]}
    assert by_name["a_broken"]["failed"] and by_name["high_runs"]["failed"] is None
    assert _spans(env.events()) == [(3, 6)], "the transform after the broken one ran"


def test_a_transform_that_raises_has_its_chunk_recorded_and_tried_again(env):
    env.configure()
    env.land(_day(D1, [(3, 6)]))
    env.land(_day(D1 + DAY, [(4, 5)]))
    calls = {"n": 0}

    def flaky(reader, start, end, state, params):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("a bad day")
        return _high_runs(reader, start, end, state, params)

    reg = TransformRegistry()
    reg.register(_transform(derive=flaky))
    report = env.derive(reg)
    feed = report["feeds"][0]
    assert (
        feed["failed"]["chunk_start"] == (D1 + DAY).isoformat()
        and "a bad day" in feed["failed"]["error"]
    )
    assert feed["derived_through"] == (D1 + DAY).isoformat()
    assert _spans(env.events()) == [(3, 6)], "day 1 committed; day 2 rolled back"
    with psycopg.connect(env.dsn) as c:
        assert c.execute(f"SELECT attempts FROM {store.FAILURES_TABLE}").fetchall() == [(1,)]
    retry = env.derive(reg)
    assert retry["feeds"][0]["failed"] is None and _spans(env.events()) == [(3, 6), (28, 29)]
    with psycopg.connect(env.dsn) as c:
        assert c.execute(f"SELECT count(*) FROM {store.FAILURES_TABLE}").fetchone()[0] == 0


def test_a_new_version_replays_from_the_start_and_retires_the_old_versions_events(env):
    env.configure()
    env.land(_day(D1, [(3, 6)]))
    env.land(_day(D1 + DAY, [(4, 5)]))
    env.derive()
    assert {e.version for e in env.events()} == {"1"}
    reg = TransformRegistry()
    reg.register(_transform(version="2"))
    report = env.derive(reg)
    assert report["feeds"][0]["chunks"] == 2, "a new version reads the feed from the start"
    assert [(e.version, s) for e, s in zip(env.events(), _spans(env.events()), strict=True)] == [
        ("2", (3, 6)), ("2", (28, 29)),
    ]  # fmt: skip
    assert len(env.events(retired=True)) == 4, "the old version's events are kept, retired"


def test_a_bounded_pass_stops_and_the_next_one_goes_on(env):
    env.configure()
    for n in range(3):
        env.land(_day(D1 + n * DAY, [(3, 6)]))
    first = env.derive(max_chunks=2)
    assert first["feeds"][0]["chunks"] == 2 and "stopped" in first["feeds"][0]
    assert _spans(env.events()) == [(3, 6), (27, 30)]
    second = env.derive(max_chunks=2)
    assert second["feeds"][0]["chunks"] == 1 and _spans(env.events()) == [
        (3, 6),
        (27, 30),
        (51, 54),
    ]


def test_readings_conformed_before_the_change_feed_existed_are_derived_too(env, monkeypatch):
    env.configure()
    monkeypatch.setenv(cf.FLAG_ENV, "off")
    env.land(_day(D1, [(3, 6)]))
    monkeypatch.setenv(cf.FLAG_ENV, "on")
    env.land(_day(D1 + DAY, [(4, 5)]))
    env.derive()
    assert _spans(env.events()) == [(3, 6), (28, 29)], "the first pass starts where the data starts"


def test_the_gold_view_meets_the_timeline_events_source_contract(env):
    from axiom.extensions.builtins.charts.timeline_events import check_contract

    env.configure()
    env.land(_day(D1, [(3, 6)]))
    env.derive()
    with psycopg.connect(env.dsn) as c:
        cols = dict(c.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'gold' AND table_name = 'derived_events'"
        ).fetchall())  # fmt: skip
    check_contract(cols, relation=store.EVENTS_VIEW)


def test_without_a_change_feed_the_pass_says_so_and_does_nothing(env):
    report = env.derive()
    assert report["ran"] is False and "change feed" in report["why"]


def test_a_transform_that_says_not_now_waits_without_a_failure(env):
    env.configure()
    env.land(_day(D1, [(3, 6)]))
    quiet = {"on": True}

    def polite(reader, start, end, state, params):
        if quiet["on"]:
            raise NotNow("the site's quiet hours")
        return _high_runs(reader, start, end, state, params)

    reg = TransformRegistry()
    reg.register(_transform(derive=polite))
    feed = env.derive(reg)["feeds"][0]
    assert feed["waiting"] == "the site's quiet hours" and feed["failed"] is None
    with psycopg.connect(env.dsn) as c:
        assert c.execute(f"SELECT count(*) FROM {store.FAILURES_TABLE}").fetchone()[0] == 0
    assert env.events() == []
    quiet["on"] = False
    env.derive(reg)
    assert _spans(env.events()) == [(3, 6)]


def test_a_running_event_the_next_chunk_sees_differently_is_retired(env):
    env.configure()
    env.land(_day(D1, [(20, 24)]))

    def renames(reader, start, end, state, params):
        events, state = _high_runs(reader, start, end, state, params)
        if start > D1:  # with the next day in hand it calls the stretch something else
            events = [DerivedEvent(e.start, e.end, "long_high") for e in events]
        return events, state

    reg = TransformRegistry()
    reg.register(_transform(derive=renames))
    env.derive(reg)
    assert [e.open for e in env.events()] == [True]
    env.land(_day(D1 + DAY, [(0, 2)]))
    env.derive(reg)
    (only,) = env.events()
    assert _spans([only]) == [(20, 26)] and not only.open
    assert len(env.events(retired=True)) == 2, "the running one it no longer returns is retired"


def test_the_reader_gives_each_second_its_first_and_last_and_the_feeds_units(env):
    from axiom.extensions.builtins.data_platform.derive.reader import Reader

    env.configure()
    samples = ((0, 2.0), (300, 9.0), (700, 1.0), (1500, 4.0))
    env.land([_line(D1 + timedelta(milliseconds=ms), v, D1 + DAY) for ms, v in samples])
    with psycopg.connect(env.dsn) as c, c.cursor() as cur:
        reader = Reader(cur, site=SITE, feed=FEED, source_class="measured", limit=D1 + DAY)
        rows = reader.buckets("L1", D1, D1 + HOUR)
        assert [(r[1], r[2], r[3], r[5], r[6]) for r in rows] == [
            (3, 1.0, 9.0, 2.0, 1.0),
            (1, 4.0, 4.0, 4.0, 4.0),
        ]
        assert reader.units() == {"L1": "m"}


def test_a_transform_is_told_which_configuration_it_runs_under(env):
    env.configure(approved=False, version=4)
    env.land(_day(D1, [(3, 6)]))
    seen = {}

    def looks(reader, start, end, state, params):
        seen.update(params)
        return [], None

    reg = TransformRegistry()
    reg.register(_transform(derive=looks))
    env.derive(reg)
    assert seen == {
        "above": 5.0,
        "_config": {"id": "site-a/levels", "version": "4", "approved": False},
    }


def test_a_correction_before_a_running_event_does_not_leave_it_without_its_end(env):
    env.configure()
    env.land(_day(D1, [(3, 6), (20, 24)]))
    env.land(_day(D1 + DAY, [(0, 2)]))
    env.derive()
    assert _spans(env.events()) == [(3, 6), (20, 26)]
    # Day 1 is corrected early in the day. The stretch over midnight is untouched, so what
    # day 1 hands forward is the same; day 2 is still derived, because day 1 wrote that
    # stretch as still running and only day 2 knows where it ends.
    env.land([_line(D1 + 3 * HOUR, 1.0, D1 + DAY)])
    report = env.derive()
    assert _spans(env.events()) == [(4, 6), (20, 26)]
    assert report["feeds"][0]["chunks"] == 2
    assert [e.open for e in env.events()] == [False, False]
