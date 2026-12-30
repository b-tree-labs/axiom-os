# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The policy is a versioned, approved, editable data document, validated on load."""

from __future__ import annotations

import copy

import pytest

from axiom.extensions.builtins.data_platform.history.policy import (
    PolicyError,
    load_policy,
    parse_policy,
    validate_policy,
)

GOOD = {
    "schema": "axiom.history-policy/1",
    "id": "default",
    "version": 2,
    "revision": [
        {"version": 1, "approved_by": "A. Steward", "approved_at": "2026-11-01", "summary": "first"},
        {"version": 2, "approved_by": "B. Steward", "approved_at": "2026-12-01", "summary": "add 1h",
         "detectors": {"builtin.threshold_step": "1.0.0"}},
    ],
    "channel": [
        {
            "match": "sensor_*",
            "native_interval_s": 1.0,
            "archive": {"codec": "delta-zstd", "retention_days": 0},
            "tier": [
                {"name": "1s", "width_s": 1, "retention_days": 30},
                {"name": "1m", "width_s": 60, "retention_days": 365},
                {"name": "1h", "width_s": 3600, "retention_days": 0},
            ],
            "events": {
                "owner": "domain-staff",
                "pre_s": 30, "post_s": 30, "merge_gap_s": 10, "cap_fraction": 0.2,
                "retention_days": 365,
                "detector": [{"ref": "builtin.threshold_step", "version": "1.0.0", "params": {"step": 5.0, "high": 8.0}}],
            },
        },
        {"match": "*", "archive": {"codec": "zstd", "retention_days": 0}, "tier": [{"name": "1m", "width_s": 60, "retention_days": 90}]},
    ],
}


def _bad(mutate):
    d = copy.deepcopy(GOOD)
    mutate(d)
    return validate_policy(d)


def test_a_good_policy_is_valid_and_loads():
    assert validate_policy(GOOD) == []
    p = parse_policy(GOOD)
    assert p.version == 2 and p.approved_by == "B. Steward"
    assert p.channel_for("sensor_a").tiers[1].width_s == 60
    assert p.channel_for("other").tiers[0].name == "1m"


def test_the_current_version_must_be_approved_by_a_named_person():
    assert any("approved" in e for e in _bad(lambda d: d["revision"].pop()))
    assert any("approved_by" in e for e in _bad(lambda d: d["revision"][-1].update(approved_by="")))


def test_revisions_must_increase():
    assert any("increase" in e for e in _bad(lambda d: d["revision"][0].update(version=2)))


def test_a_lossy_archive_codec_is_refused_with_the_reason():
    errs = _bad(lambda d: d["channel"][0]["archive"].update(codec="swinging-door"))
    assert any("lossless" in e for e in errs)
    assert any("deadband" in e for e in _bad(lambda d: d["channel"][0]["archive"].update(codec="deadband")))


def test_a_tier_that_drops_min_or_max_is_refused_a_mean_only_rollup_is_not_allowed():
    errs = _bad(lambda d: d["channel"][0]["tier"][0].update(stats=["mean", "count"]))
    assert any("min" in e and "max" in e for e in errs)


def test_tiers_must_widen_and_compose():
    assert any("wider" in e for e in _bad(lambda d: d["channel"][0]["tier"][1].update(width_s=1)))
    def both(d):
        d["channel"][0]["tier"][0]["width_s"] = 4
        d["channel"][0]["tier"][1]["width_s"] = 10

    assert any("multiple" in e for e in _bad(both))


def test_tier_names_are_unique():
    assert any("unique" in e for e in _bad(lambda d: d["channel"][0]["tier"][1].update(name="1s")))


def test_the_archive_is_kept_at_least_as_long_as_anything_derived_from_it():
    errs = _bad(lambda d: d["channel"][0]["archive"].update(retention_days=10))
    assert any("archive" in e and "retention" in e for e in errs)


