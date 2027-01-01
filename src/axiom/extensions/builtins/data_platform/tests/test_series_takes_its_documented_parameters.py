# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``data.series`` answers the parameters it documents.

Every ``data__series`` call a chat model made failed: a ``window`` of ``{start, end}`` was
refused for lacking a ``column`` although ``time_column`` named it, a bucket of ``1h`` or
``15m`` (the spelling ``data.show`` takes) was refused, and ``gold.signals`` was refused as a
table name although that is how every answer names its source. Each refusal cost the turn a
round. These are the calls as a model writes them.
"""

from __future__ import annotations

import logging

import pytest

from axiom.extensions.builtins.data_platform import gold_query as gq
from axiom.extensions.builtins.data_platform.skills import gold
from axiom.infra.skills import SkillContext, SkillRegistry, SkillResult

_COLS = [("ts", "timestamp"), ("value", "double precision")]
_POINTS = [("2026-03-10T00:00:00", 1.0), ("2026-03-10T01:00:00", 2.0)]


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


def _series_sql(cur: FakeCursor) -> tuple[str, list]:
    return next(c for c in cur.calls if "date_bin" in c[0])


def test_a_window_without_a_column_is_read_on_the_time_column():
    cur = FakeCursor([_COLS, _POINTS])
    out = gq.series(cur, table="signals", column="value", bucket="1 hour", time_column="ts",
                    window={"start": "2026-03-10T00:00:00Z", "end": "2026-03-11T00:00:00Z"})
    sql, params = _series_sql(cur)
    assert '"ts" >= %s' in sql and '"ts" < %s' in sql
    assert params[1:] == ["2026-03-10T00:00:00Z", "2026-03-11T00:00:00Z"]
    assert len(out["data"]["series"]) == 2


def test_a_window_sent_as_json_text_is_read_as_the_object():
    cur = FakeCursor([_COLS, _POINTS])
    gq.series(cur, table="signals", column="value", bucket="1 hour", time_column="ts",
              window='{"start": "2026-03-10T00:00:00Z", "end": "2026-03-11T00:00:00Z"}')
    sql, _ = _series_sql(cur)
    assert '"ts" >= %s' in sql


@pytest.mark.parametrize(("asked", "bound"), [
    ("1h", "1 hour"), ("15m", "15 minutes"), ("1d", "1 day"), ("30s", "30 seconds"),
    ("15min", "15 minutes"), ("2 hours", "2 hours"), ("1 hour", "1 hour"),
])
def test_a_bucket_in_shorthand_is_the_interval_it_means(asked, bound):
    cur = FakeCursor([_COLS, _POINTS])
    out = gq.series(cur, table="signals", column="value", bucket=asked, time_column="ts")
    _, params = _series_sql(cur)
    assert params[0] == bound
    assert out["data"]["bucket"] == bound


def test_a_bucket_that_is_not_an_interval_is_still_refused():
    cur = FakeCursor([_COLS])
    with pytest.raises(gq.FilterSyntaxError):
        gq.series(cur, table="signals", column="value", bucket="1h; DROP TABLE x", time_column="ts")


def test_a_table_named_with_its_tier_is_the_table():
    cur = FakeCursor([_COLS, _POINTS])
    out = gq.series(cur, table="gold.signals", column="value", bucket="1h", time_column="ts")
    sql, _ = _series_sql(cur)
    assert 'FROM "gold"."signals"' in sql
    assert out["provenance"]["source"] == "gold.signals"


def test_a_table_named_with_another_tier_is_still_refused():
    cur = FakeCursor([_COLS])
    with pytest.raises(gq.UnknownObject):
        gq.series(cur, table="silver.signals", column="value", bucket="1h", time_column="ts")


def test_the_aggregate_takes_the_same_spellings():
    cur = FakeCursor([_COLS, [(2.0, 2, 2)]])
    out = gq.aggregate(cur, table="gold.signals", column="value", fn="max",
                       window={"start": "2026-03-10T00:00:00Z", "end": "2026-03-11T00:00:00Z"})
    sql, _ = next(c for c in cur.calls if "max(" in c[0])
    assert '"ts" >= %s' in sql and 'FROM "gold"."signals"' in sql
    assert out["data"]["value"] == 2.0


def test_the_served_verb_takes_the_call_a_model_wrote(monkeypatch, tmp_path):
    """The skill a chat model calls, end to end down to the SQL, with the study's arguments."""
    monkeypatch.setattr(gold, "_GUARD", None)
    cur = FakeCursor([[*_COLS, ("channel", "text")], _POINTS])

    def _run(params, ctx, fn, **kw):
        pre = kw.get("pre")
        if pre is not None:
            from axiom.infra import serving_guard as sgm

            refusal = pre(sgm.ServingGuard(sgm.load_policy()).admit(
                verb="data.series", cost_class="series", caller_class="operator", principal="t").budget)
            if refusal is not None:
                return refusal
        return SkillResult(ok=True, value=fn(cur))

    monkeypatch.setattr(gold, "_run", _run)
    ctx = SkillContext(registry=SkillRegistry(), state_dir=tmp_path,
                       logger=logging.getLogger("test"), surface="cli")
    result = gold.series({"table": "gold.signals", "column": "value", "time_column": "ts",
                          "bucket": "1h", "fn": "max", "filter": "channel = 'T1'",
                          "window": {"start": "2026-03-10T00:00:00Z", "end": "2026-03-11T00:00:00Z"}},
                         ctx)
    assert result.ok, result.errors
    sql, params = _series_sql(cur)
    assert params[0] == "1 hour"
    assert '"ts" >= %s' in sql and 'FROM "gold"."signals"' in sql
    assert result.value["served"]["requested"]["bucket_seconds"] == 3600
