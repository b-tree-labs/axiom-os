# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The retention planner, provenance of derived series, and the dry-run verb."""

from __future__ import annotations

import json
import logging

import pytest

from axiom.extensions.builtins.data_platform.history.derivation import DerivationRecord
from axiom.extensions.builtins.data_platform.history.events import ChannelMeta
from axiom.extensions.builtins.data_platform.history.planner import plan_retention
from axiom.extensions.builtins.data_platform.history.policy import parse_policy
from axiom.extensions.builtins.data_platform.history.tests.test_policy import GOOD

POLICY = parse_policy(GOOD)


def _samples(n=7200):
    s = [(float(i), 1.0 + 0.01 * (i % 7)) for i in range(n)]
    s[3000] = (3000.0, 50.0)
    return s


def test_the_plan_says_what_is_archived_what_is_built_and_what_stays_full_resolution():
    meta = ChannelMeta("sensor_a", "V", 1.0)
    plan = plan_retention(_samples(), meta, POLICY)
    assert plan.archive.codec == "delta-zstd" and plan.archive.lossless and plan.archive.samples == 7200
    assert [t.name for t in plan.tiers] == ["1s", "1m", "1h"]
    assert plan.tiers[1].windows == 120 and plan.tiers[2].windows == 2
    assert plan.full_resolution and plan.full_resolution[0].samples > 1
    assert plan.writes == []


def test_every_tier_declares_its_error_bound_and_it_covers_the_spike():
    plan = plan_retention(_samples(), ChannelMeta("sensor_a", "V", 1.0), POLICY)
    for t in plan.tiers:
        assert t.error_bound.peak_abs == 0.0
        assert t.error_bound.time_resolution_s == t.width_s
    assert plan.tiers[2].error_bound.value_abs == pytest.approx(49.0, abs=0.1)


def test_a_tier_finer_than_the_source_recorded_is_skipped_never_invented():
    meta = ChannelMeta("sensor_a", "V", 60.0)
    plan = plan_retention([(float(i * 60), float(i)) for i in range(200)], meta, POLICY)
    skipped = {t.name: t for t in plan.tiers}
    assert skipped["1s"].status == "skipped" and "never invents" in skipped["1s"].reason
    assert skipped["1m"].status == "build"


def test_native_interval_is_inferred_from_the_samples_when_not_declared():
    d = json.loads(json.dumps(GOOD))
    d["channel"][0].pop("native_interval_s")
    plan = plan_retention([(float(i * 60), 1.0) for i in range(100)], ChannelMeta("sensor_a"), parse_policy(d))
    assert plan.native_interval_s == 60.0 and plan.tiers[0].status == "skipped"


def test_derived_series_carry_provenance_with_hashes():
    plan = plan_retention(_samples(), ChannelMeta("sensor_a", "V", 1.0), POLICY)
    rec = plan.tiers[1].derivation
    assert isinstance(rec, DerivationRecord)
    assert rec.source_class == "derived" and rec.derivation == "window-rollup"
    assert rec.parameters["width_s"] == 60 and len(rec.parameters_hash) == 64
    assert rec.source_windows and rec.source_windows[0][2] > 0
    assert rec.error_bound.peak_abs == 0.0
    assert plan.tiers[2].derivation.source_series == "sensor_a@1m"


def test_provenance_is_deterministic_and_changes_when_the_source_does():
    meta = ChannelMeta("sensor_a", "V", 1.0)
    a = plan_retention(_samples(), meta, POLICY).tiers[1].derivation
    b = plan_retention(_samples(), meta, POLICY).tiers[1].derivation
    assert a.to_dict() == b.to_dict()
    s = _samples()
    s[10] = (10.0, 99.0)
    c = plan_retention(s, meta, POLICY).tiers[1].derivation
    assert c.source_hash != a.source_hash and c.output_hash != a.output_hash
    assert c.parameters_hash == a.parameters_hash


def test_a_channel_with_no_policy_rule_is_refused_not_defaulted():
    with pytest.raises(LookupError):
        plan_retention(_samples(10), ChannelMeta("x"), parse_policy({**GOOD, "channel": GOOD["channel"][:1]}))


def test_a_channel_without_events_keeps_nothing_full_resolution_and_says_so():
    plan = plan_retention(_samples(), ChannelMeta("other", None, 1.0), POLICY)
    assert plan.full_resolution == [] and any("no event" in n for n in plan.notes)


def test_provenance_records_each_detector_name_and_version():
    plan = plan_retention(_samples(), ChannelMeta("sensor_a", "V", 1.0), POLICY)
    want = [{"name": "builtin.threshold_step", "version": "1.0.0"}]
    assert plan.detectors == want
    assert all(t.derivation.detectors == want for t in plan.tiers if t.derivation)
    assert plan.event_derivation.detectors == want and plan.event_derivation.derivation == "event-windows"
    assert plan.event_derivation.source_class == "derived"


def test_the_plan_renders_text_and_dict():
    plan = plan_retention(_samples(), ChannelMeta("sensor_a", "V", 1.0), POLICY)
    text = plan.render_text()
    assert "lossless" in text and "1m" in text and "error bound" in text.lower()
    assert json.dumps(plan.to_dict())


def test_planning_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    plan_retention(_samples(), ChannelMeta("sensor_a", "V", 1.0), POLICY)
    assert list(tmp_path.iterdir()) == []


