# Copyright (c) 2026 The University of Texas at Austin
# SPDX-License-Identifier: Apache-2.0

"""C1 — address any agent/subagent by name over a channel."""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.connect.agent_router import (
    discover_agents,
    parse_addressee,
    resolve_agent,
    suggest,
)


def test_discovers_builtin_agents_by_persona_convention():
    agents = discover_agents()
    # the personas that exist in this repo
    for name in ("axi", "keel", "triage"):
        assert name in agents, f"missing {name}"
    assert agents["axi"].display == "Axi"
    assert agents["keel"].display == "KEEL"
    assert agents["keel"].namespace == "keel"


_KNOWN = {"axi", "keel", "triage"}


@pytest.mark.parametrize("text,name,rest", [
    ("KEEL: prune the journal", "keel", "prune the journal"),
    ("TIDY: prune the journal", "keel", "prune the journal"),  # retired into KEEL (ADR-230)
    ("keel prune the journal", "keel", "prune the journal"),
    ("Axi, how are you?", "axi", "how are you?"),
    ("@TRIAGE what's degraded?", "triage", "what's degraded?"),
    ("what is the status of things", None, "what is the status of things"),
    ("ZORP: do a thing", None, "ZORP: do a thing"),  # unknown → default
])
def test_parse_addressee(text, name, rest):
    got_name, got_rest = parse_addressee(text, _KNOWN)
    assert got_name == name
    assert got_rest == rest


def test_resolve_default_is_axi_with_persona():
    r = resolve_agent(None)
    assert r.spec.name == "axi"
    assert r.persona  # axi/persona.md is non-empty
    assert r.tools == []  # no registry → no tools at C1


def test_resolve_named_agent_loads_its_persona():
    r = resolve_agent("keel")
    assert r.spec.display == "KEEL" and r.persona


def test_unknown_agent_raises_and_suggests():
    with pytest.raises(KeyError):
        resolve_agent("keal")
    assert "keel" in suggest("keal", _KNOWN)


def test_resolve_scopes_tools_to_namespace_when_registry_given():
    calls = {}

    class _FakeRegistry:
        pass

    # patch the projection to capture the namespace it's scoped to
    import axiom.extensions.builtins.chat.skill_tools as st
    orig = st.skills_to_tool_definitions
    st.skills_to_tool_definitions = lambda reg, *, namespace=None: (
        calls.setdefault("ns", []).append(namespace), [f"t:{namespace}"]
    )[1]
    try:
        r = resolve_agent("keel", registry=_FakeRegistry())
    finally:
        st.skills_to_tool_definitions = orig
    # Its own namespace first, then every namespace its manifest declares.
    assert calls["ns"][0] == "keel" and "hygiene" in calls["ns"]
    assert r.tools == [f"t:{ns}" for ns in calls["ns"]]
