# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``data.stats``: statistics over a window of readings, the same on every surface.

A person asked for the mean and standard deviation of a channel over two minutes of a feed that
stores one reading a minute. The answer was a standard deviation from two readings, with no
warning, of readings it called "one-minute means" although the feed stores the reading taken at
one moment of each minute. Rolling windows over a faster feed had no tool at all.

Each test is one acceptance row (WS-1 to WS-10, WS-12; WS-11 is in the chat tests).
"""

from __future__ import annotations

import json
import logging
import math
from datetime import UTC, datetime, timedelta

import pytest

from axiom.extensions.builtins.data_platform import read_target as rt
from axiom.extensions.builtins.data_platform.skills import gold
from axiom.infra.skills import SkillContext, SkillRegistry

from .fake_node import SITE, FakeNode

T0 = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
FEED = "loop.main"
SLOW = "loop.minute"


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    """The readings the node holds, answered the way ``gold_query.window_readings`` answers."""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.terms: list[dict] = []
        self.queries: list[dict] = []

    def add(self, channel, fn, *, feed=FEED, unit="degC", seconds=600, every=1.0, derivation="raw",
            u=None, start=T0, terms=()):
        n = int(seconds / every)
        for i in range(n):
            ts = start + timedelta(seconds=i * every)
            self.rows.append({"feed": feed, "channel": channel, "unit": unit, "derivation": derivation,
                              "ts": ts, "value": float(fn(i * every)), "uncertainty": u,
                              "quality": None, "key": f"{feed}:{channel}:{i}"})
            for symbol, coefficient, independent in terms:
                self.terms.append({"key": f"{feed}:{channel}:{i}", "symbol": symbol,
                                   "coefficient": coefficient, "independent": independent})

    def read(self, params, ctx, query):
        self.queries.append(dict(query))
        start, end = query["start"], query["end"]
        rows = [r for r in self.rows if r["feed"] in query["feeds"] and r["channel"] in query["channels"]
                and start <= r["ts"] < end]
        keys = {r["key"] for r in rows}
        return {"readings": rows, "terms": [t for t in self.terms if t["key"] in keys],
                "source": "gold.signals", "method": "readings in the span"}


@pytest.fixture
def ctx(tmp_path):
    return SkillContext(registry=SkillRegistry(), state_dir=tmp_path,
                        logger=logging.getLogger("test"), surface="cli")


@pytest.fixture
def node(monkeypatch, tmp_path):
    """A node whose catalogue is the fake's and whose readings are the store's."""
    from axiom.extensions.builtins.data_platform.skills import stats

    fake = FakeNode()
    for ch in ("T1", "T2", "T3", "T4"):
        fake.add(SITE, FEED, ch, "degC", "fluid_temperature", T0, 1, step_min=1)
    fake.add(SITE, FEED, "P1", "kPa", "line_pressure", T0, 1, step_min=1)
    fake.add(SITE, SLOW, "M1", "degC", "minute_reading", T0, 1, step_min=1)
    store = Store()
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(gold, "_GUARD", None)
    monkeypatch.setattr(rt, "ask", fake.ask)
    monkeypatch.setattr(
        rt, "resolve_read_target",
        lambda: rt.ReadTarget("binding", site=SITE, face_url="https://node.example"))
    monkeypatch.setattr(rt, "current_binding", lambda: (SITE, "https://node.example"))
    # The verb itself is answered here, as on a node that holds the medallion.
    monkeypatch.setattr(stats, "_forwarded", lambda params: None)
    monkeypatch.setattr(stats, "_read", store.read)
    return store


def _run(params, ctx):
    from axiom.extensions.builtins.data_platform.skills import stats

    return stats.run(params, ctx)


def _ok(result):
    assert result.ok, result.errors
    return result.value


SPAN = {"start": _iso(T0), "end": _iso(T0 + timedelta(minutes=10))}


# --------------------------------------------------------------------------- WS-1


def test_ws_1_one_skill_on_the_cli_the_agent_tool_mcp_and_the_menu(node, ctx):
    """WS-1: one read skill, registered for the terminal, the model, MCP and the "/" menu."""
    from axiom.extensions.builtins.data_platform import skills
    from axiom.extensions.builtins.data_platform.commands import cli
    from axiom.infra.command_menu import menu_problems

    reg = SkillRegistry()
    skills.bind(reg)
    spec = reg.spec("data.stats")
    assert spec is not None
    assert {"cli", "mcp", "agent_tool"} <= set(spec.surfaces)
    assert spec.side_effects is False and spec.effective_risk == "read" and spec.cost_class == "series"
    assert spec.menu and spec.menu["label"] and "\n" not in spec.menu["label"]
    example = spec.menu["example"]["params"]
    assert example["target"].startswith("<") and example["window"] and example["step"]
    assert menu_problems(spec.menu, spec.inputs) == []
    assert "data.stats" in rt.FOLLOWS_THE_BINDING and callable(gold.stats)

    args = cli._parser().parse_args(
        ["stats", "T1", "--start", SPAN["start"], "--end", SPAN["end"], "--window", "60s", "--step", "10s"])
    assert (args.verb, args.target, args.window, args.step) == ("stats", "T1", "60s", "10s")

    # One function answers all four, so the envelope is one envelope.
    node.add("T1", lambda t: 20.0 + 0.5 * t)
    params = {"target": "T1", **SPAN}
    direct = _ok(_run(params, ctx))
    assert _ok(gold.stats(params, ctx)) == direct
    assert set(direct) >= {"data", "summary", "text", "spec", "provenance", "uncertainty"}


# --------------------------------------------------------------------------- WS-2


def test_ws_2_statistics_of_one_window_read_from_gold(node, ctx):
    """WS-2: n, mean, sample standard deviation and variance, min, max, first and last, and the slope."""
    node.add("T1", lambda t: 20.0 + 0.5 * t, seconds=60)
    value = _ok(_run({"target": "T1", "start": _iso(T0), "end": _iso(T0 + timedelta(seconds=60))}, ctx))
    data = value["data"]
    ch = data["channels"][0]
    s = ch["stats"]
    values = [20.0 + 0.5 * i for i in range(60)]
    mean = sum(values) / 60
    var = sum((v - mean) ** 2 for v in values) / 59
    assert s["n"] == 60 and s["mean"] == pytest.approx(mean)
    assert s["variance"] == pytest.approx(var) and s["std"] == pytest.approx(math.sqrt(var))
    assert (s["min"], s["max"]) == (20.0, 49.5)
    assert s["first_ts"] == _iso(T0) and s["last_ts"] == _iso(T0 + timedelta(seconds=59))
    assert s["slope"]["value"] == pytest.approx(0.5) and s["slope"]["unit"] == "degC/s"
    assert s["slope"]["stderr"] == pytest.approx(0.0, abs=1e-9)
    assert data["spread"] == "sample" and data["span"] == {"start": _iso(T0), "end": _iso(T0 + timedelta(seconds=60))}
    assert value["provenance"]["source"] == "gold.signals" and value["provenance"]["tier"] == "gold"

    population = _ok(_run({"target": "T1", "start": _iso(T0), "end": _iso(T0 + timedelta(seconds=60)),
                           "population": True}, ctx))["data"]
    assert population["spread"] == "population"
    assert population["channels"][0]["stats"]["variance"] == pytest.approx(var * 59 / 60)


# --------------------------------------------------------------------------- WS-3


def test_ws_3_rolling_windows_are_bounded_and_never_cut_short(node, ctx):
    """WS-3: one row per window; over a declared bound the call is refused with the bound."""
    from axiom.extensions.builtins.data_platform import window_stats as ws

    node.add("T1", lambda t: 20.0 + 0.01 * t)
    data = _ok(_run({"target": "T1", **SPAN, "window": "60s", "step": "10s"}, ctx))["data"]
    assert len(data["windows"]) == 55
    first, last = data["windows"][0], data["windows"][-1]
    assert first["start"] == _iso(T0) and first["end"] == _iso(T0 + timedelta(seconds=60))
    assert last["end"] == SPAN["end"]
    assert first["channels"]["T1"]["n"] == 60
    assert first["channels"]["T1"]["slope"]["value"] == pytest.approx(0.01)
    assert data["bounds"] == {"max_windows": ws.MAX_WINDOWS, "max_readings": ws.MAX_READINGS,
                              "readings_read": 600}

    many = _run({"target": "T1", "start": _iso(T0), "end": _iso(T0 + timedelta(days=2)),
                 "window": "60s", "step": "10s"}, ctx)
    assert not many.ok and node.queries[-1]["start"] == T0 and len(node.queries) == 1  # refused before reading
    assert f"{ws.MAX_WINDOWS:,}" in many.errors[0] and "--step" in many.errors[0]

    node.rows.clear()
    node.add("T1", lambda t: 1.0, seconds=600, every=0.002)
    assert len(node.rows) > ws.MAX_READINGS
    flood = _run({"target": "T1", **SPAN}, ctx)
    assert not flood.ok
    assert f"{ws.MAX_READINGS:,}" in flood.errors[0] and "narrow" in flood.errors[0]


# --------------------------------------------------------------------------- WS-4


def test_ws_4_channels_of_one_role_are_compared_in_each_window(node, ctx):
    """WS-4: each channel's statistics, the mean across them, and their spread around it."""
    for i, ch in enumerate(("T1", "T2", "T3", "T4")):
        node.add(ch, lambda t, k=i: 20.0 + k)  # 20, 21, 22, 23
    data = _ok(_run({"target": "fluid_temperature", **SPAN, "window": "5m"}, ctx))["data"]
    assert data["kind"] == "role" and [c["channel"] for c in data["channels"]] == ["T1", "T2", "T3", "T4"]
    across = data["across"]
    assert across["channels"] == 4 and across["mean"] == pytest.approx(21.5)
    assert across["max_deviation"] == pytest.approx(1.5)
    assert across["std"] == pytest.approx(math.sqrt(sum((v - 21.5) ** 2 for v in (20, 21, 22, 23)) / 3))
    assert len(data["windows"]) == 2
    for w in data["windows"]:
        assert set(w["channels"]) == {"T1", "T2", "T3", "T4"}
        assert w["across"]["mean"] == pytest.approx(21.5) and w["across"]["max_deviation"] == pytest.approx(1.5)


