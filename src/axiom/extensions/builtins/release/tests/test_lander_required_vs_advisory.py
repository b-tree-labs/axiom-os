# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""RIVET says which failing checks are required and which are advisory (#2290).

A repository chooses what a red check that its base branch does not require does:
``land_on = "required"`` reports it and lands on the required checks, ``land_on = "all"``
waits for every check. Whatever it chooses, a branch that declares no required checks, or
whose required checks cannot be read, waits on any red check.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from axiom.extensions.builtins.release.lander import verdict as V
from axiom.extensions.builtins.release.lander.actor import GitEffects
from axiom.extensions.builtins.release.lander.adapters import GitHubForge
from axiom.extensions.builtins.release.lander.checks import (
    BASIS_ALL,
    BASIS_NONE_DECLARED,
    BASIS_REQUIRED,
    BASIS_UNREADABLE,
    NOT_RUN,
    SUCCESS,
    check_verdict,
    deciding_checks,
    landing_basis,
    read_required,
    split_failing,
)
from axiom.extensions.builtins.release.lander.config import LanderConfig, parse_config
from axiom.extensions.builtins.release.lander.loop_guard import LanderRefused
from axiom.extensions.builtins.release.lander.model import pull_from_mapping
from axiom.extensions.builtins.release.lander.report import build_report

REPO = "example/repo"


def _ok(name: str) -> dict:
    return {"name": name, "status": "COMPLETED", "conclusion": "SUCCESS"}


def _bad(name: str) -> dict:
    return {"name": name, "status": "COMPLETED", "conclusion": "FAILURE"}


def _running(name: str) -> dict:
    return {"name": name, "status": "IN_PROGRESS"}


class _Refused(RuntimeError):
    pass


def _reads(protection: object, rules: object, branch: object = None):
    """A ``read(path)`` for ``read_required``. An exception instance is raised."""

    def read(path: str) -> object:
        value = protection if path.endswith("/protection") else rules if "/rules/" in path else branch
        if isinstance(value, Exception):
            raise value
        return value

    return read


_NOT_PROTECTED = _Refused("gh: Branch not protected (HTTP 404)")
_FORBIDDEN = _Refused("gh: Resource not accessible by integration (HTTP 403)")
_RULE = {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "test"}]}}


# --- R1: the required set is read once, and "cannot be read" is its own answer ---------------


def test_r1_required_checks_come_from_protection_and_rulesets():
    protection = {"required_status_checks": {"contexts": ["lint"]}}
    assert read_required(_reads(protection, [_RULE]), REPO, "main") == ("lint", "test")


def test_r1_an_unprotected_branch_with_no_rules_declares_none():
    assert read_required(_reads(_NOT_PROTECTED, []), REPO, "main") == ()


def test_r1_a_refused_read_is_none_not_empty():
    assert read_required(_reads(_FORBIDDEN, _FORBIDDEN), REPO, "main") is None
    assert read_required(_reads(_FORBIDDEN, []), REPO, "main") is None
    assert read_required(_reads(_NOT_PROTECTED, "not a list"), REPO, "main") is None


def test_r1_names_that_were_read_are_kept_when_the_other_read_is_refused():
    """As before this change: the lander's token often cannot read classic protection."""
    assert read_required(_reads(_FORBIDDEN, [_RULE]), REPO, "main") == ("test",)


def _branch(*names: str, enabled: bool = True) -> dict:
    checks = {"contexts": list(names), "checks": [{"context": n, "app_id": 1} for n in names]}
    return {"name": "main", "protection": {"enabled": enabled, "required_status_checks": checks}}


def test_r1_the_branch_names_its_required_checks_when_protection_needs_an_administrator():
    """Without it RIVET took every check for a required one, and closed and reopened a green
    pull request to start checks that run only on a draft (2026-12-29)."""
    assert read_required(_reads(_FORBIDDEN, [], _branch("build", "test")), REPO, "main") == ("build", "test")
    assert read_required(_reads(_FORBIDDEN, [_RULE], _branch("build")), REPO, "main") == ("build", "test")
    assert read_required(_reads(_FORBIDDEN, [], _branch(enabled=False)), REPO, "main") == ()


def test_r1_a_branch_that_says_nothing_of_protection_is_no_answer():
    for branch in ({"name": "main"}, {"protection": None}, "text", _FORBIDDEN):
        assert read_required(_reads(_FORBIDDEN, [], branch), REPO, "main") is None


