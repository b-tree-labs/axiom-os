# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""TIDY is retired into KEEL (ADR-230): the crew has one node agent.

The `hygiene` capabilities keep working, KEEL's reaper still imports them, but
nobody is called TIDY any more: the roster does not list it, its tools carry
KEEL's tag, and a person who still types `@tidy` is answered by KEEL with one
line saying why, rather than told the agent does not exist.
"""

from __future__ import annotations

from axiom.agents.addressing import split_handle
from axiom.agents.delegation import delegate
from axiom.agents.roster import load_roster, owner_index
from axiom.extensions.builtins.connect.agent_router import discover_agents


class _Runner:
    def __init__(self):
        self.seen: list[dict] = []

    def run(self, request: str, *, persona: str, namespace: str, requester: str) -> str:
        self.seen.append({"request": request, "persona": persona, "namespace": namespace})
        return "the disk is fine"


def _builtins():
    from axiom.agents.roster import _builtins_root

    return discover_agents(root=_builtins_root())


def test_tidy_is_not_on_the_roster():
    handles = {r.handle for r in load_roster(builtins_only=True)}
    assert "tidy" not in handles
    assert "keel" in handles


def test_the_hygiene_tools_carry_keels_tag():
    idx = owner_index(load_roster(builtins_only=True))
    for tool in ("axiom_hygiene__status", "axiom_hygiene__reclaim"):
        owner = idx.owner_of(tool)
        assert owner is not None and owner.tag == "[KEEL]", (tool, owner)
    ext_tool = idx.owner_of("axiom_hygiene_ext__status", extension="hygiene")
    assert ext_tool is not None and ext_tool.tag == "[KEEL]"


def test_at_tidy_resolves_to_keel_with_the_retirement_note():
    roster = _builtins()
    addressed = split_handle("@tidy what is using the disk", known=set(roster))
    assert addressed.handle == "keel"
    assert addressed.typed == "tidy"
    assert addressed.note == "TIDY is retired; KEEL owns this."


def test_delegating_to_tidy_runs_keel_and_says_so():
    runner = _Runner()
    out = delegate("tidy", "what is using the disk", runner=runner, agents=_builtins())
    assert out.agent == "keel" and out.display == "KEEL"
    assert out.note == "TIDY is retired; KEEL owns this."
    assert runner.seen and "hygiene" in runner.seen[0]["namespace"].split(",")


def test_the_address_skill_relays_the_note(monkeypatch):
    from axiom.agents import delegation
    from axiom.extensions.builtins.agents.skills.address import address

    real = delegation.delegate
    monkeypatch.setattr(
        delegation, "delegate", lambda agent, request, **kw: real(agent, request, runner=_Runner(), **kw)
    )
    out = address({"message": "@tidy what is using the disk"})
    assert out.ok, out.value
    assert out.value["agent"] == "KEEL"
    assert out.value["typed"] == "tidy"
    assert out.value["note"] == "TIDY is retired; KEEL owns this."
