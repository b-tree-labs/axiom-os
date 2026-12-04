# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The contract kit: what a detector package runs in its own CI."""

from __future__ import annotations

import json

from axiom.extensions.builtins.data_platform.history.detector_contract import (
    ExpectedEvent,
    GoldenCase,
    assert_detector_contract,
    check_detector_contract,
    load_golden,
)
from axiom.extensions.builtins.data_platform.history.events import EventWindow, ThresholdStepDetector

FLAT = [(float(i), 0.0) for i in range(60)]
STEPPED = [(t, 0.0 if t < 30 else 10.0) for t, _ in FLAT]
CASES = [
    GoldenCase("quiet", FLAT),
    GoldenCase("step", STEPPED, [ExpectedEvent(29.0, 30.0, "step")]),
]


def _ref():
    return ThresholdStepDetector(step=5.0)


def test_the_reference_detector_passes_the_contract_it_ships_with():
    assert_detector_contract(_ref, CASES)


def test_a_detector_with_no_version_or_a_bad_one_fails():
    class V:
        name = "v"

        def detect(self, s, m):
            return []

    assert any("release version" in p for p in check_detector_contract(V, CASES))


def test_a_detector_that_misses_a_known_event_fails():
    class Blind:
        name, version = "b", "1.0.0"

        def detect(self, s, m):
            return []

    assert any("was not detected" in p for p in check_detector_contract(Blind, CASES))


def test_a_detector_that_fires_on_a_quiet_case_fails():
    class Jumpy:
        name, version = "j", "1.0.0"

        def detect(self, s, m):
            return [EventWindow(s[0][0], s[0][0], "x", 0.5, "j")]

    assert any("quiet case" in p for p in check_detector_contract(Jumpy, CASES))


def test_a_nondeterministic_or_input_mutating_detector_fails():
    import random

    class Rand:
        name, version = "r", "1.0.0"

        def detect(self, s, m):
            return [EventWindow(29.0, random.random() + 30, "step", 0.5, "r")]

    assert any("deterministic" in p for p in check_detector_contract(Rand, CASES))


def test_an_out_of_range_confidence_fails():
    class Over:
        name, version = "o", "1.0.0"

        def detect(self, s, m):
            return [EventWindow(29.0, 30.0, "step", 1.5, "o")]

    assert any("invalid window" in p for p in check_detector_contract(Over, CASES))


def test_golden_fixtures_load_from_json(tmp_path):
    f = tmp_path / "golden.json"
    f.write_text(json.dumps([{"name": "step", "samples": [list(x) for x in STEPPED],
                              "expected": [{"start": 29, "end": 30, "kind": "step"}]}]))
    cases = load_golden(f)
    assert cases[0].expected[0].kind == "step"
    assert_detector_contract(_ref, cases)


def test_a_contract_with_no_known_event_is_refused():
    assert any("known event" in p for p in check_detector_contract(_ref, [GoldenCase("quiet", FLAT)]))