# --------------------------------------------------------------------------- WS-5


def test_ws_5_windows_are_ranked_by_a_rule_the_caller_passes(node, ctx):
    """WS-5: the best windows with why each passed, and the longer span adjacent ones make."""
    # Rising for five minutes, then steady at 50 for five minutes.
    for i, ch in enumerate(("T1", "T2", "T3", "T4")):
        node.add(ch, lambda t, k=i: (20.0 + 0.1 * t if t < 300 else 50.0) + 0.1 * k)
    rule = {"target": 50.15, "tolerance": 0.5, "max_abs_slope": 0.001, "max_spread": 0.2, "min_n": 50}
    data = _ok(_run({"target": "fluid_temperature", **SPAN, "window": "60s", "step": "30s",
                     "rank": rule}, ctx))["data"]
    ranking = data["ranking"]
    assert ranking["rule"]["target"] == 50.15 and ranking["windows"] == 19
    best = ranking["best"]
    assert best and all(b["start"] >= _iso(T0 + timedelta(seconds=300)) for b in best)
    assert {r["rule"] for r in best[0]["reasons"]} == {"target", "max_abs_slope", "max_spread", "min_n"}
    assert all(r["passed"] and "limit" in r and "value" in r for r in best[0]["reasons"])
    merged = ranking["merged"][0]
    assert merged["start"] == _iso(T0 + timedelta(seconds=300)) and merged["end"] == SPAN["end"]
    assert merged["windows"] == ranking["qualified"] == 9
    assert merged["channels"]["T1"]["n"] == 300 and merged["across"]["mean"] == pytest.approx(50.15)

    # A rule is data, and an unknown key is not guessed at.
    bad = _run({"target": "T1", **SPAN, "window": "60s", "rank": {"steady": True}}, ctx)
    assert not bad.ok and "steady" in bad.errors[0]
    # As the terminal passes it: JSON text.
    as_text = _ok(_run({"target": "T1", **SPAN, "window": "60s", "rank": json.dumps({"min_n": 10})}, ctx))
    assert as_text["data"]["ranking"]["rule"] == {"min_n": 10}