READY = datetime(2026, 12, 29, 22, 35, 20, tzinfo=UTC)


def _at(row: dict, minute: int) -> dict:
    return {**row, "startedAt": f"2026-12-29T22:{minute:02d}:00Z"}


def test_r1_only_a_required_check_owes_a_run_since_the_pull_request_was_marked_ready():
    rows = [_at(_ok("test"), 36), _at(_ok("draft-only"), 34)]
    names = ("draft-only", "test")
    assert check_verdict(rows, names, ready_at=READY, evidence_for=("test",)).state == SUCCESS
    # Not known which are required: every check owes one, as before.
    assert check_verdict(rows, names, ready_at=READY).not_run == ("draft-only",)
    # A required one still does, and a red one that is not required still blocks.
    old = [_at(_ok("test"), 34), _at(_ok("draft-only"), 34)]
    assert check_verdict(old, names, ready_at=READY, evidence_for=("test",)).not_run == ("test",)
    red = [_at(_ok("test"), 36), _at(_bad("draft-only"), 34)]
    assert check_verdict(red, names, ready_at=READY, evidence_for=("test",)).failing == ("draft-only",)


# --- R2: which checks decide, as a pure function ---------------------------------------------


def test_r2_required_mode_decides_on_the_required_checks():
    assert deciding_checks(("test",), "required", reported=("test", "extra")) == ("test",)
    assert landing_basis(("test",), "required") == BASIS_REQUIRED


def test_r2_all_mode_decides_on_required_and_every_reported_check():
    assert deciding_checks(("test",), "all", reported=("extra", "test")) == ("extra", "test")
    assert landing_basis(("test",), "all") == BASIS_ALL


@pytest.mark.parametrize("land_on", ["required", "all"])
def test_r2_no_required_checks_declared_is_never_land_on_nothing(land_on):
    """Empty means "every check the head reports", which is what ``check_verdict`` does with ()."""
    assert deciding_checks((), land_on, reported=("extra",)) == ()
    assert landing_basis((), land_on) == BASIS_NONE_DECLARED


@pytest.mark.parametrize("land_on", ["required", "all"])
def test_r2_unreadable_required_checks_wait_on_everything(land_on):
    assert deciding_checks(None, land_on, reported=("extra",)) == ()
    assert landing_basis(None, land_on) == BASIS_UNREADABLE


# --- R3: the failing list, split ------------------------------------------------------------


def test_r3_failing_checks_split_into_required_and_advisory():
    rollup = [_bad("test"), _bad("extra"), _ok("lint"), _bad("Rivet lander (warn-only)")]
    split = split_failing(rollup, ("lint", "test"), "required")
    assert split.required == ("test",)
    assert split.advisory == ("extra",)
    assert split.advisory_blocks is False
    assert "Advisory (not blocking): extra" in split.sentence()
    assert "Required: test" in split.sentence()


def test_r3_all_mode_names_both_lists_and_says_the_advisory_one_blocks():
    split = split_failing([_ok("test"), _bad("extra")], ("test",), "all")
    assert (split.required, split.advisory, split.advisory_blocks) == ((), ("extra",), True)
    assert 'land_on = "all"' in split.sentence()
    assert "not blocking" not in split.sentence()


def test_r3_with_nothing_required_or_readable_every_red_blocks_and_the_sentence_says_why():
    none = split_failing([_bad("extra")], (), "required")
    assert (none.basis, none.advisory_blocks) == (BASIS_NONE_DECLARED, True)
    assert "declares no required checks" in none.sentence()
    unreadable = split_failing([_bad("extra")], None, "required")
    assert (unreadable.basis, unreadable.advisory_blocks) == (BASIS_UNREADABLE, True)
    assert "could not be read" in unreadable.sentence()


def test_r3_nothing_failing_has_no_sentence():
    assert split_failing([_ok("test")], ("test",), "required").sentence() == ""


# --- R4: the setting -------------------------------------------------------------------------


def test_r4_land_on_defaults_to_required_and_accepts_all():
    assert LanderConfig().land_on == "required"
    assert parse_config("").land_on == "required"
    assert parse_config('land_on = "all"').land_on == "all"
    assert parse_config('land_on = "required"').land_on == "required"


