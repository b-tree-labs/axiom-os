# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Conform records what it changed, in a change feed (ADR-20261207-1924 D1, D10).

The derive stage runs after conform and needs to know what moved: which feed,
over what span, from which deposits. A scan of silver for "what is new" cannot
answer that (a late deposit writes old timestamps), and a callback loses what
it was told when the listener is down. So conform appends a durable, ordered
record per feed per run, in the same transaction as the readings: the record
and the readings commit together or not at all.

Off unless the ``derive_stage`` flag is on: with it off the pass creates
nothing and does exactly what it did before.

Against a real TimescaleDB (a ``tsdb-*`` container).
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

from axiom.extensions.builtins.data_platform.conformance import SILVER_DDL, NormalizerRegistry
from axiom.extensions.builtins.data_platform.conformance import change_feed as cf
from axiom.extensions.builtins.data_platform.conformance.runner import run_conform
from axiom.extensions.builtins.data_platform.conformance.watermarks import WATERMARKS_TABLE

SCHEMA_REF = "loop/frame-v1"
CONNECTOR = "loop"
SITE = "site-a"
DAY = "2026-10-01"
T0 = datetime(2026, 10, 1, tzinfo=UTC)


def _normalize(rec):
    row = rec["row"]
    yield {
        "feed": row.get("feed", "loop.live"),
        "channel": row["ch"],
        "ts": row["ts"],
        "value": float(row["v"]),
        "unit": "degC",
        "quality": "ok",
        "source_class": row.get("cls", "measured"),
        **({"_complete_through": row["complete"]} if row.get("complete") else {}),
    }


def _line(
    i: int,
    *,
    at: datetime | None = None,
    ch: str = "T1",
    feed: str | None = None,
    cls: str | None = None,
    v: float | None = None,
    complete: datetime | None = None,
) -> str:
    ts = (at or T0 + timedelta(seconds=i)).isoformat()
    row = {"ts": ts, "ch": ch, "v": float(i) if v is None else v}
    if feed:
        row["feed"] = feed
    if cls:
        row["cls"] = cls
    if complete:
        row["complete"] = complete.isoformat()
    return json.dumps(
        {
            "item_id": f"{ts}-{ch}",
            "schema_ref": SCHEMA_REF,
            "row_hash": hashlib.sha256(f"{ts}|{ch}|{feed}|{cls}".encode()).hexdigest(),
            "row": row,
        }
    )


def _write(root: Path, name: str, lines: list[str], *, day: str = DAY) -> Path:
    path = root / CONNECTOR / "_rows" / day / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(line + "\n" for line in lines))
    return path


