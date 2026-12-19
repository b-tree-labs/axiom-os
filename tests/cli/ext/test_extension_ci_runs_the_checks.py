# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""RC-5 and RC-6: an extension or kit repository runs the checks in its own pull requests.

Before this, neither ``axi ext init`` nor ``axi data kit-init`` wrote any CI, so a reserved-name
clash (or any lint error) surfaced only on a node. One composite action, ``actions/ext-check`` (the
same published-action mechanism RIVET's ``actions/rivet-land`` uses, because ``actions/`` is in the
public mirror and ``.github/workflows/`` is not), runs ``axi ext lint`` for an extension and
``axi data kit-check --static-only`` for a kit, failing on errors. One workflow template
(``axiom/cli/ext/templates/axiom-check.yml``) calls it on every push and pull request; both
scaffolds write that file, and an existing repository copies it.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from axiom.cli.ext.templates import scaffold as _scaffold
from axiom.extensions.builtins.data_platform import kit

REPO = Path(__file__).resolve().parents[3]
ACTION = REPO / "actions" / "ext-check" / "action.yml"
TEMPLATE = REPO / "src" / "axiom" / "cli" / "ext" / "templates" / "axiom-check.yml"


def _on(doc: dict) -> dict:
    return doc.get("on", doc.get(True))  # YAML 1.1 reads a bare `on:` key as True


def test_RC_5_the_workflow_runs_the_action_on_every_push_and_pull_request():
    doc = yaml.safe_load(TEMPLATE.read_text())
    assert {"push", "pull_request"} <= set(_on(doc))
    steps = [s for job in doc["jobs"].values() for s in job["steps"]]
    assert any(str(s.get("uses", "")).startswith("b-tree-labs/axiom-os/actions/ext-check@") for s in steps)


def test_RC_5_the_action_runs_ext_lint_and_kit_check_and_fails_on_errors():
    doc = yaml.safe_load(ACTION.read_text())
    assert doc["runs"]["using"] == "composite"
    script = "\n".join(str(s.get("run", "")) for s in doc["runs"]["steps"])
    assert "ext lint" in script and "kit-check --static-only" in script
    assert "set -e" in script or "exit 1" in script


def test_RC_5_ext_init_writes_the_one_workflow(tmp_path):
    _scaffold.create(tmp_path / "myext", name="myext", owner="b-tree-labs",
                     license="Apache-2.0", description="An extension")
    written = tmp_path / "myext" / ".github" / "workflows" / "axiom-check.yml"
    assert written.read_text() == TEMPLATE.read_text()


def test_RC_5_kit_init_writes_the_one_workflow_and_keeps_an_existing_one(tmp_path):
    kit.init(tmp_path, "rig-site")
    written = tmp_path / ".github" / "workflows" / "axiom-check.yml"
    assert written.read_text() == TEMPLATE.read_text()
    written.write_text("# mine\n")
    kit.init(tmp_path, "rig-site", force=True)
    assert written.read_text() == "# mine\n", "a repository's own workflow is never overwritten"


def test_RC_5_the_authoring_guide_says_how_an_existing_repo_gets_it_and_how_to_read_it():
    guide = (REPO / "docs" / "guides" / "build-your-first-extension.md").read_text()
    assert "axiom-check.yml" in guide and "AEOS170" in guide and "AEOS171" in guide


def test_RC_6_the_kit_docs_and_the_authoring_guide_state_the_rule():
    rule = "platform command"
    for doc in (
        REPO / "docs" / "guides" / "build-your-first-extension.md",
        REPO / "src/axiom/extensions/builtins/data_platform/kit/template/AGENTS.md",
        REPO / "src/axiom/extensions/builtins/data_platform/kit/template/README.md",
    ):
        text = doc.read_text()
        assert rule in text and "namespaced" in text, doc
