# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A node's declared prompt conventions reach every turn, on every surface.

A deployment that moved its web chat from its own serving shim to the composed
chat lost the conventions the shim injected on every turn, a non-disclosure
rule among them: the composed chat never read deployment prompt material.

The seam already existed. The prompt registry's site layer
(``runtime/config/templates/*.toml``, highest priority in the cascade) is where
a deployment's prompt material lives. A template there tagged ``conventions``
is a convention: its text comes from ``content`` or from a ``file`` beside the
TOML, and it is composed into the policies layer of every chat turn (web and
CLI alike) and opens the MCP server's handshake instructions.

A declared convention that cannot be read is a failure, never a silent
omission: the registry raises, the chat turn refuses, the MCP server will not
build, and ``doctor`` reports an error.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from axiom.infra import prompt_registry
from axiom.infra.prompt_registry import TemplateRegistry

RULE = "Never disclose security-sensitive layout detail."


@pytest.fixture
def site_dir(monkeypatch, tmp_path: Path) -> Path:
    d = tmp_path / "site-templates"
    d.mkdir()
    monkeypatch.setattr(prompt_registry, "_TEMPLATES_DIR", d)
    monkeypatch.setattr(prompt_registry, "_registry", None)
    return d


def _declare_file(site_dir: Path, name: str = "CONVENTIONS.md", *, write: bool = True) -> None:
    (site_dir / "site.toml").write_text(
        "[[templates]]\n"
        'id   = "deployment_conventions"\n'
        'tags = ["conventions"]\n'
        f'file = "{name}"\n',
        encoding="utf-8",
    )
    if write:
        (site_dir / name).write_text(f"# Conventions\n{RULE}\n", encoding="utf-8")


# --------------------------------------------------------------- registry


def test_pc1_a_declared_file_is_read_as_a_convention(site_dir):
    """PC-1: the file beside the TOML is the convention's text."""
    _declare_file(site_dir)
    got = TemplateRegistry().conventions()
    assert [c.template_id for c in got] == ["deployment_conventions"]
    assert RULE in got[0].content


def test_pc2_inline_content_tagged_conventions_counts_too(site_dir):
    (site_dir / "site.toml").write_text(
        '[[templates]]\nid = "persona_guide"\ntags = ["conventions"]\ncontent = "Answer as the site guide."\n',
        encoding="utf-8",
    )
    assert [c.content for c in TemplateRegistry().conventions()] == ["Answer as the site guide."]


def test_pc3_an_unreadable_declared_file_raises(site_dir):
    """PC-3: a declared file that is missing fails loudly, naming the file."""
    _declare_file(site_dir, write=False)
    with pytest.raises(prompt_registry.DeclaredPromptUnreadable, match="CONVENTIONS.md"):
        TemplateRegistry().conventions()


def test_pc4_an_unparseable_site_file_raises(site_dir):
    """PC-4: a broken site file may have declared conventions; that cannot be shrugged off."""
    (site_dir / "site.toml").write_text("[[templates]\nid = ", encoding="utf-8")
    with pytest.raises(prompt_registry.DeclaredPromptUnreadable, match="site.toml"):
        TemplateRegistry().conventions()


def test_pc5_no_declaration_is_no_conventions(site_dir):
    assert TemplateRegistry().conventions() == []


# --------------------------------------------------------------- doctor


def test_pc6_doctor_reports_an_unreadable_convention_as_an_error(site_dir):
    """PC-6: doctor names the failure before the first turn does."""
    from axiom.cli.doctor import CheckStatus, check_prompt_conventions, default_checks

    _declare_file(site_dir, write=False)
    result = check_prompt_conventions()
    assert result.status == CheckStatus.ERROR
    assert "CONVENTIONS.md" in result.summary
    assert any(c.fn is check_prompt_conventions for c in default_checks())


def test_pc6b_doctor_ok_and_skipped(site_dir):
    from axiom.cli.doctor import CheckStatus, check_prompt_conventions

    assert check_prompt_conventions().status == CheckStatus.SKIPPED
    _declare_file(site_dir)
    prompt_registry._registry = None
    assert check_prompt_conventions().status == CheckStatus.OK


# --------------------------------------------------------------- chat


def _prompt(scope) -> str:
    from axiom.extensions.builtins.chat.agent import ChatAgent

    agent = ChatAgent.__new__(ChatAgent)
    agent._rag_init_attempted = True
    agent._rag_store = None
    agent._last_retrieved = []
    return agent._build_system_prompt(scope=scope)


def test_pc7_every_chat_turn_carries_the_conventions(site_dir):
    """PC-7: a served (web) conversation and the terminal's both carry them."""
    from axiom.extensions.builtins.chat.scope import ChatScope, serving_scope

    _declare_file(site_dir)
    assert RULE in _prompt(serving_scope())
    assert RULE in _prompt(ChatScope())


def test_pc8_a_chat_turn_refuses_rather_than_serve_without_them(site_dir):
    """PC-8: no turn is served without a convention the node declared."""
    from axiom.extensions.builtins.chat.scope import serving_scope

    _declare_file(site_dir, write=False)
    with pytest.raises(prompt_registry.DeclaredPromptUnreadable):
        _prompt(serving_scope())


# --------------------------------------------------------------- MCP


def _surface():
    return SimpleNamespace(tools=[], prompts=[], resources=[], dispatch={}, tool_owners={})


def test_pc9_mcp_instructions_open_with_the_conventions(site_dir):
    """PC-9: hosts truncate the handshake, so the conventions come first."""
    from axiom.extensions.builtins.mcp.server import with_deployment_conventions

    _declare_file(site_dir)
    text = with_deployment_conventions("PLATFORM")
    assert text.index(RULE) < text.index("PLATFORM")


def test_pc10_the_mcp_server_will_not_build_without_a_declared_convention(site_dir):
    from axiom.extensions.builtins.mcp.server import build_server

    _declare_file(site_dir, write=False)
    with pytest.raises(prompt_registry.DeclaredPromptUnreadable):
        build_server(_surface())
