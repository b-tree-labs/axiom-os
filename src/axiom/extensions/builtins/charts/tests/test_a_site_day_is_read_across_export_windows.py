# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A site's day is read from every export window it overlaps, and a day the export only partly
holds says so.

A gold export is kept in windows of whatever stretch was exported, here one UTC day each. A
site five hours behind UTC has its evening in the next window. A read takes both, with no
reading twice at the seam; the day list is of the site's days; and a day whose evening was
never exported is ``partial``, with the stretch the export holds of it, so a line that stops
at 19:00 is not read as the plant having stopped. Temp-dir fixtures only.
"""

from __future__ import annotations

import json
import textwrap
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from axiom.extensions.builtins.charts import kinds_sources as ks
from axiom.extensions.builtins.charts import role_groups as rg

pa = pytest.importorskip("pyarrow")  # an optional dependency: the smoke job installs without it
pq = pytest.importorskip("pyarrow.parquet")

NOW = datetime(2026, 12, 1, tzinfo=UTC)
TZ = "America/Bogota"  # UTC-5 all year: a zone with no clock change
TEMPLATE = textwrap.dedent(
    """
    [template]
    id = "plant-day"
    name = "Plant day"

    [template.active_day]
    role = "level"
    above = 50

    [[chart]]
    id = "level"
    title = "Level"
    roles = ["level"]
    """
)


def _window(root, day: date, *, step: int = 60, overlap_s: int = 0, value=None) -> None:  # noqa: ANN001
    """One UTC day of ``plant:LEVEL``, a reading each *step* seconds: the hour of the UTC day
    as its value, or ``value(t)``. ``overlap_s`` repeats the first readings of the next day."""
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    stamps = [start + timedelta(seconds=k) for k in range(0, 86400 + overlap_s, step)]
    folder = root / f"site-a_{day.isoformat()}"
    folder.mkdir(parents=True)
    table = pa.table({
        "channel": ["LEVEL"] * len(stamps),
        "ts": pa.array(stamps, type=pa.timestamp("us", tz="UTC")),
        "value": [float(value(t.timestamp()) if value else t.hour) for t in stamps],
        "unit": ["percent"] * len(stamps),
        "quality": ["good"] * len(stamps),
    })
    pq.write_table(table, folder / "measured.parquet")
    (folder / "window.json").write_text(json.dumps({
        "source": "site-a", "start": stamps[0].isoformat(), "end": stamps[-1].isoformat(),
        "files": {"measured": {"feed": "plant"}}, "channels": {"measured": {"LEVEL": "percent"}}}))


def _site(tmp_path, monkeypatch, zone: str = TZ) -> rg.RoleGroupConfig:  # noqa: ANN001
    rg.clear_cache()
    ext = tmp_path / "extensions" / "plants" / "charts" / "templates"
    ext.mkdir(parents=True, exist_ok=True)
    (ext / "plant-day.toml").write_text(TEMPLATE)
    monkeypatch.setattr(rg, "template_dirs", lambda: [tmp_path / "extensions"])
    monkeypatch.setattr(rg, "_now", lambda: NOW)
    (tmp_path / "site.toml").write_text(textwrap.dedent(
        f"""
        [role_group]
        template = "plant-day"
        site = "site-a"
        label = "Site A"
        timezone = "{zone}"
        days_back = 400

        [sources.day]
        export = "export"

        [roles]
        level = [ {{ ref = "plant:LEVEL", label = "Level" }} ]
        """))
    return rg.RoleGroupConfig.load(tmp_path / "site.toml")


@pytest.fixture(autouse=True)
def _clean():
    yield
    rg.clear_cache()


def _local(t: float, zone: str = TZ) -> str:
    return datetime.fromtimestamp(t, UTC).astimezone(ZoneInfo(zone)).strftime("%m-%d %H:%M")


def test_a_site_day_takes_its_evening_from_the_next_window(tmp_path) -> None:
    for d in (date(2026, 3, 10), date(2026, 3, 11)):
        _window(tmp_path / "export", d)
    src = ks.ExportSource(tmp_path / "export", "site-a")
    start, end = rg.day_window(date(2026, 3, 10), ZoneInfo(TZ))
    got = src.read("plant", "LEVEL", start, end, 60)
    # 00:00 to 24:00 on the site's clock: 05:00 UTC on the 10th to 05:00 UTC on the 11th.
    assert (_local(got[0][0]), _local(got[-1][0]), len(got)) == ("03-10 00:00", "03-10 23:59", 1440)
    # The evening is the next window's first five hours (its values are that UTC day's hours).
    assert [round(v) for _, v, _ in got[-300::60]] == [0, 1, 2, 3, 4]


def test_no_reading_is_twice_at_the_seam_and_a_bucket_across_it_is_one_point(tmp_path) -> None:
    # The first window runs ten minutes into the next day, which the next window also holds.
    _window(tmp_path / "export", date(2026, 3, 10), overlap_s=600)
    _window(tmp_path / "export", date(2026, 3, 11))
    src = ks.ExportSource(tmp_path / "export", "site-a")
    start, end = rg.day_window(date(2026, 3, 10), ZoneInfo(TZ))
    for step in (60, 420):  # 420 s does not divide the day: a bucket straddles UTC midnight
        times = [t for t, _, _ in src.read("plant", "LEVEL", start, end, step)]
        assert times == sorted(set(times)), f"step {step}: a moment is drawn twice"
    assert len(src.read("plant", "LEVEL", start, end, 60)) == 1440


def test_the_day_list_is_of_site_days_and_a_day_the_export_stops_in_is_partial(tmp_path, monkeypatch) -> None:
    for d in (date(2026, 3, 10), date(2026, 3, 11)):
        _window(tmp_path / "export", d, value=lambda t: 100.0)
    cfg = _site(tmp_path, monkeypatch)
    days = {d["date"]: d for d in rg.available_days(cfg, rg._template_of(cfg))}
    assert list(days) == ["2026-03-09", "2026-03-10", "2026-03-11"]
    # The 10th is whole: both windows together hold it.
    assert "partial" not in days["2026-03-10"] and days["2026-03-10"]["rows"] == 144
    # The 11th's evening would be in a window for the 12th, which was never exported.
    last = days["2026-03-11"]
    assert last["partial"] is True
    assert last["covered"] == {"from": "2026-03-11T00:00:00-05:00", "to": "2026-03-11T18:59:00-05:00"}
    # The 9th has only its evening: the first window begins at 19:00 on the site's clock.
    assert days["2026-03-09"]["covered"] == {"from": "2026-03-09T19:00:00-05:00", "to": "2026-03-10T00:00:00-05:00"}
    # Active is judged on the site's day too, and the span stays inside what was read.
    assert last["active"] and last["span"]["to"] <= "2026-03-11T19:10:00-05:00"


def test_a_chart_of_a_partial_day_says_the_source_stops_there(tmp_path, monkeypatch) -> None:
    for d in (date(2026, 3, 10), date(2026, 3, 11)):
        _window(tmp_path / "export", d)
    cfg = _site(tmp_path, monkeypatch)

    def notes(day: str) -> list[str]:
        return rg.resolve_data({"site": "site-a", "template": "plant-day", "chart": "level", "day": day},
                               state_dir=tmp_path, config=cfg)["notes"]

    assert any("holds 00:00 to 18:59 of this day" in n and "not exported" in n for n in notes("2026-03-11"))
    assert not any("not exported" in n for n in notes("2026-03-10"))


def test_a_day_the_clocks_change_on_is_read_whole(tmp_path, monkeypatch) -> None:
    # 2026-03-08 in America/Chicago is 23 hours long: 06:00 UTC to 05:00 UTC the next day.
    for d in (date(2026, 3, 8), date(2026, 3, 9)):
        _window(tmp_path / "export", d, value=lambda t: 100.0)
    cfg = _site(tmp_path, monkeypatch, "America/Chicago")
    start, end = rg.day_window(date(2026, 3, 8), cfg.zone())
    got = rg._source(cfg).read("plant", "LEVEL", start, end, 60)
    assert len(got) == 23 * 60 and len({t for t, _, _ in got}) == len(got)
    assert (_local(got[0][0], "America/Chicago"), _local(got[-1][0], "America/Chicago")) == ("03-08 00:00", "03-08 23:59")
    days = {d["date"]: d for d in rg.available_days(cfg, rg._template_of(cfg))}
    assert "partial" not in days["2026-03-08"]
    # The 9th ends at 19:00 on the summer clock (UTC-5): the export's last window ends at 24:00 UTC.
    assert days["2026-03-09"]["covered"]["to"] == "2026-03-09T18:59:00-05:00"


def test_windows_that_disagree_on_a_unit_draw_one_series_in_one_unit(tmp_path, monkeypatch) -> None:
    # The older window states no unit and the newer one does; the newer also lists its time
    # column among its channels.
    for d in (date(2026, 3, 10), date(2026, 3, 11)):
        _window(tmp_path / "export", d)
    for day, unit, more in (("2026-03-10", "", {}), ("2026-03-11", "percent", {"timestamp": ""})):
        path = tmp_path / "export" / f"site-a_{day}" / "window.json"
        doc = json.loads(path.read_text())
        doc["channels"] = {"measured": {"LEVEL": unit, **more}}
        path.write_text(json.dumps(doc))
    src = ks.ExportSource(tmp_path / "export", "site-a")
    assert src.unit("plant", "LEVEL") == "percent"
    assert [(c["channel"], c["unit"]) for c in src.channels()] == [("LEVEL", "percent")]
    start, end = rg.day_window(date(2026, 3, 10), ZoneInfo(TZ))
    assert src.read("plant", "timestamp", start, end, 60) == []
    cfg = _site(tmp_path, monkeypatch)
    got = rg.resolve_data({"site": "site-a", "template": "plant-day", "chart": "level", "day": "2026-03-10"},
                          state_dir=tmp_path, config=cfg)
    # One series, across both windows, in the one unit.
    assert [(s["name"], s["unit"], len(s["x"])) for s in got["series"]] == [("Level", "percent", 1440)]
    # What the site's role map declares wins over what any window states.
    (tmp_path / "site.toml").write_text((tmp_path / "site.toml").read_text().replace(
        'label = "Level" }', 'label = "Level", unit = "pct" }'))
    rg.clear_cache()
    cfg = rg.RoleGroupConfig.load(tmp_path / "site.toml")
    got = rg.resolve_data({"site": "site-a", "template": "plant-day", "chart": "level", "day": "2026-03-10"},
                          state_dir=tmp_path, config=cfg)
    assert [s["unit"] for s in got["series"]] == ["pct"]


def test_a_group_opens_on_the_latest_whole_active_day_not_a_later_partial_one(tmp_path, monkeypatch) -> None:
    # Two windows, active throughout: the 10th is whole, the 11th stops at 19:00, the 9th is its evening only.
    for d in (date(2026, 3, 10), date(2026, 3, 11)):
        _window(tmp_path / "export", d, value=lambda t: 100.0)
    cfg = _site(tmp_path, monkeypatch)
    days = rg.available_days(cfg, rg._template_of(cfg))
    assert [(d["date"], bool(d.get("active")), bool(d.get("partial"))) for d in days] == [
        ("2026-03-09", True, True), ("2026-03-10", True, False), ("2026-03-11", True, True)]
    assert rg.default_day(days) == date(2026, 3, 10)
    assert rg.build_group(cfg)["default_day"] == "2026-03-10"
    # Every day is still listed for the picker, the partial ones marked.
    assert [d["date"] for d in rg.build_group(cfg)["days"]] == ["2026-03-09", "2026-03-10", "2026-03-11"]
    # No whole active day: a partial day held from its start is taken, never an evening-only one.
    evening, morning = days[0], days[2]
    assert rg.default_day([morning, {**evening, "date": "2026-03-12"}]) == date(2026, 3, 11)
    assert rg.default_day([{**days[1], "active": False}, morning]) == date(2026, 3, 11)
    # A whole day with readings and nothing active anywhere: the whole day.
    idle = [{**d, "active": False} for d in days]
    assert rg.default_day(idle) == date(2026, 3, 10)
