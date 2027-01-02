# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""RC-3: ``kit-check`` refuses a verb named for a platform command, and warns on a shared name.

A promoted verb is a command in the chat "/" menu under its own name. The platform's commands
(``/help``, ``/commands``, the held-question buttons) always keep theirs, so a verb named ``help``
would only ever be ``/<site>:help``; the author is told at the check, with the file and the fix,
not after promotion. A name another known command already has is a warning that says which
namespaced names people will see. The reserved list is ``axiom/infra/reserved_commands.toml``,
the one file ``axi ext lint`` reads as well.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from axiom.extensions.builtins.data_platform import kit
from axiom.extensions.builtins.data_platform.kit import check
from axiom.extensions.builtins.data_platform.kit import declarations as decl
from axiom.infra import command_menu


@pytest.fixture
def project(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(command_menu, "known_command_owners",
                        lambda: [("latest", "data.latest", command_menu.TIER_PLATFORM)])
    kit.init(tmp_path, "rig-site")
    return kit.load(tmp_path)


def _rename(project, name: str) -> None:
    path = project.root / "verbs" / "temperature_rise.toml"
    path.write_text(path.read_text().replace('name = "temperature_rise_by_day"', f'name = "{name}"'))


def test_RC_3_kit_check_rejects_a_reserved_name_with_the_file_and_the_fix(project):
    _rename(project, "help")
    problems = [p for p in decl.load(project).problems if "temperature_rise" in p]
    assert any("verbs/temperature_rise.toml" in p
               and "`help` is a platform command; choose another name" in p for p in problems), problems
    assert check.check_kit(project, isolation=False)["ok"] is False


def test_RC_3_kit_check_warns_on_a_name_another_command_has(project):
    _rename(project, "latest")
    assert [p for p in decl.load(project).problems if "temperature_rise" in p] == []
    notes = check.check_kit(project, isolation=False)["notes"]
    said = [n for n in notes if "verbs/temperature_rise.toml" in n and "latest" in n]
    assert said, notes
    assert "data.latest" in said[0] and "/rig-site:latest" in said[0]


def test_RC_3_the_reserved_list_is_one_data_file_both_checks_read():
    source = Path(command_menu.__file__).with_name("reserved_commands.toml")
    assert source.is_file()
    assert command_menu.pinned_reserved_names() >= {"help", "commands", "send-anyway", "local-only"}
    root = Path(command_menu.__file__).parents[1]
    # A copy of the list is a file quoting several reserved names it does not itself define; the
    # module that registers a command (``@command("/answer-on-site", ...)``) may name it.
    names = sorted(command_menu.pinned_reserved_names())

    def quoted(text: str) -> int:
        return sum(1 for n in names
                   if (f'"{n}"' in text or f"'{n}'" in text) and f'"/{n}"' not in text)

    copies = [p for p in root.rglob("*.py") if "tests" not in p.parts
              and quoted(p.read_text(encoding="utf-8")) >= 3]
    assert copies == [], f"the reserved list is copied into code: {copies}"
    # negative control: a literal list of reserved names is caught
    assert quoted(repr(names[:3])) >= 3


def test_RC_4_kit_check_suggests_the_rename_people_would_otherwise_see(project):
    _rename(project, "help")
    problems = [p for p in decl.load(project).problems if "temperature_rise" in p]
    assert any("rename `help` to `rig-site-help` in data/verbs/temperature_rise.toml" in p
               for p in problems), problems
    _rename(project, "help")  # no-op; the file now says help
    path = project.root / "verbs" / "temperature_rise.toml"
    path.write_text(path.read_text().replace('name = "help"', 'name = "latest"'))
    notes = check.check_kit(project, isolation=False)["notes"]
    assert any("rename `latest` to `rig-site-latest` in data/verbs/temperature_rise.toml" in n
               for n in notes), notes
