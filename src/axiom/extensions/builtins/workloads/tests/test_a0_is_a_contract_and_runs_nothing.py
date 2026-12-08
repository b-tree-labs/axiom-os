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
    # Two adapters are declared: the test double and the container backend (A2).
    adapters = [p["entry"].rsplit(":", 1)[1] for p in provided if p["kind"] == "adapter"]
    assert adapters == ["FakeBackend", "ContainerBackend"]
    federation = ext.get("federation", {})
    for key in ("exposes_agents", "accepts_workloads", "shared_skills"):
        assert not federation.get(key)
    # Slice A1 added two skills that only read, and a schema for workloads and receipts.
    assert all(p.get("risk") == "read" for p in provided if p["kind"] == "skill")
    assert "schedules" not in MANIFEST


#: The contract's own modules. Later slices add modules that act; these stay pure.
CONTRACT_MODULES = (
    "__init__.py", "backend.py", "fallback.py", "fit.py", "forms.py", "functions.py", "kinds.py",
    "record.py", "adapters/__init__.py", "adapters/fake.py",
)


def test_a0_no_module_imports_anything_that_acts():
    sources = [ROOT / name for name in CONTRACT_MODULES]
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
