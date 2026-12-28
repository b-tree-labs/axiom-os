# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""RC-3: ``axi ext lint`` refuses a read skill named for a platform command, and warns on a shared one.

A read skill on the agent or MCP surface is listed in the chat "/" menu under its short name (the
part after the dot). The platform's commands always keep theirs, so ``myext.help`` would only ever
be ``/myext:help``: lint says so with the file and the fix (AEOS170). A short name another known
command has is a warning naming the namespaced forms people will see (AEOS171). The reserved list
is ``axiom/infra/reserved_commands.toml``, the file ``kit-check`` reads as well.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from axiom.cli.ext.commands.lint import lint_extension
from axiom.cli.ext.templates import scaffold as _scaffold
from axiom.infra import command_menu


@pytest.fixture
def ext(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(command_menu, "known_command_owners",
                        lambda: [("latest", "data.latest", command_menu.TIER_PLATFORM),
                                 ("hello", "other_ext.hello", command_menu.TIER_CONTRIBUTED)])
    _scaffold.create(tmp_path / "myext", name="myext", owner="b-tree-labs",
                     license="Apache-2.0", description="An extension")
    return tmp_path / "myext"


def _rename_skill(ext: Path, new: str) -> None:
    manifest = ext / "axiom-extension.toml"
    text = manifest.read_text()
    assert 'name = "myext.hello"' in text
    manifest.write_text(text.replace('name = "myext.hello"', f'name = "myext.{new}"'))


def _codes(findings, code):
    return [f for f in findings if f.code == code]


def test_RC_3_ext_lint_rejects_a_reserved_skill_name_with_the_file_and_the_fix(ext):
    _rename_skill(ext, "help")
    (finding,) = _codes(lint_extension(ext), "AEOS170")
    assert finding.severity == "error"
    assert "axiom-extension.toml" in finding.message
    assert "`help` is a platform command; choose another name" in finding.message + finding.remediation


def test_RC_3_ext_lint_warns_on_a_name_another_command_has(ext):
    findings = lint_extension(ext)  # the scaffold's own skill is "hello", which other_ext has too
    (finding,) = _codes(findings, "AEOS171")
    assert finding.severity == "warning"
    assert "other_ext.hello" in finding.message
    assert "/myext:hello" in finding.message and "/other_ext:hello" in finding.message
    _rename_skill(ext, "latest")
    (finding,) = _codes(lint_extension(ext), "AEOS171")
    assert "data.latest" in finding.message and "/myext:latest" in finding.message


def test_RC_3_a_unique_name_has_no_finding(ext):
    _rename_skill(ext, "greet")
    findings = lint_extension(ext)
    assert not _codes(findings, "AEOS170") and not _codes(findings, "AEOS171")


def test_RC_4_ext_lint_suggests_the_rename(ext):
    _rename_skill(ext, "help")
    (finding,) = _codes(lint_extension(ext), "AEOS170")
    assert "rename `help` to `myext-help` in myext/axiom-extension.toml" in finding.remediation
    _rename_skill_back = (ext / "axiom-extension.toml")
    _rename_skill_back.write_text(_rename_skill_back.read_text().replace('"myext.help"', '"myext.hello"'))
    (finding,) = _codes(lint_extension(ext), "AEOS171")
    assert "rename `hello` to `myext-hello` in myext/axiom-extension.toml" in finding.remediation
