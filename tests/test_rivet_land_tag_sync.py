# Copyright (c) 2026 The University of Texas at Austin
# SPDX-License-Identifier: Apache-2.0
"""The public rivet-land-v1 tag follows the mirror, only onto a published pin."""

from __future__ import annotations

import importlib.util
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("tagsync", ROOT / "scripts" / "rivet_land_tag_sync.py")
tagsync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tagsync)

ACTION = 'inputs:\n  config:\n    default: "x"\n  axiom-version:\n    description: "p"\n    required: false\n    default: "0.70.45"\n'
SHA = "b" * 40


def test_the_pin_is_read_from_the_real_action():
    real = (ROOT / "actions" / "rivet-land" / "action.yml").read_text()
    assert tagsync.pinned_version(real)
    assert tagsync.pinned_version(ACTION) == "0.70.45"


OLD = "a" * 40


class Mirror:
    """The mirror's tags, as the API gives them. ``trees`` says which action a commit holds."""

    def __init__(self, tag=None, *, on_pypi=True, trees=None):
        self.refs = {tagsync.TAG: tag} if tag else {}
        self.on_pypi, self.trees, self.notes, self.writes = on_pypi, trees or {}, {}, []

    def __call__(self, url, token=None, method="GET", body=None):
        def missing():
            return urllib.error.HTTPError(url, 404, "nf", {}, None)

        if "pypi.org" in url:
            if not self.on_pypi:
                raise missing()
            return {}
        last = url.rsplit("/", 1)[-1]
        if method != "GET":
            self.writes.append((method, last, body))
        if "/contents/actions?ref=" in url:
            sha = url.rsplit("=", 1)[-1]
            return [{"name": "rivet-land", "sha": self.trees.get(sha, f"tree-{sha}")}]
        if url.endswith("/git/tags"):
            sha = f"note{len(self.notes)}"
            self.notes[sha] = {"object": {"sha": body["object"]}, "tagger": body["tagger"]}
            return {"sha": sha}
        if "/git/tags/" in url:
            return self.notes[last]
        if url.endswith("/git/refs"):
            self.refs[body["ref"].removeprefix("refs/tags/")] = body["sha"]
            return {}
        if last not in self.refs:
            raise missing()
        if method == "PATCH":
            self.refs[last] = body["sha"]
        return {"object": {"sha": self.refs[last]}}

    def note(self, commit, when):
        self.notes["was"] = {"object": {"sha": commit}, "tagger": {"date": f"{when:%Y-%m-%dT%H:%M:%SZ}"}}
        self.refs[tagsync.PREVIOUS] = "was"


def _sync(monkeypatch, mirror):
    monkeypatch.setattr(tagsync, "_call", mirror)
    return tagsync.sync(ACTION, "o/r", SHA, "t")


def test_the_tag_moves_onto_the_mirror_commit(monkeypatch):
    mirror = Mirror(OLD)
    assert "moved" in _sync(monkeypatch, mirror)
    assert ("PATCH", tagsync.TAG, {"sha": SHA, "force": True}) in mirror.writes


def test_a_current_tag_is_left_alone(monkeypatch):
    mirror = Mirror(SHA)
    assert "already" in _sync(monkeypatch, mirror)
    assert not mirror.writes


def test_a_missing_tag_is_created(monkeypatch):
    mirror = Mirror()
    assert "created" in _sync(monkeypatch, mirror)
    assert mirror.refs == {tagsync.TAG: SHA}


def test_an_unpublished_pin_never_moves_the_tag(monkeypatch):
    mirror = Mirror(OLD, on_pypi=False)
    assert "stays" in _sync(monkeypatch, mirror)
    assert not mirror.writes


def test_a_changed_action_keeps_the_version_before_it(monkeypatch):
    mirror = Mirror(OLD)
    _sync(monkeypatch, mirror)
    good, since = tagsync.previous("https://api.github.com/repos/o/r/git", "t")
    assert good == OLD
    assert datetime.now(UTC) - since < timedelta(minutes=1)


def test_a_mirror_that_did_not_change_the_action_keeps_nothing(monkeypatch):
    mirror = Mirror(OLD, trees={OLD: "same", SHA: "same"})
    assert "moved" in _sync(monkeypatch, mirror)
    assert tagsync.PREVIOUS not in mirror.refs, "the daily mirror must not restart the watch"


def test_two_quick_versions_still_lead_back_to_the_one_that_worked(monkeypatch):
    mirror = Mirror(OLD)
    mirror.note("c" * 40, datetime.now(UTC) - timedelta(hours=1))
    _sync(monkeypatch, mirror)
    assert tagsync.previous("https://api.github.com/repos/o/r/git", "t")[0] == "c" * 40


def test_a_version_that_ran_long_enough_becomes_the_one_to_go_back_to(monkeypatch):
    mirror = Mirror(OLD)
    mirror.note("c" * 40, datetime.now(UTC) - timedelta(days=3))
    _sync(monkeypatch, mirror)
    assert tagsync.previous("https://api.github.com/repos/o/r/git", "t")[0] == OLD


def test_the_tag_does_not_return_to_a_version_that_crashed(monkeypatch):
    bad = "d" * 40
    mirror = Mirror(OLD, trees={bad: "bad", SHA: "bad"})
    mirror.refs[tagsync.REJECTED] = bad
    assert "stays" in _sync(monkeypatch, mirror)
    assert not mirror.writes


def test_the_mirror_workflow_runs_the_sync_only_after_a_push():
    wf = (ROOT / ".github" / "workflows" / "mirror.yml").read_text()
    step = wf.split("Keep the rivet-land-v1 tag", 1)[1].split("- name:", 1)[0]
    assert "steps.push.outputs.pushed == 'true'" in wf.split("Keep the rivet-land-v1 tag", 1)[1]
    assert "rivet_land_tag_sync.py" in step
