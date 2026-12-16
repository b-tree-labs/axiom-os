# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The conformance suite can fail: deliberately wrong builders are caught, each by the right rule."""

from __future__ import annotations

import dataclasses

import pytest

from axiom.extensions.builtins.data_platform.daq.timeline import (
    ConformanceError,
    Sample,
    StreamState,
    build_frame,
    check_frame_builder,
    check_rule,
    rule_names,
)


def uses_wall_time_for_age(decl, state, t_mono):
    """Wrong: age is the latest wall time seen minus the reading's wall time."""
    frame = build_frame(decl, state, t_mono)
    now = max(r.time.received_time for rs in state.readings.values() for r in rs)
    samples = {}
    for key, smp in frame.samples.items():
        age = now - smp.time.received_time + (smp.derived.delay_s if smp.derived else 0.0)
        samples[key] = dataclasses.replace(smp, age_s=age)
    return dataclasses.replace(frame, samples=samples)


def trusts_wall_time_anchored_at_the_newest_reading(decl, state, t_mono):
    """Wrong, and subtle: right until a wall clock steps, because it anchors wall time to one reading."""
    frame = build_frame(decl, state, t_mono)
    newest = max(
        (r for rs in state.readings.values() for r in rs), key=lambda r: r.time.received_mono
    )
    now_wall = newest.time.received_time + (t_mono - newest.time.received_mono)
    samples = {
        k: dataclasses.replace(
            v, age_s=now_wall - v.time.received_time + (v.derived.delay_s if v.derived else 0.0)
        )
        for k, v in frame.samples.items()
    }
    return dataclasses.replace(frame, samples=samples)


def fills_a_missing_channel_with_the_last_value(decl, state, t_mono):
    """Wrong: a declared channel nothing reported is padded with a value another one had."""
    frame = build_frame(decl, state, t_mono)
    if not frame.samples:
        return frame
    donor = frame.samples[sorted(frame.samples)[0]]
    samples = dict(frame.samples)
    for c in decl.channels:
        if c.key not in samples:
            samples[c.key] = Sample(
                donor.value, donor.unit, donor.quality, 0.0, donor.time, None, True, None
            )
    return dataclasses.replace(frame, samples=dict(sorted(samples.items())))


def reports_unknown_counters_as_zero(decl, state, t_mono):
    """Wrong: a stream whose history is too short reports zero packets and zero missing."""
    frame = build_frame(decl, state, t_mono)
    streams = {
        k: StreamState(s.alive, s.age_s, 0, 0, s.epoch, s.epochs) if s.packets is None else s
        for k, s in frame.streams.items()
    }
    return dataclasses.replace(frame, streams=streams)


def _failed_rules(build):
    failed = []
    for name in rule_names():
        try:
            check_rule(build, name)
        except ConformanceError as e:
            assert e.rule == name and name in str(e)
            failed.append(name)
    return failed


@pytest.mark.parametrize(
    "wrong,rule",
    [
        (uses_wall_time_for_age, "ages-from-the-monotonic-clock-only"),
        (fills_a_missing_channel_with_the_last_value, "nothing-is-invented"),
        (reports_unknown_counters_as_zero, "unknown-is-not-zero"),
    ],
)
def test_a_wrong_builder_is_caught_and_the_rule_that_failed_is_named(wrong, rule):
    assert rule in _failed_rules(wrong)
    with pytest.raises(ConformanceError) as err:
        check_rule(wrong, rule)
    assert f"'{rule}'" in str(err.value) and err.value.rule == rule


def test_the_whole_suite_stops_at_the_first_failing_rule_and_names_it():
    with pytest.raises(ConformanceError) as err:
        check_frame_builder(uses_wall_time_for_age)
    assert err.value.rule in rule_names()


def test_the_wall_clock_builder_is_told_why_in_a_sentence_about_the_monotonic_clock():
    with pytest.raises(ConformanceError, match="ages come from the monotonic clock only"):
        check_rule(uses_wall_time_for_age, "ages-from-the-monotonic-clock-only")


def test_the_other_wrong_builders_fail_their_rule_with_a_specific_sentence():
    with pytest.raises(
        ConformanceError, match="nothing is padded or invented|only channels that were reported"
    ):
        check_rule(fills_a_missing_channel_with_the_last_value, "nothing-is-invented")
    with pytest.raises(ConformanceError, match="unknown is never zero"):
        check_rule(reports_unknown_counters_as_zero, "unknown-is-not-zero")


def test_a_builder_that_raises_is_a_failure_with_a_sentence_not_a_crash():
    def broken(decl, state, t_mono):
        raise RuntimeError("boom")

    with pytest.raises(ConformanceError, match="raised RuntimeError: boom"):
        check_rule(broken, "latest-value-at-or-before-the-step")


def test_a_builder_that_returns_something_else_is_a_failure():
    with pytest.raises(ConformanceError, match="Frame"):
        check_rule(lambda decl, state, t: {}, "latest-value-at-or-before-the-step")


def test_a_builder_wrong_only_when_a_wall_clock_steps_is_caught_by_the_shift_variants():
    check_rule(
        trusts_wall_time_anchored_at_the_newest_reading, "latest-value-at-or-before-the-step"
    )
    with pytest.raises(ConformanceError, match="moving the wall-clock fields"):
        check_rule(
            trusts_wall_time_anchored_at_the_newest_reading, "ages-from-the-monotonic-clock-only"
        )