# --- the verb ---------------------------------------------------------------

def _run(tmp_path, **params):
    from axiom.extensions.builtins.data_platform.skills import history_plan
    from axiom.infra.skills import SkillContext

    ctx = SkillContext(registry=None, state_dir=tmp_path, logger=logging.getLogger("t"), user_prompt=None)
    return history_plan.run(params, ctx)


def _files(tmp_path):
    p = tmp_path / "policy.json"
    p.write_text(json.dumps(GOOD))
    s = tmp_path / "samples.json"
    s.write_text(json.dumps({"channel": "sensor_a", "unit": "V", "samples": [list(x) for x in _samples()]}))
    return p, s


def test_the_plan_verb_prints_a_plan_and_changes_nothing(tmp_path):
    p, s = _files(tmp_path)
    before = sorted(x.name for x in tmp_path.iterdir())
    r = _run(tmp_path, policy=str(p), samples=str(s))
    assert r.ok and r.value["plan"]["channel"] == "sensor_a" and "lossless" in r.value["text"]
    assert sorted(x.name for x in tmp_path.iterdir()) == before
    assert r.actions_taken == []


def test_the_plan_verb_names_a_bad_policy(tmp_path):
    p, s = _files(tmp_path)
    d = json.loads(p.read_text())
    d["channel"][0]["archive"]["codec"] = "deadband"
    p.write_text(json.dumps(d))
    r = _run(tmp_path, policy=str(p), samples=str(s))
    assert not r.ok and any("lossless" in e for e in r.errors)


def test_the_plan_verb_needs_both_inputs(tmp_path):
    assert not _run(tmp_path, policy=None, samples=None).ok


def test_the_verb_is_registered_on_cli_and_mcp_as_a_read():
    from axiom.extensions.builtins.data_platform import skills as data_skills
    from axiom.infra.skills import SkillRegistry

    reg = SkillRegistry()
    data_skills.bind(reg)
    spec = reg.spec("data.history_plan")
    assert spec is not None and not spec.side_effects and spec.idempotent
    assert {"cli", "mcp"} <= set(spec.surfaces)


# --- fail safe ----------------------------------------------------------------

def _failsafe_plan(registry):
    return plan_retention(_samples(), ChannelMeta("sensor_a", "V", 1.0), POLICY, registry)


def test_a_missing_detector_keeps_the_whole_span_at_full_resolution_and_says_so():
    from axiom.extensions.builtins.data_platform.history.events import DetectorRegistry

    plan = _failsafe_plan(DetectorRegistry())
    assert plan.detector_failures and "not installed" in plan.detector_failures[0]["reason"]
    assert len(plan.full_resolution) == 1 and plan.full_resolution[0].samples == 7200
    assert "DETECTOR FAILED" in plan.render_text()


def test_a_detector_at_an_unapproved_version_fails_safe_not_silently():
    from axiom.extensions.builtins.data_platform.history.events import (
        DetectorRegistry,
        ThresholdStepDetector,
    )

    reg = DetectorRegistry()
    reg.register("builtin.threshold_step", ThresholdStepDetector, "1.1.0")
    plan = _failsafe_plan(reg)
    assert "not the approved 1.0.0" in plan.detector_failures[0]["reason"]
    assert plan.full_resolution[0].samples == 7200


def test_a_detector_that_raises_fails_safe():
    from axiom.extensions.builtins.data_platform.history.events import DetectorRegistry

    class Boom:
        name, version = "builtin.threshold_step", "1.0.0"

        def __init__(self, **kw):
            pass

        def detect(self, samples, meta):
            raise RuntimeError("bad")

    reg = DetectorRegistry()
    reg.register("builtin.threshold_step", Boom, "1.0.0")
    plan = _failsafe_plan(reg)
    assert "RuntimeError" in plan.detector_failures[0]["reason"]
    assert plan.full_resolution[0].samples == 7200 and plan.tiers[1].status == "build"


def test_a_detector_that_times_out_or_returns_too_much_fails_safe():
    import time

    from axiom.extensions.builtins.data_platform.history.events import (
        ChannelMeta as CM,
        EventWindow,
        build_event_windows,
    )

    class Slow:
        name = "slow"

        def detect(self, s, m):
            time.sleep(2)
            return []

    class Flood:
        name = "flood"

        def detect(self, s, m):
            return [EventWindow(t, t, "k", 0.5, "flood") for t, _ in s]

    s = [(float(i), 0.0) for i in range(100)]
    r = build_event_windows(s, CM("c"), [Slow()], timeout_s=0.1)
    assert "timed out" in r.failures[0].reason and r.windows[0].start == 0.0 and r.windows[0].end == 99.0
    r = build_event_windows(s, CM("c"), [Flood()], max_output_windows=10)
    assert "more than the limit" in r.failures[0].reason and len(r.select(s)) == 100
    assert not r.capped


def test_one_failed_detector_keeps_everything_even_when_another_worked():
    from axiom.extensions.builtins.data_platform.history.events import (
        ChannelMeta as CM,
        ThresholdStepDetector,
        build_event_windows,
    )

    class Boom:
        name = "boom"

        def detect(self, s, m):
            raise ValueError("x")

    s = [(float(i), 0.0) for i in range(100)]
    r = build_event_windows(s, CM("c"), [ThresholdStepDetector(high=1.0), Boom()])
    assert len(r.select(s)) == 100 and r.failures[0].detector == "boom"
