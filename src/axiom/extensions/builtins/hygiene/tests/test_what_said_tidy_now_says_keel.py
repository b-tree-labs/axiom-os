# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The names that still said TIDY say KEEL, and nothing already out there breaks.

TIDY was retired into KEEL (ADR-230). The bus topics, the LLM-config variable,
the stale-draft label, the state directory and the extension's agent folder
carried the old name. Each is renamed; the ones that live outside the code
(a variable in someone's shell, a label on an open draft, files in a state
directory) keep working for one release.
"""

from __future__ import annotations

import json
import re
import warnings
from datetime import UTC, datetime
from pathlib import Path

HYGIENE = Path(__file__).resolve().parents[1]
SRC = HYGIENE.parents[3]

_OLD_TOPIC = re.compile(r"""["']tidy\.[a-z_]+""")


def _code_files():
    for path in sorted(SRC.rglob("*")):
        if path.suffix not in (".py", ".toml") or "tests" in path.parts or "__pycache__" in path.parts:
            continue
        yield path


# -- bus topics ---------------------------------------------------------------------------


def test_no_code_publishes_or_subscribes_to_a_tidy_topic():
    offenders = []
    for path in _code_files():
        for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if _OLD_TOPIC.search(line):
                offenders.append(f"{path.relative_to(SRC)}:{n}: {line.strip()}")
    assert not offenders, "\n".join(offenders)


def test_hygiene_hooks_listen_on_keel_topics():
    from axiom.infra.toml_compat import tomllib

    data = tomllib.loads((HYGIENE / "axiom-extension.toml").read_text(encoding="utf-8"))
    events = [e for p in data["extension"]["provides"] if p.get("kind") == "hook" for e in p["events"]]
    assert events and all(e.startswith("keel.") for e in events), events


def test_the_journal_files_keel_topics():
    from axiom.extensions.builtins.journal import lanes

    text = Path(lanes.__file__).read_text(encoding="utf-8")
    for topic in ("keel.escalation", "keel.vitals", "keel.pressure_critical", "keel.heartbeat"):
        assert f'"{topic}"' in text, topic


def test_herald_carries_keel_escalations():
    from axiom.extensions.builtins.notifications import agent_bridge

    text = Path(agent_bridge.__file__).read_text(encoding="utf-8")
    assert 'subject_pattern="keel.escalation"' in text
    assert 'actor="@keel"' in text


# -- the LLM-config variable ----------------------------------------------------------------


def test_the_new_llm_config_variable_wins(monkeypatch):
    from axiom.extensions.builtins.hygiene import classify

    monkeypatch.setenv("AXIOM_HYGIENE_LLM_CONFIG", "/new")
    monkeypatch.setenv("AXIOM_TIDY_LLM_CONFIG", "/old")
    assert classify.llm_config_dir() == "/new"


def test_the_old_llm_config_variable_still_works_and_says_it_is_deprecated(monkeypatch):
    from axiom.extensions.builtins.hygiene import classify

    monkeypatch.delenv("AXIOM_HYGIENE_LLM_CONFIG", raising=False)
    monkeypatch.setenv("AXIOM_TIDY_LLM_CONFIG", "/old")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert classify.llm_config_dir() == "/old"
    assert any("AXIOM_HYGIENE_LLM_CONFIG" in str(w.message) for w in caught)


# -- the stale-draft label and marker ---------------------------------------------------------


def test_new_notices_carry_the_keel_label_and_marker():
    from axiom.extensions.builtins.hygiene import github_reports as gr

    assert gr.NOTICE_LABEL == "keel/stale-notice"
    body = gr.notice_body(stale_days=7, now=datetime(2026, 12, 1, tzinfo=UTC))
    assert "keel-stale-notice" in body and "tidy" not in body


def test_a_draft_noticed_under_the_old_name_is_still_recognised():
    from axiom.extensions.builtins.hygiene import github_reports as gr

    old = {
        "body": "<!-- tidy-stale-notice -->\n<!-- tidy-noticed-at: 2026-11-20T00:00:00+00:00 -->\n\nx",
        "created_at": "2026-11-20T00:00:00Z",
    }
    assert gr.notice_posted_at([old]) == datetime(2026, 11, 20, tzinfo=UTC)
    assert not gr.has_activity_after([old], datetime(2026, 11, 19, tzinfo=UTC), updated_at=None)
    assert gr.is_notice_label("tidy/stale-notice") and gr.is_notice_label("keel/stale-notice")