# --------------------------------------------------------------------------- WS-6


def test_ws_6_two_readings_never_make_a_standard_deviation(node, ctx):
    """WS-6: below the minimum the spread and the slope are withheld, with the reason and the n."""
    node.add("M1", lambda t: 100.0 + t, feed=SLOW, seconds=600, every=60.0, derivation="peak-row-per-minute")
    value = _ok(_run({"target": "M1", "start": _iso(T0), "end": _iso(T0 + timedelta(minutes=2))}, ctx))
    s = value["data"]["channels"][0]["stats"]
    assert s["n"] == 2 and s["mean"] == pytest.approx(130.0)
    assert s["std"] is None and s["variance"] is None and s["slope"] is None
    assert {w["statistic"] for w in s["withheld"]} == {"std", "variance", "slope"}
    assert all(w == {"statistic": w["statistic"], "reason": "too_few_readings", "n": 2, "minimum": 5}
               for w in s["withheld"])
    assert value["data"]["min_readings"] == 5
    assert value["data"]["channels"][0]["cadence"]["seconds_per_reading"] == pytest.approx(60.0)
    said = " ".join(value["summary"])
    assert "2 readings" in said and "fewer than 5" in said and "withheld" in said
    assert "too few readings" in value["text"]

    asked = _ok(_run({"target": "M1", **SPAN, "min_readings": 10}, ctx))["data"]
    assert asked["channels"][0]["stats"]["std"] is not None
    refused = _run({"target": "M1", **SPAN, "min_readings": 2}, ctx)
    assert not refused.ok and "at least 3" in refused.errors[0]