def test_r4_an_unknown_land_on_is_refused():
    with pytest.raises(LanderRefused):
        parse_config('land_on = "advisory"')


# --- R5: the forge read, end to end with a fake runner ---------------------------------------

_UNSET = object()


def _forge(rollup, *, protection=_UNSET, rules=_UNSET, land_on="required", labels=()):
    calls: list[str] = []

    def runner(args: list[str]) -> str:
        if args[0:2] == ["pr", "list"]:
            return json.dumps(
                [
                    {
                        "number": 7,
                        "title": "t",
                        "headRefName": "b",
                        "headRefOid": "abc1234",
                        "baseRefName": "main",
                        "author": {"login": "a"},
                        "mergeable": "MERGEABLE",
                        "labels": [{"name": name} for name in labels],
                    }
                ]
            )
        if args[0:2] == ["api", "graphql"]:
            return json.dumps({"data": {"repository": {"pullRequest": {"timelineItems": {"nodes": []}}}}})
        if args[0] == "api" and args[1].endswith("/protection"):
            calls.append("protection")
            if protection is _UNSET:
                raise _NOT_PROTECTED
            if isinstance(protection, Exception):
                raise protection
            return json.dumps(protection)
        if args[0] == "api" and "/rules/branches/" in args[1]:
            calls.append("rules")
            if isinstance(rules, Exception):
                raise rules
            return json.dumps([] if rules is _UNSET else rules)
        if args[0] == "api":
            raise _Refused("not read in this test")
        return json.dumps({"files": [{"path": "src/a.py"}], "statusCheckRollup": rollup})

    forge = GitHubForge(runner=runner, land_on=land_on)
    forge.calls = calls  # type: ignore[attr-defined]
    return forge


def test_r5_required_green_with_an_advisory_red_is_landable_and_the_red_is_kept():
    pull = _forge([_ok("test"), _bad("extra")], rules=[_RULE]).list_open(REPO)[0]
    assert pull.checks == "passing"
    assert pull.failing_checks == ()
    assert pull.failing_advisory == ("extra",)
    assert pull.checks_basis == BASIS_REQUIRED


def test_r5_all_mode_waits_on_the_advisory_red():
    pull = _forge([_ok("test"), _bad("extra")], rules=[_RULE], land_on="all").list_open(REPO)[0]
    assert pull.checks == "failing"
    assert pull.failing_advisory == ("extra",)
    assert pull.checks_basis == BASIS_ALL


def test_r5_all_mode_still_waits_for_a_required_check_that_has_not_reported():
    pull = _forge([_ok("extra")], rules=[_RULE], land_on="all").list_open(REPO)[0]
    assert pull.checks != "passing"


def test_r5_a_repo_that_declares_no_required_checks_is_treated_as_all():
    pull = _forge([_ok("test"), _bad("extra")], land_on="required").list_open(REPO)[0]
    assert pull.checks == "failing"
    assert pull.checks_basis == BASIS_NONE_DECLARED


def test_r5_a_pending_required_check_still_waits():
    pull = _forge([_running("test"), _bad("extra")], rules=[_RULE]).list_open(REPO)[0]
    assert pull.checks == "pending"
    assert pull.failing_advisory == ("extra",)


def test_r5_an_unreadable_protection_response_waits_on_any_red():
    forge = _forge([_ok("test"), _bad("extra")], protection=_FORBIDDEN, rules=_FORBIDDEN)
    pull = forge.list_open(REPO)[0]
    assert pull.checks == "failing"
    assert pull.checks_basis == BASIS_UNREADABLE


def test_r5_the_full_run_rule_for_the_ci_full_label_is_unchanged():
    """#2441: required green is not enough for a head that asks for main's full path."""
    forge = _forge([_ok("test"), _bad("extra")], rules=[_RULE], labels=("ci:full",))
    pull = forge.list_open(REPO)[0]
    assert pull.checks in {NOT_RUN, "pending"}
    assert pull.checks != "passing"


def test_r5_the_required_set_is_read_once_per_pass():
    forge = _forge([_ok("test")], rules=[_RULE])
    forge.list_open(REPO)
    assert forge.calls == ["protection", "rules"]  # type: ignore[attr-defined]


# --- R6: the merge door reads the same rule --------------------------------------------------


