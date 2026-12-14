# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A reading says what its time means (ADR-266 decisions 1 and 2).

The source's own time travels with the clock it came from and that clock's
kind; the receiving machine's times are separate; an offset that was never
estimated is absent, never zero.
"""

from __future__ import annotations

import dataclasses

import pytest

from axiom.extensions.builtins.data_platform.daq.timeline import (
    ClockRef,
    Derived,
    Reading,
    ReadingTime,
)

from ._timeline_fixtures import rd, rt


@pytest.mark.parametrize("kind", ["hardware", "network", "host", "inferred"])
def test_a_clock_kind_from_the_adr_is_accepted(kind):
    assert ClockRef("c", kind).kind == kind


def test_any_other_clock_kind_is_refused_and_the_error_lists_what_is_allowed():
    with pytest.raises(ValueError) as err:
        ClockRef("c", "atomic")
    text = str(err.value)
    assert "atomic" in text
    for allowed in ("hardware", "network", "host", "inferred"):
        assert allowed in text


def test_a_clock_needs_an_id():
    with pytest.raises(ValueError):
        ClockRef("", "host")


def test_a_source_time_without_a_clock_is_refused_and_so_is_the_reverse():
    with pytest.raises(ValueError, match="source_clock"):
        rt(1.0, source_time=5.0)
    with pytest.raises(ValueError, match="source_time"):
        rt(1.0, source_clock=ClockRef("c", "host"))


def test_a_source_that_sent_no_time_has_neither():
    t = rt(1.0)
    assert t.source_time is None and t.source_clock is None


def test_an_offset_never_estimated_is_none_not_zero():
    t = rt(1.0)
    assert t.offset_s is None and t.offset_uncertainty_s is None


def test_an_uncertainty_without_an_offset_is_refused():
    with pytest.raises(ValueError, match="offset"):
        rt(1.0, unc=0.001)


def test_an_uncertainty_cannot_be_negative():
    with pytest.raises(ValueError, match="uncertainty"):
        rt(1.0, offset=0.0, unc=-1.0)


def test_a_time_that_is_not_a_finite_number_is_refused():
    with pytest.raises(ValueError):
        rt(float("nan"))
    with pytest.raises(ValueError):
        rt(1.0, wall=float("inf"))


def test_a_reading_is_frozen():
    r = rd("s", "c", 1.0, 1.0)
    with pytest.raises(dataclasses.FrozenInstanceError):
        r.value = 2.0  # type: ignore[misc]
    assert isinstance(r.time, ReadingTime)


def test_a_reading_value_is_a_number_or_a_string_and_a_boolean_is_neither():
    rd("s", "c", 3, 1.0)
    rd("s", "c", 3.5, 1.0)
    rd("s", "c", "on", 1.0)
    with pytest.raises(ValueError):
        rd("s", "c", True, 1.0)
    with pytest.raises(ValueError):
        rd("s", "c", float("nan"), 1.0)
    with pytest.raises(ValueError):
        rd("s", "c", None, 1.0)


def test_a_quality_outside_the_closed_vocabulary_is_refused_with_the_words():
    with pytest.raises(ValueError) as err:
        rd("s", "c", 1.0, 1.0, quality="ok")
    assert "good" in str(err.value) and "saturated" in str(err.value)


def test_a_stream_name_has_no_dot_because_the_key_is_stream_dot_channel():
    with pytest.raises(ValueError, match="stream"):
        rd("a.b", "c", 1.0, 1.0)
    assert rd("a", "b.c", 1.0, 1.0).key == "a.b.c"


def test_a_derived_value_names_its_source_filter_and_delay():
    d = Derived(source_channel="fast.x", filter="boxcar", delay_s=0.05, params={"n": 8})
    r = rd("loop", "x", 1.0, 1.0, derived=d)
    assert r.derived.source_channel == "fast.x"
    assert r.derived.filter == "boxcar" and r.derived.delay_s == 0.05
    assert r.derived.params == {"n": 8}


def test_a_filter_delay_cannot_be_negative():
    with pytest.raises(ValueError, match="delay"):
        Derived("fast.x", "boxcar", -0.1)


def test_reading_is_the_public_type():
    assert Reading.__name__ == "Reading"
