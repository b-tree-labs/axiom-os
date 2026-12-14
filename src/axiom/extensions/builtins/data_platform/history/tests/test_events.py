# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Event windows: the protocol, the reference detector, expand, merge and the cap."""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.data_platform.history.events import (
    ChannelMeta,
    EventWindow,
    ThresholdStepDetector,
    apply_cap,
    build_event_windows,
    expand,
    merge_windows,
)

META = ChannelMeta(name="sensor_a", unit="V", native_interval_s=1.0)


def _flat(n=100, v=0.0):
    return [(float(i), v) for i in range(n)]


def test_the_reference_detector_finds_a_step():
    s = _flat()
    s = [(t, v if t < 50 else 10.0) for t, v in s]
    out = ThresholdStepDetector(step=5.0).detect(s, META)
    assert len(out) == 1 and out[0].kind == "step" and (out[0].start, out[0].end) == (49.0, 50.0)
    assert 0 < out[0].confidence <= 1


def test_the_reference_detector_finds_a_threshold_run():
    s = _flat()
    s = [(t, 9.0 if 20 <= t <= 24 else v) for t, v in s]
    out = ThresholdStepDetector(high=5.0).detect(s, META)
    assert [(w.kind, w.start, w.end) for w in out] == [("threshold_high", 20.0, 24.0)]


def test_a_low_threshold_is_its_own_kind():
    out = ThresholdStepDetector(low=-1.0).detect([(0.0, -5.0), (1.0, 0.0)], META)
    assert out[0].kind == "threshold_low"


def test_a_detector_with_no_rule_is_refused():
    with pytest.raises(ValueError):
        ThresholdStepDetector()


def test_the_detector_satisfies_the_protocol_a_domain_detector_would():
    class Mine:
        name = "mine"

        def detect(self, samples, meta):
            return [EventWindow(start=10.0, end=11.0, kind="custom", confidence=0.7, detector="mine")]

    r = build_event_windows(_flat(), META, [Mine()], pre_s=0, post_s=0)
    assert r.windows[0].kind == "custom"


def test_expand_adds_margins():
    w = expand(EventWindow(10.0, 12.0, "k", 1.0, "d"), pre_s=5, post_s=3)
    assert (w.start, w.end) == (5.0, 15.0)


def test_overlapping_and_near_windows_merge_and_keep_both_kinds():
    a = EventWindow(0.0, 10.0, "step", 0.4, "d")
    b = EventWindow(9.0, 20.0, "threshold_high", 0.9, "d")
    c = EventWindow(22.0, 30.0, "step", 0.5, "d")
    out = merge_windows([c, b, a], gap_s=0)
    assert [(w.start, w.end) for w in out] == [(0.0, 20.0), (22.0, 30.0)]
    assert out[0].confidence == 0.9 and out[0].kind == "step+threshold_high"
    assert len(merge_windows([a, b, c], gap_s=2)) == 1


def test_the_cap_keeps_the_most_confident_and_says_what_it_dropped():
    ws = [EventWindow(i * 100.0, i * 100.0 + 10, "k", c, "d") for i, c in enumerate([0.2, 0.9, 0.5, 0.8])]
    kept, dropped = apply_cap(ws, span_s=400.0, cap_fraction=0.05)  # 20 s budget: two windows
    assert sorted(w.confidence for w in kept) == [0.8, 0.9]
    assert len(dropped) == 2


def test_a_max_window_count_caps_too():
    ws = [EventWindow(i * 10.0, i * 10.0, "k", 1.0 - i / 100, "d") for i in range(50)]
    kept, dropped = apply_cap(ws, span_s=1000.0, cap_fraction=1.0, max_windows=5)
    assert len(kept) == 5 and len(dropped) == 45 and kept[0].start == 0.0


def test_a_noisy_detector_cannot_keep_everything():
    class Noisy:
        name = "noisy"

        def detect(self, samples, meta):
            return [EventWindow(t, t, "noise", 0.5, "noisy") for t, _ in samples]

    r = build_event_windows(_flat(1000), META, [Noisy()], pre_s=2, post_s=2, merge_gap_s=0, cap_fraction=0.1)
    assert r.capped and r.retained_fraction <= 0.1 + 1e-9
    assert r.dropped


def test_windows_are_clipped_to_the_data():
    class Edge:
        name = "e"

        def detect(self, samples, meta):
            return [EventWindow(0.0, 0.0, "k", 1.0, "e")]

    r = build_event_windows(_flat(50), META, [Edge()], pre_s=100, post_s=5)
    assert r.windows[0].start == 0.0


def test_full_resolution_samples_in_a_window_are_the_raw_samples():
    r = build_event_windows([(float(i), float(i)) for i in range(100)], META,
                            [ThresholdStepDetector(high=50.0)], pre_s=2, post_s=2, cap_fraction=1.0)
    kept = r.select([(float(i), float(i)) for i in range(100)])
    assert kept[0][0] == 48.0 and kept[-1][0] == 99.0
