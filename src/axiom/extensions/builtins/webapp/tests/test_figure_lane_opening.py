# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The platform figure lane opens a chart where the readings were doing something, and says
which lines are models.

A site's own chart lane did both and the platform's did neither: given no window it opened on
the last 24 hours of the record, which is mostly quiet on a channel that is busy for three hours
a day, and every line was drawn as though it had been measured. These rows port that lane's
tests, so the site's copy can go.

Acceptance rows:

- FO-1: with no window asked for, the figure opens on when the channels were last doing
  something, and says it narrowed from the whole day.
- FO-2: a record with nothing standing out opens on the ordinary default.
- FO-3: ``last=activity:<day>`` opens on that day's activity.
- FO-4: a named day where nothing stood out stays on that day, and says so.
- FO-5: a named day the record never reached is that day, empty, and a 200: the note says
  there are no readings on it and where the nearest are, and nothing wider is read.
- FO-6: ``last=all`` is the whole record.
- FO-7: a channel whose record ended before the site's most recent day opens on the last
  stretch of its record, not a sliver of its final day, and says the site has readings since.
- FO-8: a channel current with the site still opens on its activity.
- FO-9: a day holding one reading still draws.
- FO-10: a malformed day opens the default rather than taking the page down, and names the
  form a day takes (the platform lane's rule for a stale link; the site lane refused).
- FO-11: two channels that never overlap open on a window holding both, and say so.
- FE-1: a series reports the data extent of its channels together inside the window asked
  for (the first and last reading of any of them), so a client can run exactly the span that
  has data; a quiet stretch at the end of the day falls outside the extent and stays in the
  window as a gap, never cut.
- FE-2: a figure's readout reports the same extent, in the shape the chart page reads
  (``readout.extent = {first, last}``), so Run frames to it without recomputing.
- FM-1: a model is drawn as a model: ``modelled`` names the line and ``models`` its producer.
- FM-2: a node whose readings carry no model column still draws, with no model named.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from axiom.extensions.builtins.scidisplay.node_figure_source import (  # noqa: E402
    DataDoor,
    NodeFigureSource,
    NodeReadError,
)

DAY = datetime(2026, 3, 10, tzinfo=UTC)          # the record's last day
LATEST = DAY + timedelta(hours=13)               # the record ends at 13:00 on it
FIRST = DAY - timedelta(days=9)


def _busy(t: datetime) -> float:
    """1000 from 08:00 to 11:00 on the last day, resting at 0 otherwise."""
    on = DAY + timedelta(hours=8) <= t <= DAY + timedelta(hours=11)
    return 1000.0 if on else 0.0


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _step(bucket: str) -> int:
    n, unit = re.match(r"(\d+)\s*([a-z]+)", bucket).groups()
    return int(n) * {"second": 1, "seconds": 1, "minute": 60, "minutes": 60, "hour": 3600,
                     "hours": 3600, "day": 86400, "days": 86400}[unit]


class Door(DataDoor):
    """A node whose channels are described per test: extent, readings and provenance."""

    def __init__(self, channels, *, model_column: bool = True) -> None:
        super().__init__(node_url="https://node.example", key=lambda: "k", rate=1000, burst=1000)
        # (feed, channel) -> dict(unit, first, last, value=fn(t), source_class, model_ref)
        self.channels = channels
        self.model_column = model_column
        self.calls: list[tuple[str, dict]] = []

    def _query_once(self, verb, params):  # noqa: ANN001
        self.calls.append((verb, json.loads(json.dumps(params))))
        if verb == "data.aggregate" and params["table"] == "signal_catalogue":
            col = params["column"]
            groups = []
            for (feed, ch), c in self.channels.items():
                rows = int((c["last"] - c["first"]).total_seconds() // 60) + 1
                value = {"rows": str(rows), "first_ts": _iso(c["first"]),
                         "last_ts": _iso(c["last"])}[col]
                groups.append({"site": "site-a", "feed": feed, "channel": ch,
                               "unit": c.get("unit", "W"), "value": value})
            return {"data": {"groups": groups}}
        if verb == "data.aggregate":
            assert params["table"] == "signals"
            if "model_ref" in params["group_by"] and not self.model_column:
                raise NodeReadError("data.aggregate: no column 'model_ref' on gold.signals")
            groups = []
            for (feed, ch), c in self._wanted(params).items():
                groups.append({"feed": feed, "channel": ch,
                               "source_class": c.get("source_class", "measured"),
                               "model_ref": c.get("model_ref") or None, "value": 10})
            return {"data": {"groups": groups}}
        assert verb == "data.series"
        w = params["window"]
        lo = datetime.fromisoformat(w["start"].replace("Z", "+00:00"))
        hi = datetime.fromisoformat(w["end"].replace("Z", "+00:00"))
        step = timedelta(seconds=_step(params["bucket"]))
        out = []
        for (feed, ch), c in self._wanted(params).items():
            pts, t = [], max(lo, c["first"])
            while t < hi and t <= c["last"]:
                reading = c["value"](t)
                if reading is not None:  # None: no reading at that moment
                    pts.append({"t": _iso(t), "value": 1.0 if params["fn"] == "count" else reading})
                t += step
            out.append({"key": {"feed": feed, "channel": ch}, "points": pts})
        return {"data": {"series": out}}

    def _wanted(self, params):
        names = re.findall(r"'([^']*)'", params["filter"].split("channel", 1)[1])
        feeds = re.findall(r"'([^']*)'", params["filter"].split("feed", 1)[1].split("channel", 1)[0])
        return {k: c for k, c in self.channels.items() if k[1] in names and k[0] in feeds}

    def series_windows(self):
        out = []
        for verb, p in self.calls:
            if verb == "data.series":
                w = p["window"]
                out.append((datetime.fromisoformat(w["start"].replace("Z", "+00:00")),
                            datetime.fromisoformat(w["end"].replace("Z", "+00:00"))))
        return out


def _channel(value=_busy, first=FIRST, last=LATEST, **kw):
    return {"first": first, "last": last, "value": value, **kw}


def _client(monkeypatch, tmp_path, channels, **door_kw):
    from axiom.extensions.builtins.scidisplay import figure_fixtures
    from axiom.extensions.builtins.webapp import bound_web
    from axiom.extensions.builtins.webapp.api import catalog

    door = Door(channels, **door_kw)
    source = NodeFigureSource(door, dates_cache_path=str(tmp_path / "days.json"))
    monkeypatch.setattr(bound_web, "forwarding", lambda: True)

    def forwarded(read, call, key=()):
        try:
            return {"value": call(source), "served": {}}
        except Exception as exc:
            said = bound_web.lane_refusal(exc)
            if said is None:
                raise
            raise fastapi.HTTPException(said.status, str(said)) from None

    monkeypatch.setattr(catalog, "_forwarded", forwarded)
    monkeypatch.setattr(figure_fixtures, "declared_patterns", lambda: [])
    app = fastapi.FastAPI()
    router = fastapi.APIRouter(prefix="/api/v1")
    catalog.register_catalog_routes(router)
    app.include_router(router)
    return TestClient(app), door


def _fig(client, **params):
    params.setdefault("channels", "loop:P")
    return client.get("/api/v1/sites/site-a/figure", params=params)


def _at(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


# FO-1
def test_a_figure_nobody_gave_a_window_opens_on_the_activity(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path, {("loop", "P"): _channel()})
    body = _fig(client).json()
    lo, hi = _at(body["window"]["from"]), _at(body["window"]["to"])
    assert lo.date() == DAY.date() and 7 <= lo.hour <= 8, body["window"]
    assert hi.hour == 11, body["window"]
    assert any("doing something" in n and "whole day" in n for n in body["notes"]), body["notes"]


# FO-2
def test_a_record_with_no_activity_gets_the_ordinary_default(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path, {("loop", "P"): _channel(value=lambda t: 42.0)})
    body = _fig(client).json()
    assert _at(body["window"]["to"]) == LATEST
    assert not any("doing something" in n for n in body["notes"]), body["notes"]


# FO-3
def test_a_named_day_opens_on_that_days_activity(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path, {("loop", "P"): _channel()})
    body = _fig(client, last=f"activity:{DAY.date().isoformat()}").json()
    lo, hi = _at(body["window"]["from"]), _at(body["window"]["to"])
    assert lo.date() == DAY.date() and 7 <= lo.hour <= 8 and hi.hour == 11, body["window"]


# FO-4
def test_a_named_day_with_nothing_happening_stays_on_that_day(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path, {("loop", "P"): _channel(value=lambda t: 42.0)})
    day = (DAY - timedelta(days=2)).date()
    body = _fig(client, last=f"activity:{day.isoformat()}").json()
    assert body["window"]["from"][:10] == day.isoformat()
    assert _at(body["window"]["to"]) - _at(body["window"]["from"]) == timedelta(days=1)
    assert any("whole day" in n and day.isoformat() in n for n in body["notes"]), body["notes"]


# FO-5
def test_a_day_the_record_never_reached_is_an_empty_day_not_a_refusal(monkeypatch, tmp_path):
    client, door = _client(monkeypatch, tmp_path, {("loop", "P"): _channel()})
    r = _fig(client, last="activity:2026-12-02")
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    assert body["window"]["from"][:10] == "2026-12-02"
    assert _at(body["window"]["to"]) - _at(body["window"]["from"]) == timedelta(days=1)
    notes = body["notes"]
    assert any("no readings on 2026-12-02" in n and LATEST.date().isoformat() in n for n in notes), notes
    assert not any("resting level" in n or "whole record" in n for n in notes), notes
    assert all(hi - lo <= timedelta(days=1) for lo, hi in door.series_windows()), door.series_windows()


# FO-6
def test_the_whole_record_is_asked_for_by_name(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path, {("loop", "P"): _channel(value=lambda t: 42.0)})
    body = _fig(client, last="all").json()
    assert _at(body["window"]["from"]) == _at(body["bounds"]["from"])
    assert _at(body["window"]["to"]) == _at(body["bounds"]["to"])


# FO-7
def test_a_channel_whose_record_ended_earlier_does_not_open_on_a_stale_sliver(monkeypatch, tmp_path):
    stale_last = DAY - timedelta(days=5) + timedelta(hours=13)

    def sliver(t):  # busy for seven minutes on its own last day
        start = stale_last.replace(hour=12, minute=50)
        return 1000.0 if start <= t <= start + timedelta(minutes=7) else 0.0

    client, _ = _client(monkeypatch, tmp_path, {
        ("model", "P"): _channel(value=sliver, last=stale_last),
        ("console", "P"): _channel(),
    })
    body = _fig(client, channels="model:P").json()
    lo, hi = _at(body["window"]["from"]), _at(body["window"]["to"])
    assert hi == stale_last and hi - lo >= timedelta(hours=1), (body["window"], body["notes"])
    assert any(stale_last.date().isoformat() in n and "most recent" in n for n in body["notes"]), body["notes"]


# FO-8
def test_a_channel_current_with_the_site_still_opens_on_its_activity(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path, {
        ("model", "P"): _channel(last=DAY - timedelta(days=5)),
        ("console", "P"): _channel(),
    })
    lo, hi = (_at(x) for x in _fig(client, channels="console:P").json()["window"].values())
    assert 7 <= lo.hour <= 8 and hi.hour == 11


# FO-9
def test_a_day_holding_one_reading_still_draws(monkeypatch, tmp_path):
    one = DAY + timedelta(hours=9)
    client, _ = _client(monkeypatch, tmp_path, {
        ("loop", "P"): _channel(value=lambda t: 42.0, first=one, last=one),
    })
    r = _fig(client, last=f"activity:{DAY.date().isoformat()}")
    assert r.status_code == 200, r.text[:300]
    assert r.json()["window"]["to"] > r.json()["window"]["from"]


# FO-10
def test_a_malformed_day_opens_the_default_and_names_the_form(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path, {("loop", "P"): _channel()})
    r = _fig(client, last="activity:2026-13-40")
    assert r.status_code == 200, r.text[:300]
    assert any("activity:YYYY-MM-DD" in n for n in r.json()["notes"]), r.json()["notes"]


# FO-11
def test_two_channels_that_never_overlap_open_on_a_window_holding_both(monkeypatch, tmp_path):
    early_last = FIRST + timedelta(days=2)
    client, _ = _client(monkeypatch, tmp_path, {
        ("a", "early"): _channel(value=lambda t: 42.0, last=early_last),
        ("b", "late"): _channel(value=lambda t: 7.0, first=DAY),
    })
    body = _fig(client, channels="a:early,b:late").json()
    assert _at(body["window"]["from"]) <= early_last and _at(body["window"]["to"]) >= DAY
    assert body["notes"], body


# FM-1
def test_a_model_is_drawn_as_a_model(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path, {
        ("shadow", "measured"): _channel(source_class="measured"),
        ("shadow", "predicted"): _channel(source_class="predicted", model_ref="corral:estimator-a"),
    })
    body = _fig(client, channels="shadow:measured,shadow:predicted").json()
    assert body["modelled"] == ["predicted"]
    assert body["models"] == ["corral:estimator-a"]


# FM-2
def test_a_node_without_a_model_column_still_draws(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path,
                        {("loop", "P"): _channel(source_class="predicted")}, model_column=False)
    r = _fig(client)
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    assert body["models"] == [] and body["modelled"] == ["P"]



# FE-1
def test_a_series_reports_the_data_extent_of_its_channels_together(monkeypatch, tmp_path):
    day = DAY - timedelta(days=2)
    client, _ = _client(monkeypatch, tmp_path, {
        # Neither records anything after 18:00; together they span 02:00 to 18:00.
        ("g", "early"): _channel(value=lambda t: 1.0 if 2 <= t.hour < 12 else None),
        ("g", "late"): _channel(value=lambda t: 2.0 if 6 <= t.hour < 18 else None),
    })
    t_from, t_to = _iso(day), _iso(day + timedelta(days=1))
    body = client.get("/api/v1/sites/site-a/series", params={
        "channels": "g:early,g:late", "bucket": "1h", "t_from": t_from, "t_to": t_to}).json()
    assert body["extent"] == {"first": _iso(day + timedelta(hours=2)),
                              "last": _iso(day + timedelta(hours=17))}, body.get("extent")
    # Nothing is cut: the quiet evening is still inside the window, drawn as a gap.
    stamps = sorted({p["ts"] for p in body["series"]})
    assert stamps[0] == _iso(day + timedelta(hours=2)) and stamps[-1] == _iso(day + timedelta(hours=17))
    assert not any(p["ts"] >= _iso(day + timedelta(hours=18)) for p in body["series"])


# FE-2
def test_a_figure_readout_reports_the_same_extent(monkeypatch, tmp_path):
    day = DAY - timedelta(days=2)
    client, _ = _client(monkeypatch, tmp_path, {
        ("g", "early"): _channel(value=lambda t: 1.0 if 2 <= t.hour < 12 else None),
        ("g", "late"): _channel(value=lambda t: 2.0 if 6 <= t.hour < 18 else None),
    })
    t_from, t_to = _iso(day), _iso(day + timedelta(days=1))
    params = {"channels": "g:early,g:late", "bucket": "1h", "t_from": t_from, "t_to": t_to}
    series = client.get("/api/v1/sites/site-a/series", params=params).json()
    figure = client.get("/api/v1/sites/site-a/figure", params=params).json()
    extent = figure["readout"]["extent"]
    assert set(extent) == {"first", "last"}
    first, last = (datetime.fromisoformat(extent[k].replace("Z", "+00:00")) for k in ("first", "last"))
    want_first = datetime.fromisoformat(series["extent"]["first"].replace("Z", "+00:00"))
    want_last = datetime.fromisoformat(series["extent"]["last"].replace("Z", "+00:00"))
    assert (first, last) == (want_first, want_last)