# --------------------------------------------------------------------------- WS-7


def test_ws_7_every_result_says_what_a_reading_is(node, ctx):
    """WS-7: the feed, its declared derivation and its stored cadence, in plain words, never invented."""
    node.add("M1", lambda t: 100.0, feed=SLOW, every=60.0, derivation="peak-row-per-minute")
    node.add("T1", lambda t: 20.0, every=0.1, derivation=None, seconds=60)
    value = _ok(_run({"target": "M1", **SPAN}, ctx))
    ch = value["data"]["channels"][0]
    assert (ch["feed"], ch["derivation"]) == (SLOW, "peak-row-per-minute")
    assert ch["cadence"] == {"seconds_per_reading": pytest.approx(60.0),
                             "readings_per_second": pytest.approx(1 / 60),
                             "basis": "measured from this span"}
    line = value["data"]["what_a_reading_is"][0]
    assert line == ("loop.minute: one stored reading every 60 s (measured from this span); each is what "
                    "the feed declares as \"peak-row-per-minute\", which is not stated to be a mean.")
    assert line in value["text"] and line in value["summary"]

    fast = _ok(_run({"target": "T1", "start": _iso(T0), "end": _iso(T0 + timedelta(seconds=60))}, ctx))
    said = fast["data"]["what_a_reading_is"][0]
    assert "10 stored readings a second" in said and "declares no derivation" in said
    assert fast["data"]["channels"][0]["derivation"] is None


def test_ws_7_a_bucketed_mean_of_a_feed_that_is_not_a_mean_says_both(monkeypatch, tmp_path, ctx):
    """WS-7: ``data.show`` says what the stored readings are beside what the bucket did to them."""
    from axiom.extensions.builtins.data_platform import friendly_text
    from axiom.extensions.builtins.data_platform.skills import friendly

    fake = FakeNode()
    fake.add(SITE, SLOW, "M1", "degC", "minute_reading", T0.replace(hour=0), 24, step_min=1)
    fake.derivation[(SITE, SLOW)] = "peak-row-per-minute"
    monkeypatch.setattr(gold, "_GUARD", None)
    monkeypatch.setattr(rt, "ask", fake.ask)
    monkeypatch.setattr(
        rt, "resolve_read_target",
        lambda: rt.ReadTarget("binding", site=SITE, face_url="https://node.example"))
    monkeypatch.setattr(rt, "current_binding", lambda: (SITE, "https://node.example"))

    value = _ok(friendly.show({"target": "M1", "day": "2026-03-10", "every": "5m"}, ctx))
    stored = value["data"]["stored"]
    assert stored["derivation"] == {"peak-row-per-minute": 1440}
    assert stored["seconds_per_reading"] == pytest.approx(60.0) and stored["basis"] == "measured from this window"
    line = value["data"]["what_a_reading_is"]
    assert line == ("Each point is the mean of the stored readings in its 5 minutes. The feed stores one "
                    "reading every 60 s (measured from this window); each is what the feed declares as "
                    "\"peak-row-per-minute\", which is not stated to be a mean.")
    assert line in friendly_text.render("show", value, "axi")

    one = _ok(friendly.show({"target": "M1", "day": "2026-03-10", "every": "1m"}, ctx))
    assert one["data"]["what_a_reading_is"].startswith(
        "Each point is one stored reading: a 1 minute bucket holds no more than one, so no mean was taken.")


# --------------------------------------------------------------------------- WS-8