@pytest.fixture
def env(timescale_dsn, tmp_path, monkeypatch):
    from axiom.extensions.builtins.data_platform.agents.plinth.connectors import (
        ConnectorConfig,
        save_connector,
    )

    with psycopg.connect(timescale_dsn, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS silver CASCADE")
        c.execute("DROP SCHEMA IF EXISTS gold CASCADE")
        c.execute(f"DROP TABLE IF EXISTS {WATERMARKS_TABLE}")
        c.execute(f"DROP TABLE IF EXISTS {cf.CHANGES_TABLE}")
        c.execute(f"DROP TABLE IF EXISTS {cf.WATERMARKS_TABLE}")
        for stmt in SILVER_DDL:
            c.execute(stmt)
    state = tmp_path / "state"
    state.mkdir()
    root = tmp_path / "bronze"
    root.mkdir()
    save_connector(
        ConnectorConfig(
            name=CONNECTOR,
            kind="push",
            site=SITE,
            bronze_root=str(root),
            params={"schema_ref": SCHEMA_REF},
        ),
        state_dir=state,
    )
    registry = NormalizerRegistry()
    registry.register(SCHEMA_REF, _normalize)
    monkeypatch.setenv(cf.FLAG_ENV, "on")

    def run(**over):
        kw = dict(
            bronze_root=root, dsn=timescale_dsn, state_dir=state, registry=registry, batch_size=100
        )
        kw.update(over)
        return run_conform(**kw)

    def changes(after: int = 0):
        with psycopg.connect(timescale_dsn) as c, c.cursor() as cur:
            if not cf.is_present(cur):
                return None
            return cf.changes_since(cur, after)

    def watermark(feed: str = "loop.live", source_class: str = "measured"):
        with psycopg.connect(timescale_dsn) as c, c.cursor() as cur:
            return cf.watermark_of(cur, SITE, feed, source_class)

    def count():
        with psycopg.connect(timescale_dsn) as c:
            return c.execute("SELECT count(*) FROM silver.signals").fetchone()[0]

    return SimpleNamespace(
        root=root, run=run, changes=changes, watermark=watermark, count=count, dsn=timescale_dsn
    )


def test_with_the_flag_off_a_pass_records_nothing_and_creates_nothing(env, monkeypatch):
    monkeypatch.setenv(cf.FLAG_ENV, "off")
    _write(env.root, "a", [_line(i) for i in range(50)])
    stats = env.run()
    assert env.count() == 50
    assert env.changes() is None, "no table: the pass is what it was before the flag"
    assert "change_feed" not in stats


def test_one_record_per_feed_names_the_span_the_rows_and_the_deposit(env):
    _write(env.root, "a", [_line(i) for i in range(300)])
    _write(env.root, "b", [_line(i, feed="loop.model", cls="estimated") for i in range(100, 160)])
    stats = env.run()
    got = env.changes()
    assert sorted((c.site, c.feed, c.source_class, c.rows) for c in got) == [
        (SITE, "loop.live", "measured", 300),
        (SITE, "loop.model", "estimated", 60),
    ]
    live = next(c for c in got if c.feed == "loop.live")
    assert (live.span_start, live.span_end) == (T0, T0 + timedelta(seconds=299))
    assert live.deposits == (f"{CONNECTOR}/_rows/{DAY}/a.jsonl",) and live.deposit_count == 1
    assert live.conform_versions, "the version of the conform logic that wrote them"
    assert len({c.run_id for c in got}) == 1
    assert stats["change_feed"] == {"records": 2, "feeds": 2, "rows": 360}


def test_a_pass_that_changes_nothing_records_nothing(env):
    _write(env.root, "a", [_line(i) for i in range(40)])
    env.run()
    before = env.changes()
    again = env.run()
    assert env.changes() == before
    assert again["change_feed"] == {"records": 0, "feeds": 0, "rows": 0}
    # Reading it all again (a re-derive with nothing to apply) is still not a change.
    env.run(rederive=True)
    assert env.changes() == before


def test_a_long_pass_keeps_one_record_per_feed_and_widens_it_at_each_checkpoint(env):
    _write(env.root, "a", [_line(i) for i in range(1000)])
    env.run(checkpoint_rows=200)
    (only,) = env.changes()
    assert only.rows == 1000 and only.span_end == T0 + timedelta(seconds=999)


class _Interrupted(BaseException):
    """The process dying, not a normalizer error."""


def test_an_interrupted_pass_has_recorded_exactly_what_it_committed(env):
    _write(env.root, "a", [_line(i) for i in range(1000)])
    registry = NormalizerRegistry()
    seen = {"n": 0}

    def dying(rec):
        seen["n"] += 1
        if seen["n"] == 450:
            raise _Interrupted()
        yield from _normalize(rec)

    registry.register(SCHEMA_REF, dying)
    with pytest.raises(_Interrupted):
        env.run(registry=registry, checkpoint_rows=200)
    assert env.count() == 400
    (cut,) = env.changes()
    assert cut.rows == 400 and cut.span_end == T0 + timedelta(seconds=399), (
        "the record and the readings commit together: 400 rows are in silver, 400 are recorded"
    )
    env.run(checkpoint_rows=200)
    first, second = env.changes()
    assert first == cut and second.run_id != cut.run_id
    assert second.rows == 600 and second.span_start == T0 + timedelta(seconds=400)


def test_two_spans_far_apart_are_two_records_so_nothing_between_is_derived_again(env):
    late = T0 + timedelta(days=40)
    _write(env.root, "a", [_line(i) for i in range(20)])
    _write(env.root, "b", [_line(i, at=late + timedelta(seconds=i)) for i in range(30)])
    env.run()
    spans = sorted((c.span_start, c.span_end, c.rows) for c in env.changes())
    assert spans == [
        (T0, T0 + timedelta(seconds=19), 20),
        (late, late + timedelta(seconds=29), 30),
    ]


def test_spans_that_grow_together_become_one_record(env):
    # Out of order: the middle arrives last and joins its neighbours.
    step = cf.SPAN_GAP * 0.75
    _write(env.root, "a", [_line(0, at=T0)])
    _write(env.root, "b", [_line(0, at=T0 + 2 * step)])
    _write(env.root, "c", [_line(0, at=T0 + step)])
    env.run(checkpoint_rows=1)
    (one,) = env.changes()
    assert (one.span_start, one.span_end, one.rows, one.deposit_count) == (T0, T0 + 2 * step, 3, 3)


def test_a_dry_run_records_nothing(env):
    _write(env.root, "a", [_line(i) for i in range(40)])
    env.run(apply=False)
    assert env.count() == 0 and not env.changes()


def test_a_corrected_reading_is_a_change(env):
    path = _write(env.root, "a", [_line(i) for i in range(10)])
    env.run()
    path.write_text(_line(3, v=99.0) + "\n")
    env.run(rebuild=True)
    last = env.changes()[-1]
    at = T0 + timedelta(seconds=3)
    assert (last.span_start, last.span_end, last.rows) == (at, at, 1)


def test_a_record_widened_after_it_was_read_is_seen_again(env):
    with psycopg.connect(env.dsn) as c, c.cursor() as cur:
        feed = cf.ChangeFeed(cur, run_id="run-1")
        row = {
            "site": SITE,
            "feed": "loop.live",
            "source_class": "measured",
            "conform_version": "v1",
        }
        feed.note({**row, "ts": T0, "_deposit": "a"})
        feed.persist(cur)
        c.commit()
        (first,) = cf.changes_since(cur, 0)
        assert cf.changes_since(cur, first.seq) == []
        feed.note({**row, "ts": T0 + timedelta(seconds=5), "_deposit": "b"})
        feed.persist(cur)
        c.commit()
        (wider,) = cf.changes_since(cur, first.seq)
        assert wider.seq > first.seq and wider.rows == 2 and wider.deposits == ("a", "b")
        assert len(cf.changes_since(cur, 0)) == 1, "widened in place, not appended"


def test_the_deposits_named_are_capped_and_still_counted(env):
    with psycopg.connect(env.dsn) as c, c.cursor() as cur:
        feed = cf.ChangeFeed(cur, run_id="run-2")
        for i in range(cf.DEPOSITS_NAMED + 25):
            feed.note(
                {
                    "site": SITE,
                    "feed": "f",
                    "ts": T0 + timedelta(seconds=i),
                    "_deposit": f"d{i:04d}",
                }
            )
        feed.persist(cur)
        c.commit()
        (rec,) = cf.changes_since(cur, 0)
        assert (
            len(rec.deposits) == cf.DEPOSITS_NAMED and rec.deposit_count == cf.DEPOSITS_NAMED + 25
        )
        assert rec.source_class == "measured", "the column default, as silver writes it"


# -- the watermark: the instant a feed is complete through (D3) ----------------

DAY_END = T0 + timedelta(days=1)


def test_a_feed_is_complete_through_what_its_source_declares_not_its_newest_reading(env):
    _write(env.root, "a", [_line(i, complete=DAY_END) for i in range(30)])
    env.run()
    assert env.watermark() == DAY_END, (
        "the source said the day is whole; the newest reading is 00:00:29"
    )


def test_a_feed_whose_source_declares_nothing_has_no_watermark(env):
    _write(env.root, "a", [_line(i) for i in range(30)])
    env.run()
    assert env.watermark() is None, "the newest timestamp seen is not completeness"


def test_a_watermark_never_moves_back(env):
    _write(env.root, "a", [_line(i, complete=DAY_END) for i in range(5)])
    env.run()
    earlier = T0 - timedelta(days=30)
    _write(env.root, "b", [_line(0, at=earlier, complete=earlier + timedelta(days=1))])
    env.run()
    assert env.watermark() == DAY_END, (
        "an older day delivered late does not un-complete a newer one"
    )
    _write(env.root, "c", [_line(0, at=DAY_END, complete=DAY_END + timedelta(days=1))])
    env.run()
    assert env.watermark() == DAY_END + timedelta(days=1)


def test_the_same_readings_delivered_again_as_a_whole_day_complete_the_day(env):
    _write(env.root, "a", [_line(i) for i in range(20)])
    env.run()
    before = env.changes()
    assert env.watermark() is None
    _write(env.root, "b", [_line(i, complete=DAY_END) for i in range(20)])
    again = env.run()
    assert again["rows_changed"] == 0 and env.changes() == before, (
        "nothing changed, nothing recorded"
    )
    assert env.watermark() == DAY_END


def test_watermarks_are_per_feed_and_source_class(env):
    _write(env.root, "a", [_line(i, complete=DAY_END) for i in range(5)])
    _write(env.root, "b", [_line(i, feed="loop.model", cls="estimated") for i in range(5)])
    env.run()
    assert env.watermark() == DAY_END
    assert env.watermark("loop.model", "estimated") is None


def test_an_interrupted_pass_keeps_the_watermark_it_committed_with_its_rows(env):
    half = T0 + timedelta(hours=12)
    lines = [_line(i, complete=half) for i in range(400)]
    lines += [_line(i, complete=DAY_END) for i in range(400, 1000)]
    _write(env.root, "a", lines)
    registry = NormalizerRegistry()
    seen = {"n": 0}

    def dying(rec):
        seen["n"] += 1
        if seen["n"] == 450:
            raise _Interrupted()
        yield from _normalize(rec)

    registry.register(SCHEMA_REF, dying)
    with pytest.raises(_Interrupted):
        env.run(registry=registry, checkpoint_rows=200)
    assert env.count() == 400 and env.watermark() == half, (
        "rows 400..449 declared the whole day and were rolled back: so was their declaration"
    )
