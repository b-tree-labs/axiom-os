# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Every ``<cli> instrument readings`` verb is a thin wrapper over skill ``readings.<verb>`` (RDG-015).

The verbs are video's. None prints readings: what reads them is a trigger. The reads
are MCP tools; the verbs that change a node's capture stay on its own command line.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.acceptance("RDG-015")

VERBS = (
    "add",
    "verify",
    "list",
    "status",
    "start",
    "stop",
    "diagnose",
    "install",
    "uninstall",
    "revoke",
    "events",
)
READS = {"list", "status", "diagnose", "events"}


def _manifest() -> str:
    from axiom.extensions.builtins.readings import skills

    return (Path(skills.__file__).parents[1] / "axiom-extension.toml").read_text(encoding="utf-8")


def test_the_verbs_are_videos():
    from axiom.extensions.builtins.readings.commands import cli

    assert tuple(cli.VERBS) == VERBS
    assert not {"read", "values", "show", "tail"} & set(cli.VERBS)


def test_every_verb_is_a_registered_declared_skill_and_the_reads_are_tools():
    from axiom.extensions.builtins.readings import skills
    from axiom.extensions.builtins.readings.commands import cli
    from axiom.extensions.builtins.readings.instrument import KIND
    from axiom.infra.skills import SkillRegistry

    registry = SkillRegistry()
    skills.bind(registry)
    declared = set(re.findall(r'^name = "(readings\.[a-z_]+)"$', _manifest(), re.M))
    for verb in cli.VERBS:
        skill = cli.skill_for(verb)
        assert skill == f"readings.{verb}" and skill in registry.list() and skill in declared
        spec = registry.specs()[skill]
        assert ("mcp" in spec.surfaces) == (verb in READS), verb
        assert spec.risk == ("read" if verb in READS else "reversible-write"), verb
    assert dict(KIND.skill_for_verb) == {v: cli.skill_for(v) for v in cli.VERBS}


@pytest.fixture
def acme():
    from axiom.infra import branding

    branding.register(branding.BrandingConfig(cli_name="acme", product_name="Acme"))
    try:
        yield
    finally:
        branding.reset()


def test_the_command_line_names_the_command_a_person_typed(acme, capsys, state_dir):
    from axiom.extensions.builtins.readings.commands import cli

    assert cli.main(["status"], prog="acme instrument readings") == 0
    assert "acme instrument readings add" in capsys.readouterr().out
    parser = cli.get_parser("acme instrument readings")
    help_text = parser.format_help()
    assert "acme instrument readings" in help_text
    add = next(a for a in parser._subparsers._group_actions[0].choices.items() if a[0] == "add")[1]
    flags = {o for action in add._actions for o in action.option_strings}
    assert {
        "--kind",
        "--host",
        "--port",
        "--format",
        "--fields",
        "--time",
        "--channel-map",
    } <= flags