def test_ws_8_the_means_uncertainty_respects_shared_sources(node, ctx):
    """WS-8: a shared source does not average away; nothing declared is ``claimable: false``."""
    shared = (("example:bath-a:offset", 0.5, False), ("example:t1:repeatability", 0.2, True))
    node.add("T1", lambda t: 20.0 + (t % 2), seconds=100, terms=shared)
    node.add("T2", lambda t: 20.0 + (t % 2), seconds=100, u=0.3)
    node.add("T3", lambda t: 20.0 + (t % 2), seconds=100)
    span = {"start": _iso(T0), "end": _iso(T0 + timedelta(seconds=100))}

    exact = _ok(_run({"target": "T1", **span}, ctx))
    bound = exact["data"]["channels"][0]["stats"]["uncertainty"]
    assert bound["claimable"] and bound["structured"] and bound["premise"] == "exact"
    # 0.5 shared stays 0.5; 0.2 per reading shrinks by the root of 100.
    assert bound["low"] == bound["high"] == pytest.approx(math.hypot(0.5, 0.2 / 10))
    assert exact["uncertainty"] == bound

    ranged = _ok(_run({"target": "T2", **span}, ctx))["data"]["channels"][0]["stats"]["uncertainty"]
    assert ranged["claimable"] and not ranged["structured"]
    assert ranged["low"] == pytest.approx(0.03) and ranged["high"] == pytest.approx(0.3)
    assert "correlated" in ranged["premise"]

    silent = _ok(_run({"target": "T3", **span}, ctx))
    none = silent["data"]["channels"][0]["stats"]["uncertainty"]
    assert none["claimable"] is False and none["low"] is None and none["unquantified"] == 100
    assert silent["data"]["channels"][0]["stats"]["std"] == pytest.approx(0.5025, abs=1e-3)
    assert silent["data"]["scatter"] == ("std and variance are the scatter of the readings, "
                                         "not the uncertainty of the mean")
    assert "not reported" in silent["text"]


# --------------------------------------------------------------------------- WS-9


def test_ws_9_a_wrong_name_is_corrected_in_one_step(node, ctx, tmp_path):
    """WS-9: candidates with their units and feeds; an alias the site declares resolves."""
    from axiom.extensions.builtins.data_platform import role_aliases

    node.add("T1", lambda t: 20.0)
    for ch in ("T2", "T3", "T4"):
        node.add(ch, lambda t: 21.0)
    wrong = _run({"target": "temperature", **SPAN}, ctx)
    assert not wrong.ok
    assert wrong.errors == [f"no role or channel 'temperature' at {SITE}; did you mean fluid_temperature?"]
    meant = wrong.value["did_you_mean"]
    assert meant["asked"] == "temperature"
    assert meant["candidates"] == [{"name": "fluid_temperature", "kind": "role", "units": ["degC"],
                                    "feeds": [FEED], "channels": ["T1", "T2", "T3", "T4"],
                                    "call": {"target": "fluid_temperature"}}]
    assert wrong.unmet[0]["id"] == "name.unknown" and wrong.unmet[0]["hints"] == meant["candidates"]
    assert not node.queries  # nothing was read

    path = role_aliases.declaration_path(SITE, None)
    assert path == tmp_path / "role-aliases" / f"{SITE}.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"aliases": {"temperature": "fluid_temperature", "Loop Pressure": "P1"}}))
    data = _ok(_run({"target": "temperature", **SPAN}, ctx))["data"]
    assert data["target"] == "fluid_temperature" and data["kind"] == "role"
    assert data["resolved"] == {"asked": "temperature", "as": "fluid_temperature",
                                "by": "an alias this site declares"}
    node.add("P1", lambda t: 100.0, unit="kPa")
    assert _ok(_run({"target": "loop pressure", **SPAN}, ctx))["data"]["target"] == "P1"


# --------------------------------------------------------------------------- WS-10


class _Cursor:
    """Records what was executed; describes ``gold.signals`` and returns no rows."""

    COLUMNS = ["site", "feed", "channel", "unit", "ts", "value", "uncertainty", "derivation",
               "quality", "row_hash", "access_tier", "basis"]

    def __init__(self):
        self.executed: list[tuple[str, list]] = []
        self._rows: list = []

    def execute(self, sql, params=None):
        self.executed.append((" ".join(str(sql).split()), list(params or [])))
        if "information_schema.columns" in sql:
            wanted = (params or [None, None])[1]
            self._rows = [(c, "text") for c in self.COLUMNS] if wanted == "signals" else []
        else:
            self._rows = []

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