# -- the state directory -----------------------------------------------------------------


def test_state_moves_from_the_tidy_directory_on_first_use(tmp_path):
    from axiom.extensions.builtins.hygiene.state import state_dir

    old = tmp_path / "agents" / "tidy"
    old.mkdir(parents=True)
    (old / "raci_state.json").write_text(json.dumps({"pending": [1]}))
    (old / "storage-audit.jsonl").write_text('{"a": 1}\n')

    new = state_dir(tmp_path)

    assert new == tmp_path / "agents" / "keel"
    assert json.loads((new / "raci_state.json").read_text()) == {"pending": [1]}
    assert (new / "storage-audit.jsonl").read_text() == '{"a": 1}\n'
    assert not old.exists()


def test_migration_never_overwrites_or_deletes(tmp_path):
    from axiom.extensions.builtins.hygiene.state import state_dir

    old = tmp_path / "agents" / "tidy"
    new = tmp_path / "agents" / "keel"
    old.mkdir(parents=True)
    new.mkdir(parents=True)
    (old / "raci_state.json").write_text("old")
    (old / "storage-rate.json").write_text("rate")
    (new / "raci_state.json").write_text("new")
    (new / "patterns.json").write_text("keel's own")

    state_dir(tmp_path)

    assert (new / "raci_state.json").read_text() == "new"
    assert (new / "patterns.json").read_text() == "keel's own"
    assert (new / "storage-rate.json").read_text() == "rate"
    # The one that could not move stays where it was, untouched.
    assert (old / "raci_state.json").read_text() == "old"


def test_every_hygiene_state_file_lives_under_keel(tmp_path):
    from axiom.extensions.builtins.hygiene import agency, storage_audit

    assert agency._rate_path(tmp_path).parent == tmp_path / "agents" / "keel"
    assert storage_audit.audit_path(tmp_path).parent == tmp_path / "agents" / "keel"


# -- the agent folder ---------------------------------------------------------------------


def test_the_agent_folder_is_keels():
    assert not (HYGIENE / "agents" / "tidy").exists()
    assert (HYGIENE / "agents" / "keel" / "policy.toml").is_file()
    from axiom.extensions.builtins.hygiene.agents.keel.discover import DiscoveredRepo  # noqa: F401


# -- safety controls set under the old name keep working --------------------------------------
#
# The guard derives its kill switch, dry-run and volume variables, and its pause
# sentinels, from the acting agent's name. An operator who set TIDY_*_DISABLE=1
# or paused TIDY must not lose that brake because the actions now run as KEEL.


def _keel_prune(candidates=(1, 2, 3)):
    from axiom.policy.agent_action_guard import AgentAction

    return AgentAction(agent="keel", op_class="git.branch.delete", name="prune_merged",
                       candidates=list(candidates))


def test_an_old_tidy_kill_switch_still_stops_keel(tmp_path, monkeypatch):
    from axiom.policy.agent_action_guard import guarded_act

    monkeypatch.setenv("TIDY_GIT_BRANCH_DELETE_DISABLE", "1")
    calls: list = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        decision = guarded_act(_keel_prune(), do_one=lambda c: (calls.append(c), True)[1],
                               state_dir=tmp_path)
    assert decision.proceed is False and decision.reason.startswith("hard_disable")
    assert calls == []


def test_an_old_tidy_volume_limit_still_applies_to_keel(tmp_path, monkeypatch):
    from axiom.policy.agent_action_guard import guarded_act

    monkeypatch.setenv("TIDY_GIT_BRANCH_DELETE_MAX_PER_TICK", "2")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        decision = guarded_act(_keel_prune(range(5)), do_one=lambda c: True, state_dir=tmp_path,
                               volume_mode="confirm")
    assert decision.proceed is False and "volume" in decision.reason


def test_a_pause_written_for_tidy_still_pauses_keel(tmp_path):
    from axiom.policy.agent_action_guard import guarded_act, pause_action

    pause_action(state_dir=tmp_path, agent="tidy", scope="all", by="@ben", reason="hold")
    calls: list = []
    decision = guarded_act(_keel_prune(), do_one=lambda c: (calls.append(c), True)[1],
                           state_dir=tmp_path)
    assert decision.proceed is False and calls == []
