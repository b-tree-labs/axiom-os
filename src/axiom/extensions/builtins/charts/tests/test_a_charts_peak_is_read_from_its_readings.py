# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A prebuilt chart's peak, its lowest value and "at the peak" come from the readings, not the drawing.

The chart is drawn from bucket means, so its highest point is the highest one-minute MEAN: a
short excursion is flattened, and its time is the bucket's. An answer said "peaked at 907.9 kW
at 18:07" where the readings peaked at 972 kW at 18:15 (chat trace study 2026-12-04, item 3).
And read through a node's data door, a bucket's mean includes a reading marked ``bad``, so a
corrupt row decided which minute was "the peak", and the positions "at the peak" were read at
that minute (item 5). The facts and the peak recipes read each bucket's maximum and minimum
over the readings whose verdict is not ``bad``.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from axiom.extensions.builtins.charts import kinds_sources as ks
from axiom.extensions.builtins.charts import prebuilt_match as pm
from axiom.extensions.builtins.charts import role_groups as rg

from .test_role_groups import DAY, NOW, SITE, TEMPLATE, FakeGold

OFFSET = FakeGold.OFFSET
#: One good reading far above its minute's others: 09:15:20 site time.
SPIKE_AT = datetime(2026, 9, 10, 9, 15, 20, tzinfo=UTC).timestamp() + OFFSET
SPIKE = 140.0
#: A corrupt row marked bad: 07:14:30 site time, the level far above anything real.
CORRUPT_AT = datetime(2026, 9, 10, 7, 14, 30, tzinfo=UTC).timestamp() + OFFSET
CORRUPT = 900.0


def _raw(channel: str, start: datetime, end: datetime) -> list[ks.Reading]:
    """Readings every ten seconds, with the spike and the corrupt row in them."""
    gold = FakeGold()
    out: list[ks.Reading] = []
    t = start.timestamp()
    while t < end.timestamp():
        v = gold._value(channel, t)  # noqa: SLF001 - the fixture's own curve
        if v is not None:
            q = "good"
            if channel == "LEVEL" and abs(t - SPIKE_AT) < 1:
                v = SPIKE
            if abs(t - CORRUPT_AT) < 1:
                v, q = (CORRUPT if channel == "LEVEL" else 0.0), "bad"
            out.append((t, v, q))
        t += 10
    return out


class Fine(FakeGold):
    """A source that holds every reading (an export, a snapshot): its buckets are means."""

    def read(self, feed, channel, start, end, step):  # noqa: ANN001
        return ks.bucket(_raw(channel, start, end), start.timestamp(), end.timestamp(), step)


class Door:
    """A node's data door: buckets by ``fn`` the way the served series does.

    A mean averages every row, a ``bad`` one included (the served mean does); a max or min
    leaves the ``bad`` rows out (the served extremum does).
    """

    def read(self, site, chans, start, end, bucket, fn="mean", chunk=None, quality=None,
             uncertainty=None):  # noqa: ANN001
        out = {}
        for c in chans:
            rows = _raw(c.channel, start, end)
            pts, grades = [], {}
            a = start.timestamp()
            buckets: dict[int, list[ks.Reading]] = {}
            for r in rows:
                buckets.setdefault(int((r[0] - a) // bucket), []).append(r)
            for k in sorted(buckets):
                got = buckets[k] if fn == "mean" else [r for r in buckets[k] if r[2] != "bad"]
                vals = [v for _, v, _ in got if v is not None]
                at = datetime.fromtimestamp(a + k * bucket, UTC)
                v = (sum(vals) / len(vals)) if fn == "mean" and vals else (
                    (max(vals) if fn == "max" else min(vals)) if vals else None)
                pts.append((at, v))
                grades[at] = "bad" if any(q == "bad" for _, _, q in got) else "good"
            out[(c.feed, c.channel)] = pts
            if quality is not None:
                quality[(c.feed, c.channel)] = grades
        return out

    def readable(self, site):  # noqa: ANN001
        from axiom.extensions.builtins.scidisplay.node_figure_source import Channel

        return [Channel(site=site, feed="loop", channel="LEVEL", unit="percent", rows=0, first=None, last=None)]


@pytest.fixture(params=["fine", "door"])
def node(request, tmp_path, monkeypatch):
    rg.clear_cache()
    pm.clear_cache()
    templates = tmp_path / "extensions" / "loops" / "charts" / "templates"
    templates.mkdir(parents=True)
    (templates / "loop-day.toml").write_text(TEMPLATE)
    (tmp_path / "site.toml").write_text(SITE)
    monkeypatch.setattr(rg, "template_dirs", lambda: [tmp_path / "extensions"])
    source = Fine() if request.param == "fine" else ks.DoorSource(figure_source=Door(), site="site-a")
    monkeypatch.setattr(rg, "open_source", lambda spec, site_id, *, base=None: source)
    monkeypatch.setattr(rg, "_now", lambda: NOW)
    state = tmp_path / "state"
    rg.register(rg.RoleGroupConfig.load(tmp_path / "site.toml"), state)
    yield state
    rg.clear_cache()
    pm.clear_cache()


def _data(state, chart: str) -> dict:
    return rg.resolve_data({"site": "site-a", "template": "loop-day", "chart": chart,
                            "day": DAY.isoformat()}, state_dir=state)


def test_the_facts_peak_is_the_highest_reading_and_its_minute(node) -> None:
    got = pm.match("Show the level on 10 September", pm.index(node, principal="@pat"),
                   now=datetime(2026, 9, 11, 18, tzinfo=UTC))
    facts = pm.facts(got, node)
    row = facts.rows[0]
    assert (row["max"], row["max_at"]) == (SPIKE, "09:15")
    assert "140% at 09:15" in facts.sentence
    # The drawing is still the means: the spike's minute is drawn lower than the spike.
    drawn = _data(node, "level")["series"][0]
    at = next(i for i, x in enumerate(drawn["x"]) if "T09:15:00" in x)
    assert drawn["y"][at] < SPIKE


def test_the_peak_recipe_is_the_highest_good_reading(node) -> None:
    (series,) = _data(node, "peak")["series"]
    assert series["y"] == [SPIKE]
    assert series["name"].endswith("at 09:15")


def test_positions_at_the_peak_are_read_at_the_real_peaks_minute(node) -> None:
    data = _data(node, "at-peak")
    assert data["notes"][0] == "read at 09:15, the peak"
    # The positions follow the level (300 + 2 x level): at 09:15 the level held near 100.
    assert all(v is not None and v > 450 for v in data["series"][0]["y"])
