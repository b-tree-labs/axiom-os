# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A day named in a question is the site's calendar day, in the site's zone.

"Plot the power on 9 November" was read as 00:00Z to 24:00Z, so for a site six hours behind
UTC the window began at 18:00 the evening before and ended at 18:00 on the day: a run that
began at 17:55 local time fell outside it, and the answer said nothing happened (chat trace
study 2026-12-04, item 4). The zone is the site's own configuration (``AXIOM_SITE_TZ``, the
``site.timezone`` setting, or a registered chart group's ``timezone``), and UTC only when
nothing says otherwise.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest

from axiom.extensions.builtins.data_platform import friendly as fr
from axiom.extensions.builtins.data_platform import read_target as rt
from axiom.extensions.builtins.data_platform.skills import friendly, gold
from axiom.infra.skills import SkillContext, SkillRegistry

from .fake_node import SITE, FakeNode

ZONE = "America/Chicago"  # six hours behind UTC in November, five in March


def test_a_day_is_the_zones_midnight_to_midnight():
    win = fr.resolve_window(day="2026-11-09", tz=ZONE)
    assert (win.start, win.end) == ("2026-11-09T06:00:00Z", "2026-11-10T06:00:00Z")
    assert win.label == f"2026-11-09 ({ZONE})"


def test_a_day_across_a_clock_change_is_its_real_length():
    win = fr.resolve_window(day="2026-11-01", tz=ZONE)  # clocks go back: a 25-hour day
    assert (win.start, win.end) == ("2026-11-01T05:00:00Z", "2026-11-02T06:00:00Z")


def test_yesterday_is_the_day_before_on_the_sites_clock():
    # 03:00Z on the 10th is still the evening of the 9th six hours west: yesterday is the 8th.
    win = fr.resolve_window(yesterday=True, tz=ZONE, now=datetime(2026, 11, 10, 3, 0, tzinfo=UTC))
    assert (win.start, win.end) == ("2026-11-08T06:00:00Z", "2026-11-09T06:00:00Z")


def test_negative_control_with_no_zone_a_day_is_still_utc():
    win = fr.resolve_window(day="2026-11-09")
    assert (win.start, win.end) == ("2026-11-09T00:00:00Z", "2026-11-10T00:00:00Z")


@pytest.fixture
def node(monkeypatch):
    fake = FakeNode.standard()
    monkeypatch.setattr(gold, "_GUARD", None)
    monkeypatch.setattr(rt, "ask", fake.ask)
    monkeypatch.setattr(
        rt, "resolve_read_target",
        lambda: rt.ReadTarget("binding", site=SITE, face_url="https://node.example"),
    )
    monkeypatch.setattr(rt, "current_binding", lambda: (SITE, "https://node.example"))
    return fake


@pytest.fixture
def ctx(tmp_path):
    return SkillContext(registry=SkillRegistry(), state_dir=tmp_path,
                        logger=logging.getLogger("test"), surface="cli")


def _ok(result):
    assert result.ok, result.errors
    return result.value["data"]


def test_show_reads_a_named_day_on_the_sites_clock(node, ctx, monkeypatch):
    monkeypatch.setenv("AXIOM_SITE_TZ", ZONE)
    data = _ok(friendly.show({"target": "T1", "day": "2026-03-10"}, ctx))
    assert data["window"] == {"start": "2026-03-10T05:00:00Z", "end": "2026-03-11T05:00:00Z"}
    assert data["day"] == "2026-03-10"
    assert data["timezone"] == ZONE
    for read in node.signal_reads():
        assert read["window"]["start"] == "2026-03-10T05:00:00Z"


def test_shows_default_day_is_the_last_reading_s_day_on_the_sites_clock(node, ctx, monkeypatch):
    # The last reading is 23:50Z on the 11th, which is 18:50 on the 11th at the site.
    monkeypatch.setenv("AXIOM_SITE_TZ", ZONE)
    data = _ok(friendly.show({"target": "T1"}, ctx))
    assert data["day"] == "2026-03-11"
    assert data["window"] == {"start": "2026-03-11T05:00:00Z", "end": "2026-03-12T05:00:00Z"}


def test_a_registered_chart_groups_zone_is_the_sites_zone(monkeypatch, tmp_path):
    from axiom.extensions.builtins.charts import role_groups as rg
    from axiom.extensions.builtins.data_platform import site_names

    monkeypatch.delenv("AXIOM_SITE_TZ", raising=False)
    monkeypatch.setattr("axiom.infra.paths.get_user_state_dir", lambda: str(tmp_path))
    monkeypatch.setattr(rg, "registered_all", lambda _d: [
        rg.RoleGroupConfig(template="t", site=SITE, label="Loop", roles={}, sources={}, timezone=ZONE)])
    assert site_names.site_timezone(SITE) == ZONE
    assert site_names.site_timezone("another-site") == "UTC"


@pytest.mark.parametrize("local", [True, False])
def test_the_chat_data_rule_says_a_named_day_is_the_sites_day_in_its_zone(monkeypatch, local):
    from axiom.extensions.builtins.chat.bound_tools import DataTurn

    monkeypatch.setenv("AXIOM_SITE_TZ", ZONE)
    rule = DataTurn(site=SITE, data_tools=frozenset({"data__show"}), is_data=True, local=local).rule()
    assert f"calendar day in {ZONE}" in rule
    assert "day=" in rule