class _Effects(GitEffects):
    def __init__(self, rollup, *, rules, land_on="required", refuse=False, labels=()):
        super().__init__(repo=REPO, token_env="GH_TOKEN", land_on=land_on)
        self._rollup, self._rules, self._refuse = rollup, rules, refuse
        self._labels = [{"name": name} for name in labels]

    def _run(self, args, *, token_env: str = "") -> str:
        joined = " ".join(args)
        if "/protection" in joined:
            raise LanderRefused("HTTP 403" if self._refuse else "Branch not protected (HTTP 404)")
        if "/rules/branches/" in joined:
            if self._refuse:
                raise LanderRefused("HTTP 403")
            return json.dumps(self._rules)
        if "graphql" in joined:
            return json.dumps({"data": {"repository": {"pullRequest": {"timelineItems": {"nodes": []}}}}})
        return json.dumps(
            {"headRefOid": "abc", "baseRefName": "main", "isDraft": False, "statusCheckRollup": self._rollup, "labels": self._labels}
        )


def test_r6_the_merge_door_lands_on_required_green_only_where_the_repo_says_so():
    rollup = [_ok("test"), _bad("extra")]
    assert _Effects(rollup, rules=[_RULE]).rerun(7, "abc") == "passing"
    assert _Effects(rollup, rules=[_RULE], land_on="all").rerun(7, "abc") == "failing"
    assert _Effects(rollup, rules=[]).rerun(7, "abc") == "failing"
    assert _Effects(rollup, rules=[_RULE], refuse=True).rerun(7, "abc") == "failing"
    assert _Effects([_running("test"), _ok("extra")], rules=[_RULE]).rerun(7, "abc") == "pending"


# --- R7: the report, the note and the run summary say it -------------------------------------


def _report(**fields) -> dict:
    row = {"number": 7, "title": "t", "head_sha": "abc1234", "head_ref": "b", "files": ["src/a.py"], **fields}
    pull = pull_from_mapping(row)
    return build_report([pull], repo=REPO, config=LanderConfig(), tier_map=None).to_dict()


def test_r7_a_landable_pull_request_with_an_advisory_red_says_so_on_the_note():
    report = _report(checks="passing", failing_advisory=["extra"], checks_basis=BASIS_REQUIRED)
    assert [row["number"] for row in report["ready"]] == [7]
    assert report["failing_split"] == [
        {
            "number": 7,
            "required": [],
            "advisory": ["extra"],
            "basis": BASIS_REQUIRED,
            "advisory_blocks": False,
            "sentence": report["failing_split"][0]["sentence"],
        }
    ]
    found = V.verdict_for(report, 7)
    assert found is not None and found.state == "lands"
    assert any("Advisory (not blocking): extra" in why for why in found.why)
    assert "Advisory (not blocking): extra" in "\n".join(V.note_lines(found))
    assert "extra" in V.summary_markdown(report)


def test_r7_the_note_key_changes_when_the_advisory_red_appears_and_not_otherwise():
    plain = V.verdict_for(_report(checks="passing"), 7)
    red = V.verdict_for(_report(checks="passing", failing_advisory=["extra"], checks_basis=BASIS_REQUIRED), 7)
    assert plain is not None and red is not None
    assert plain.key != red.key
    assert plain.key == V._key("lands", ())


def test_r7_a_held_pull_request_names_required_and_advisory_failures_apart():
    report = _report(
        checks="failing",
        failing_checks=[{"name": "test"}],
        failing_advisory=["extra"],
        checks_basis=BASIS_REQUIRED,
    )
    found = V.verdict_for(report, 7)
    assert found is not None
    text = " ".join(found.why)
    assert "Required: test" in text and "Advisory (not blocking): extra" in text


def test_r6_the_merge_door_keeps_the_full_run_rule_for_the_ci_full_label():
    """#2441, unchanged: no shard is not run, a red shard fails, though neither is required."""
    green = [_ok("test"), _bad("extra")]
    assert _Effects(green, rules=[_RULE], labels=("ci:full",)).rerun(7, "abc") == NOT_RUN
    red = [*green, _bad("Unit Shard (1)")]
    assert _Effects(red, rules=[_RULE], labels=("ci:full",)).rerun(7, "abc") == "failing"
    full = [*green, _ok("Unit Shard (1)")]
    assert _Effects(full, rules=[_RULE], labels=("ci:full",)).rerun(7, "abc") == "passing"
