# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A maximum or minimum is never won by a reading whose quality verdict is ``bad``.

A corrupt row (every companion channel zero, the main one far above anything the instrument
can read) carries the verdict ``bad``. ``data show --fn max`` returned it as the day's peak,
and an answer quoted it as an excursion that never happened (chat trace study 2026-12-04,
item 5). An extremum is one row's reading, so one bad row decides it: by default it is
read over the readings whose verdict is not ``bad``, and the answer says how many were left
out. ``include_bad`` asks for every reading on purpose.
"""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.data_platform import gold_query as gq

_COLS = [("ts", "timestamp"), ("value", "double precision"), ("quality", "text")]
_BAD = '"quality" IS DISTINCT FROM %s'


class FakeCursor:
    def __init__(self, results):
        self._results = list(results)
        self.calls: list[tuple[str, list]] = []
        self._last = None

    def execute(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), list(params or [])))
        self._last = self._results.pop(0) if self._results else []

    def fetchall(self):
        return self._last

    def fetchone(self):
        return self._last[0] if self._last else None


def _notes(out) -> str:
    prov = out["provenance"]
    return " ".join([*(prov.get("notes") or []), prov.get("note") or ""])


@pytest.mark.parametrize("fn", ["max", "min"])
def test_an_aggregate_extremum_leaves_bad_readings_out_and_says_so(fn):
    cur = FakeCursor([_COLS, [("good", 1438), ("bad", 2)], [(972.0, 1438, 1438)]])
    out = gq.aggregate(cur, table="signals", column="value", fn=fn)
    sql, params = next(c for c in cur.calls if f"{fn}(" in c[0])
    assert _BAD in sql and "bad" in params
    assert out["data"]["value"] == 972.0
    assert "2 readings marked bad were left out" in _notes(out)
    assert "bad" not in out["provenance"].get("composition", {}).get("quality", {})


def test_a_series_extremum_leaves_bad_readings_out_and_says_so():
    cur = FakeCursor([_COLS, [("good", 10), ("bad", 1)], [("2026-03-10T00:00:00", 9.0, 5, 0)]])
    out = gq.series(cur, table="signals", column="value", fn="max", bucket="1 hour", time_column="ts")
    sql, _ = next(c for c in cur.calls if "date_bin" in c[0])
    assert _BAD in sql
    assert "1 reading marked bad was left out" in _notes(out)


def test_include_bad_reads_every_reading_on_purpose():
    cur = FakeCursor([_COLS, [("good", 10), ("bad", 1)], [(1180.0, 11, 11)]])
    gq.aggregate(cur, table="signals", column="value", fn="max", include_bad=True)
    sql, _ = next(c for c in cur.calls if "max(" in c[0])
    assert _BAD not in sql


def test_negative_control_a_mean_is_unchanged():
    cur = FakeCursor([_COLS, [("good", 10), ("bad", 1)], [(5.0, 11, 11)]])
    gq.aggregate(cur, table="signals", column="value", fn="mean", allow_mixed=True)
    sql, _ = next(c for c in cur.calls if "avg(" in c[0])
    assert _BAD not in sql


def test_negative_control_no_bad_reading_means_no_clause_and_no_note():
    cur = FakeCursor([_COLS, [("good", 10)], [(9.0, 10, 10)]])
    out = gq.aggregate(cur, table="signals", column="value", fn="max")
    sql, _ = next(c for c in cur.calls if "max(" in c[0])
    assert _BAD not in sql and "marked bad" not in _notes(out)
