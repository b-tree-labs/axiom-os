# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``axi dr --python`` says which Python ``axi`` runs on, so no script has to guess.

A consumer's script guessed the interpreter as ``$(dirname "$(command -v axi)")/python``.
Where ``axi`` is the ``install-shim`` wrapper in ``~/.local/bin``, that names a file that does
not exist, and the script reported the failure as "this node has no identity key", sending
people to re-create an identity that was fine.

The contract other repositories call, and must not change:

- ``axi dr --python`` prints exactly one line, the absolute path of the interpreter ``axi``
  runs on, and exits 0.
- ``axi dr --python --json`` prints ``{"python": "<path>"}``.

The path is absolute, not symlink-resolved: a virtual environment's ``bin/python`` is a link
to the base interpreter, and the resolved path no longer sees the environment's packages.
The tests prove the printed interpreter can import Axiom, which is what a caller uses it for.

Acceptance rows: AXPY-01 to AXPY-04.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

_IMPORT = "import axiom.vega.identity.node_key"


def _run(argv: list[str], **kw) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["AXI_NO_SOURCE_WARNING"] = "1"
    return subprocess.run(argv, capture_output=True, text=True, timeout=180, env=env, **kw)


def _assert_usable_interpreter(path: str) -> None:
    assert os.path.isabs(path), path
    assert Path(path).is_file(), path
    probe = _run([path, "-c", _IMPORT])
    assert probe.returncode == 0, probe.stderr


def test_axpy_01_dr_python_prints_one_absolute_usable_interpreter_line():
    """AXPY-01: one line, absolute, exit 0, and that interpreter imports Axiom."""
    res = _run([sys.executable, "-m", "axiom.axiom_cli", "dr", "--python"])
    assert res.returncode == 0, res.stderr
    lines = res.stdout.splitlines()
    assert len(lines) == 1, res.stdout
    assert lines[0] == os.path.abspath(sys.executable)
    _assert_usable_interpreter(lines[0])


def test_axpy_02_dr_python_json_prints_the_python_key():
    """AXPY-02: ``--json`` prints ``{"python": "<path>"}`` and nothing else."""
    res = _run([sys.executable, "-m", "axiom.axiom_cli", "dr", "--python", "--json"])
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload == {"python": os.path.abspath(sys.executable)}


def test_axpy_03_dr_python_through_an_install_shim_wrapper(tmp_path):
    """AXPY-03: launched through the bash wrapper ``install-shim`` writes, the answer is the
    environment's interpreter, not a ``python`` beside the wrapper (which does not exist)."""
    from axiom.extensions.builtins.install.shim import SHIM_TEMPLATE

    venv_axi = Path(sys.executable).parent / "axi"
    if not (venv_axi.is_file() and os.access(venv_axi, os.X_OK)):
        pytest.skip("this environment has no axi console script beside its python")
    local_bin = tmp_path / ".local" / "bin"
    local_bin.mkdir(parents=True)
    shim = local_bin / "axi"
    shim.write_text(SHIM_TEMPLATE.format(target=venv_axi))
    shim.chmod(0o755)

    res = _run([str(shim), "dr", "--python"])
    assert res.returncode == 0, res.stderr
    lines = res.stdout.splitlines()
    assert len(lines) == 1, res.stdout
    assert not (local_bin / "python").exists()
    assert Path(lines[0]).parent != local_bin
    _assert_usable_interpreter(lines[0])


def test_axpy_04_the_answer_is_a_registered_skill(tmp_path):
    """AXPY-04: the logic is the ``doctor.python`` skill (ADR-056); the flag only renders it."""
    from axiom.extensions.builtins.install_health import skills as ih
    from axiom.infra.skill_dispatch import CLI_SURFACE, invoke_capability
    from axiom.infra.skills import SkillContext, SkillRegistry

    reg = SkillRegistry()
    ih.bind(reg)
    assert reg.has("doctor.python")
    ctx = SkillContext(registry=reg, state_dir=tmp_path, logger=logging.getLogger("t"))
    res = invoke_capability(reg, "doctor.python", {}, ctx, surface=CLI_SURFACE)
    assert res.ok, res.errors
    assert res.value["python"] == os.path.abspath(sys.executable)
