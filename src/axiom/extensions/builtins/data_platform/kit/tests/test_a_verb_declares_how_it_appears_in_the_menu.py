# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A verb says how it appears in the chat "/" menu with an optional ``[menu]`` table.

One convention for every contributed command (``axiom.infra.command_menu``): ``label`` (the
menu's title), ``group`` (the heading it is listed under) and one ``example``, a one-line
``{ title, params }`` table naming only the verb's declared parameters. The template ships one,
``kit-scaffold verb`` and ``starter`` write one, and ``kit-check`` reports a bad one with the file
and the fix. Nothing here needs a database.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from axiom.extensions.builtins.data_platform import kit
from axiom.extensions.builtins.data_platform.kit import declarations as decl


@pytest.fixture
def project(tmp_path: Path):
    kit.init(tmp_path, "rig-site")
    return kit.load(tmp_path)


def _verb(project, name: str):
    return next(v for v in decl.load(project).verbs if v.name == name)


def test_the_template_verb_declares_its_menu_and_passes_the_check(project):
    verb = _verb(project, "temperature_rise_by_day")
    assert verb.menu["label"] and verb.menu["group"]
    assert set(verb.menu["example"]["params"]) <= set(verb.params)
    assert [p for p in decl.load(project).problems if "temperature_rise" in p] == []


def test_a_scaffolded_verb_writes_a_menu_the_check_accepts(project):
    (rel,) = kit.scaffold_contribution(project, "verb", "hourly_peak")
    assert "[menu]" in (project.root / rel).read_text()
    verb = _verb(project, "hourly_peak")
    assert verb.menu["label"] == "Hourly peak"
    assert set(verb.menu["example"]["params"]) <= set(verb.params)
    # The scaffold still fails on its empty description, and only on that.
    problems = [p for p in decl.load(project).problems if "hourly_peak" in p]
    assert problems and all("description" in p for p in problems), problems


def test_a_verb_with_no_menu_is_still_valid(project):
    path = project.root / "verbs" / "temperature_rise.toml"
    text = path.read_text()
    path.write_text(text[: text.index("[menu]")])
    assert _verb(project, "temperature_rise_by_day").menu == {}
    assert [p for p in decl.load(project).problems if "temperature_rise" in p] == []


@pytest.mark.parametrize(("menu", "said"), [
    ('[menu]\ncolour = "red"\n', "menu.colour is not a menu key"),
    ('[menu]\nlabel = ""\n', "menu.label"),
    ('[menu]\ngroup = 3\n', "menu.group"),
    ('[menu]\nexample = "since 1 Nov"\n', "menu.example"),
    ('[menu]\nexample = { title = "x", params = { until = "2026-11-02" } }\n',
     "menu.example.params names until"),
])
def test_a_bad_menu_is_reported_with_its_file_and_the_fix(project, menu, said):
    path = project.root / "verbs" / "temperature_rise.toml"
    text = path.read_text()
    path.write_text(text[: text.index("[menu]")] + menu)
    problems = [p for p in decl.load(project).problems if "temperature_rise" in p]
    assert problems, "a bad [menu] must not pass kit-check"
    assert any(said in p and "verbs/temperature_rise.toml" in p for p in problems), problems
