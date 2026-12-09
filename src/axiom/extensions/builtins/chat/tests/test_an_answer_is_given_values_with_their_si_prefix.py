# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The numbers a chat answer is written from are already written as a reader writes them.

Seen in a chat answer: a power "peaked at 9.079 × 10⁵ W", and its low read "0.0001 W". The model
writes the numbers it is handed, so what it is handed says 908 kW and 100 µW (the focused chart's
peak and low, a series read's start, end, high and low, a prebuilt chart's facts), and the
grounding policy says the same rule for any number it writes itself.
"""

from __future__ import annotations

from axiom.extensions.builtins.chat import view_drive
from axiom.extensions.builtins.chat.grounding_prompt import GROUNDING_POLICY


def test_the_focused_chart_s_peak_and_low_are_given_with_their_prefix() -> None:
    calls = [{"fn": "max", "target": "Power", "feed": "inst"}, {"fn": "min", "target": "Power", "feed": "inst"}]
    results = [
        ("t1", "data__show", {"ok": True, "value": {"data": {"series": [
            {"t": "2026-03-02T11:00:00Z", "value": 907912.4, "unit": "W"}]}}}),
        ("t2", "data__show", {"ok": True, "value": {"data": {"series": [
            {"t": "2026-03-02T01:00:00Z", "value": 0.0001, "unit": "W"}]}}}),
    ]
    summary = view_drive.summarize_focus(calls, results, None)
    assert summary is not None
    assert "peaked at 908 kW" in summary.prompt and "lowest at 100 µW" in summary.prompt, summary.prompt
    assert "907912" not in summary.prompt and "907,912" not in summary.prompt and "0.0001" not in summary.prompt


def test_a_series_read_is_given_with_each_value_s_prefix_and_unit() -> None:
    points = [{"t": "2026-11-12T00:00:00Z", "value": 0.0001}, {"t": "2026-11-12T11:00:00Z", "value": 907912.4},
              {"t": "2026-11-12T23:55:00Z", "value": 1500.0}]
    result = {"ok": True, "value": {"data": {"units": ["W"], "series": [
        {"key": {"feed": "inst", "channel": "Power"}, "points": points}]}}}
    summary = view_drive.summarize_named([{"tool": "data__series", "params": {}}],
                                         [("t1", "data__series", result)], "site-a")
    assert summary is not None
    for fact in ("started at 100 µW", "ended at 1.5 kW", "high 908 kW at 11:00", "low 100 µW at 00:00"):
        assert fact in summary.prompt, (fact, summary.prompt)
    assert "e+" not in summary.prompt and "e-" not in summary.prompt


def test_a_prebuilt_chart_s_facts_say_each_value_at_its_own_prefix() -> None:
    from axiom.extensions.builtins.charts import prebuilt_match as pm

    power = pm._say({"name": "Power", "unit": "W", "max": 907912.4, "max_at": "11:25",  # noqa: SLF001
                     "min": 0.0001, "min_at": "01:28"})
    assert "peaked at 908 kW" in power and "lowest at 100 µW" in power, power


def test_the_grounding_policy_states_the_rule_for_numbers_the_model_writes() -> None:
    text = GROUNDING_POLICY
    assert "SI prefix" in text and "significant figures" in text and "scientific notation" in text
    assert "908 kW" in text and "9.079 × 10⁵ W" in text
