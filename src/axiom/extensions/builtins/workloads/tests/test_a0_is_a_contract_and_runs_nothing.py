# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Slice A0 of the workloads extension is a contract: a manifest, types and pure functions."""

from __future__ import annotations

import ast
import tomllib
from pathlib import Path

import axiom.extensions.builtins.workloads as workloads

ROOT = Path(workloads.__file__).parent
MANIFEST = tomllib.loads((ROOT / "axiom-extension.toml").read_text())

#: Modules whose import would mean this slice does something: starts a process, opens a
#: connection, reads the node's state or its database.
FORBIDDEN = {
    "subprocess", "socket", "http", "urllib", "requests", "httpx", "asyncio", "threading",
    "multiprocessing", "sqlite3", "sqlalchemy", "os", "shutil", "pathlib", "time",
}

#: Slice A2 adds the modules that act (the container backend and its probe). Each may import
#: only what is listed for it; every other module is still held to the list above.
ACTING = {
    "adapters/container.py": {"subprocess", "os", "threading"},
    "probe.py": {"time"},
}


def test_a0_the_manifest_is_built_in_and_named_workloads():
    ext = MANIFEST["extension"]
    assert ext["name"] == "workloads" and ext["builtin"] is True


def test_a0_the_manifest_exposes_nothing_to_peers_and_runs_nothing():
    ext = MANIFEST["extension"]
    provided = ext.get("provides", [])
    # The one block AEOS section 6.2 requires is the test double of the backend interface.
    adapters = [p["entry"].rsplit(":", 1)[1] for p in provided if p["kind"] == "adapter"]
    assert adapters == ["FakeBackend", "ContainerBackend"]
    federation = ext.get("federation", {})
    for key in ("exposes_agents", "accepts_workloads", "shared_skills"):
        assert not federation.get(key)
    assert not ext.get("mcp", {}).get("enabled")
    assert "database" not in MANIFEST and "schedules" not in MANIFEST


def test_a0_no_module_imports_anything_that_acts():
    sources = [p for p in ROOT.rglob("*.py") if "tests" not in p.relative_to(ROOT).parts]
    assert len(sources) >= 8
    for path in sources:
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            for name in names:
                allowed = ACTING.get(path.relative_to(ROOT).as_posix(), set())
                top = name.split(".")[0]
                assert top not in FORBIDDEN - allowed, f"{path.name} imports {name}"


def test_a0_the_public_api_is_declared_and_resolves():
    for name in workloads.__all__:
        assert hasattr(workloads, name), name
    assert len(set(workloads.__all__)) == len(workloads.__all__)


def test_a0_the_extension_documents_itself():
    spec = (ROOT / "docs" / "spec.md").read_text()
    for heading in ("What A0 contains", "What A0 does not contain"):
        assert heading in spec