def test_events_need_an_owner_and_a_known_detector():
    assert any("owner" in e for e in _bad(lambda d: d["channel"][0]["events"].pop("owner")))
    errs = _bad(lambda d: d["channel"][0]["events"]["detector"][0].update(ref="nope.nothing"))
    assert any("nope.nothing" in e for e in errs)


def test_margins_and_cap_are_bounded():
    assert any("cap_fraction" in e for e in _bad(lambda d: d["channel"][0]["events"].update(cap_fraction=0)))
    assert any("pre_s" in e for e in _bad(lambda d: d["channel"][0]["events"].update(pre_s=-1)))


def test_the_schema_name_and_unknown_keys_are_checked():
    assert any("schema" in e for e in _bad(lambda d: d.update(schema="other/9")))
    assert any("surprise" in e for e in _bad(lambda d: d["channel"][0].update(surprise=1)))


def test_load_policy_reports_every_problem_at_once(tmp_path):
    f = tmp_path / "p.json"
    import json

    d = copy.deepcopy(GOOD)
    d["channel"][0]["archive"]["codec"] = "deadband"
    d["revision"].pop()
    f.write_text(json.dumps(d))
    with pytest.raises(PolicyError) as e:
        load_policy(f)
    assert len(e.value.problems) >= 2


def test_load_policy_reads_toml(tmp_path):
    f = tmp_path / "p.toml"
    f.write_text('''
schema = "axiom.history-policy/1"
id = "t"
version = 1
[[revision]]
version = 1
approved_by = "A"
approved_at = "2026-12-01"
[[channel]]
match = "*"
[channel.archive]
codec = "delta-zstd"
[[channel.tier]]
name = "1m"
width_s = 60
''')
    assert load_policy(f).channel_for("x").archive.codec == "delta-zstd"


def test_a_channel_with_no_matching_rule_is_none():
    p = parse_policy({**GOOD, "channel": GOOD["channel"][:1]})
    assert p.channel_for("zzz") is None


def test_the_policy_fingerprint_changes_with_any_edit():
    a = parse_policy(GOOD)
    d = copy.deepcopy(GOOD)
    d["channel"][0]["tier"][0]["retention_days"] = 31
    assert a.fingerprint != parse_policy(d).fingerprint


def test_a_detector_must_be_pinned_to_a_version():
    assert any("version is required" in e for e in _bad(
        lambda d: d["channel"][0]["events"]["detector"][0].pop("version")))


def test_a_detector_upgrade_without_an_approved_revision_is_refused():
    # the installed detector is 1.0.0; a policy pinned to 1.1.0 has not been approved against it
    errs = _bad(lambda d: d["channel"][0]["events"]["detector"][0].update(version="1.1.0"))
    assert any("upgrade needs a new policy revision" in e for e in errs)


def test_the_approving_revision_must_list_the_detector_versions_it_approves():
    errs = _bad(lambda d: d["revision"][-1].pop("detectors"))
    assert any("must list the detector versions" in e for e in errs)


def test_an_approved_upgrade_validates_when_the_installed_version_is_the_pinned_one():
    d = copy.deepcopy(GOOD)
    d["channel"][0]["events"]["detector"][0]["version"] = "1.1.0"
    d["revision"][-1]["detectors"] = {"builtin.threshold_step": "1.1.0"}
    assert validate_policy(d, {"builtin.threshold_step": "1.1.0"}) == []


def test_a_detector_outside_the_core_names_its_package():
    d = copy.deepcopy(GOOD)
    d["channel"][0]["events"]["detector"].append({"ref": "acme.shape", "version": "2.0.1"})
    d["revision"][-1]["detectors"]["acme.shape"] = "2.0.1"
    errs = validate_policy(d, {"builtin.threshold_step": "1.0.0", "acme.shape": "2.0.1"})
    assert any("package is required" in e for e in errs)


def test_production_expectations_are_stated_and_cannot_be_waived():
    assert parse_policy(GOOD).production["changelog"] is True
    errs = _bad(lambda d: d.update(production={"tagged_releases": False}))
    assert any("tagged releases" in e for e in errs)
