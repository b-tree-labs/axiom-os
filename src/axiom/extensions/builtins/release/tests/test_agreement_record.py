# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``axi release agreement record``: the tool picks the owner's yes; text never comes from the caller."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

from axiom.extensions.builtins.release.agreement import cli, hook, store

from . import _agreement_helpers as h
from ._agreement_helpers import T0, minutes

PULL = {
    "headRefOid": "b" * 40,
    "headRefName": "feat/retry",
    "title": "feat(sync): add retry handling to the sync client",
    "files": [{"path": "src/sync/client.py"}, {"path": "src/sync/retry.py"}],
    "commits": [{"committedDate": (T0 + minutes(5)).strftime("%Y-%m-%dT%H:%M:%SZ")}],
}


def _log(tmp_path: Path, replies: list[str]) -> list[str]:
    rows = [h.assistant("Proposed: add retry handling to the sync client. Build it?", T0)]
    rows += [h.human(text, T0 + minutes(1 + i)) for i, text in enumerate(replies)]
    path = h.write_transcript(tmp_path / "projects" / "p" / "S1.jsonl", rows)
    return [
        hook.handle(h.hook_payload(row, path), state_dir=tmp_path, now=T0 + minutes(1 + i))
        for i, row in enumerate(rows[1:])
    ]


def test_picks_the_newest_yes_and_never_a_hold(tmp_path: Path):
    ids = _log(tmp_path, ["build it", "wait, hold off on that"])
    now = T0 + minutes(10)
    entry, why = cli.latest_yes(tmp_path, now=now)
    assert entry is None and "hold" in why
    ids = _log(tmp_path / "b", ["hold on", "yes, build it"])
    entry, _ = cli.latest_yes(tmp_path / "b", now=now)
    assert entry is not None and entry.id == ids[1]


def test_an_old_yes_is_not_chosen(tmp_path: Path):
    _log(tmp_path, ["build it"])
    entry, why = cli.latest_yes(tmp_path, now=T0 + timedelta(hours=25))
    assert entry is None and "24 hours" in why


def test_relayed_and_unclear_prompts_are_not_a_yes(tmp_path: Path):
    _log(tmp_path, ["what does this change do?"])
    entry, why = cli.latest_yes(tmp_path, now=T0 + minutes(10))
    assert entry is None and "yes" in why


def test_an_edited_log_yields_nothing(tmp_path: Path):
    _log(tmp_path, ["build it"])
    log = store.prompt_log_path(tmp_path)
    lines = log.read_text().splitlines()
    log.write_text(lines[0].replace("build it", "build it now") + "\n")
    entry, why = cli.latest_yes(tmp_path, now=T0 + minutes(10))
    assert entry is None and "edited" in why


def test_record_writes_a_pointer_with_scope_from_the_pull(tmp_path: Path, monkeypatch, capsys):
    ids = _log(tmp_path, ["build it"])
    monkeypatch.setattr(cli, "_read_pull", lambda repo, pr: PULL)
    monkeypatch.setattr(
        cli, "latest_yes", lambda *a, **k: (store.read_prompts(tmp_path).find(ids[0]), "")
    )
    code = cli.main(
        ["record", "--state-dir", str(tmp_path), "--repo", "o/n", "--pr", "7", "--format", "json"]
    )
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    rec = store.read_records(tmp_path)[0]
    assert rec.message_id == ids[0] == out["message_id"]
    assert rec.paths == ("src/sync/client.py", "src/sync/retry.py")
    assert rec.work == PULL["title"] and rec.head_sha == "b" * 40
    # An irreversible action is never inferred.
    assert rec.actions == ()


def test_record_names_an_action_only_when_asked(tmp_path: Path, monkeypatch):
    ids = _log(tmp_path, ["build it and tag it"])
    monkeypatch.setattr(cli, "_read_pull", lambda repo, pr: PULL)
    monkeypatch.setattr(
        cli, "latest_yes", lambda *a, **k: (store.read_prompts(tmp_path).find(ids[0]), "")
    )
    cli.main(
        ["record", "--state-dir", str(tmp_path), "--repo", "o/n", "--pr", "7", "--action", "tag"]
    )
    assert store.read_records(tmp_path)[0].actions == ("tag",)


def test_nothing_is_recorded_without_a_yes(tmp_path: Path, monkeypatch, capsys):
    _log(tmp_path, ["hmm, not sure"])
    monkeypatch.setattr(cli, "_read_pull", lambda repo, pr: PULL)
    code = cli.main(["record", "--state-dir", str(tmp_path), "--repo", "o/n", "--pr", "7"])
    assert code == 2 and store.read_records(tmp_path) == []
    assert "nothing recorded" in capsys.readouterr().err