def test_ws_10_the_read_names_site_feed_channel_and_a_bounded_window(node, ctx):
    """WS-10: the generated query carries the index's columns, or the call is refused before it runs."""
    from axiom.extensions.builtins.data_platform import gold_query as gq
    from axiom.infra.site_authority import ReadScope

    cur = _Cursor()
    start, end = T0, T0 + timedelta(minutes=10)
    # A site no other test has given a second name: a renamed site is read under each of its ids.
    one_site = "ws-10-loop"
    gq.window_readings(cur, feeds=[FEED], channels=["T1", "T2"], start=start, end=end, limit=1000,
                       site_scope=ReadScope(asked=one_site))
    sql, params = next((s, p) for s, p in cur.executed if 'FROM "gold"."signals"' in s)
    where = sql.split(" WHERE ", 1)[1]
    for piece in ('"site" = %s', '"feed" IN (%s)', '"channel" IN (%s, %s)', '"ts" >= %s', '"ts" < %s'):
        assert piece in where, (piece, where)
    assert sql.endswith('ORDER BY "ts" LIMIT %s') and params[-1] == 1001
    assert one_site in params and FEED in params and start in params and end in params
    assert "silver" not in sql

    for missing in ({"feeds": []}, {"channels": []}, {"start": None}, {"end": None}, {"site_scope": None},
                    {"site_scope": ReadScope(asked="*")}):
        cur = _Cursor()
        kwargs = {"feeds": [FEED], "channels": ["T1"], "start": start, "end": end, "limit": 10,
                  "site_scope": ReadScope(asked=one_site), **missing}
        with pytest.raises(gq.GoldQueryError, match="refused: .*index"):
            gq.window_readings(cur, **kwargs)
        assert cur.executed == []  # refused before anything ran

    # The skill refuses the same way, in words a caller can act on, and reads nothing.
    no_span = _run({"target": "T1"}, ctx)
    assert not no_span.ok and "start and end" in no_span.errors[0] and not node.queries
    half = _run({"target": "T1", "start": SPAN["start"]}, ctx)
    assert not half.ok and "start and end" in half.errors[0]
    node.add("T1", lambda t: 1.0)
    _ok(_run({"target": "T1", **SPAN}, ctx))
    assert node.queries[-1]["feeds"] == [FEED] and node.queries[-1]["channels"] == ["T1"]
    assert node.queries[-1]["site"] == SITE


# --------------------------------------------------------------------------- WS-12


def test_ws_12_the_same_table_and_lines_reach_every_surface(node, ctx):
    """WS-12: one table (the shared table spec) and the same plain lines on the terminal and in chat."""
    from axiom.extensions.builtins.chat.providers.base import table_view_text
    from axiom.extensions.builtins.data_platform import friendly_text

    for i, ch in enumerate(("T1", "T2", "T3", "T4")):
        node.add(ch, lambda t, k=i: 20.0 + k + 0.001 * t)
    value = _ok(_run({"target": "fluid_temperature", **SPAN}, ctx))
    assert value["spec"]["kind"] == "rows" and value["spec"]["schema_version"]
    labels = [c["label"] for c in value["spec"]["columns"]]
    assert labels == ["Channel", "Readings", "Mean", "Uncertainty of the mean", "Scatter (std)", "Min", "Max",
                      "Rate of change"]
    assert table_view_text(value) == value["text"]  # chat shows what the terminal prints
    assert friendly_text.render("stats", value, "axi").startswith(value["text"])
    assert "Across the 4 channels" in value["text"]

    # Empty: said, with the last reading's time, never a table of blanks.
    empty = _run({"target": "T1", "start": "2026-04-01T00:00:00Z", "end": "2026-04-01T00:10:00Z"}, ctx)
    assert not empty.ok
    assert empty.errors[0].startswith(f"no readings at {SITE} for T1 between 2026-04-01T00:00:00Z and")

    rolling = _ok(_run({"target": "fluid_temperature", **SPAN, "window": "60s", "step": "10s"}, ctx))
    assert [c["label"] for c in rolling["spec"]["columns"]][:3] == ["Window starts", "Readings (fewest)", "Mean across"]
    assert "55 windows" in " ".join(rolling["summary"])
