# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The ``~/.local/bin/axi`` shim is checked, not just written.

A shim that execs a missing file, a file that cannot run, or an environment whose Python
cannot import Axiom fails later and far away, as a federation peer that "has no axi" or a
script that "has no identity key". ``axi install-shim`` (after writing) and ``axi dr`` (as one
of its rows) check three things and, on a failure, say what is wrong and the fix
(``axi install-shim --force --target <path>``):

1. the shim's target exists and is executable;
2. the Python that target runs on can import ``axiom.vega.identity.node_key`` (import only:
   no key has to exist).

When all is well they stay quiet: no extra line from ``install-shim``, and no row at all from
``dr`` on a computer without a shim.

Acceptance rows: AXPY-05 to AXPY-10, and AXPY-12.
"""

from __future__ import annotations

import sys
from pathlib import Path

from axiom.extensions.builtins.install import shim as shim_mod


def _target(tmp_path: Path, *, interpreter: str | None = None, name: str = "venv") -> Path:
    bin_dir = tmp_path / name / "bin"
    bin_dir.mkdir(parents=True)
    target = bin_dir / "axi"
    target.write_text(f"#!{interpreter or sys.executable}\nfrom axiom.axiom_cli import main\nmain()\n")
    target.chmod(0o755)
    return target


def _broken_python(tmp_path: Path) -> Path:
    py = tmp_path / "broken" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("#!/bin/sh\necho \"ModuleNotFoundError: No module named 'axiom'\" >&2\nexit 1\n")
    py.chmod(0o755)
    return py


def _shim(home: Path, target: Path) -> Path:
    path = home / ".local" / "bin" / "axi"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(shim_mod.SHIM_TEMPLATE.format(target=target))
    path.chmod(0o755)
    return path


def test_axpy_05_a_shim_whose_target_is_missing_says_so_with_the_fix(tmp_path):
    """AXPY-05: target missing -> a plain problem and the install-shim --force --target fix."""
    home = tmp_path / "home"
    missing = tmp_path / "gone" / "bin" / "axi"
    _shim(home, missing)
    health = shim_mod.check_shim(home_override=home)
    assert health.present and not health.ok
    assert str(missing) in health.problem and "does not exist" in health.problem
    assert "install-shim --force --target" in health.fix


def test_axpy_06_a_target_that_cannot_run_says_so(tmp_path):
    """AXPY-06: target exists but is not executable."""
    home = tmp_path / "home"
    target = _target(tmp_path)
    target.chmod(0o644)
    _shim(home, target)
    health = shim_mod.check_shim(home_override=home)
    assert not health.ok
    assert "not executable" in health.problem
    assert "install-shim --force --target" in health.fix


def test_axpy_07_a_python_that_cannot_import_axiom_says_so(tmp_path):
    """AXPY-07: the target's interpreter cannot import axiom.vega.identity.node_key."""
    home = tmp_path / "home"
    broken = _broken_python(tmp_path)
    _shim(home, _target(tmp_path, interpreter=str(broken)))
    health = shim_mod.check_shim(home_override=home)
    assert not health.ok
    assert str(broken) in health.problem
    assert "axiom.vega.identity.node_key" in health.problem
    assert "install-shim --force --target" in health.fix


def test_axpy_08_a_healthy_shim_passes_and_no_shim_is_not_a_finding(tmp_path):
    """AXPY-08: healthy shim -> ok; no shim at all -> not present, ok, and no dr row."""
    home = tmp_path / "home"
    assert shim_mod.check_shim(home_override=home).present is False
    assert shim_mod.shim_doctor_rows(home_override=home) == []

    _shim(home, _target(tmp_path))
    health = shim_mod.check_shim(home_override=home)
    assert health.present and health.ok, health.problem
    assert health.interpreter == Path(sys.executable)


def test_axpy_09_dr_carries_a_row_for_a_broken_shim(tmp_path, monkeypatch):
    """AXPY-09: ``axi dr`` lists the broken shim as a red row with the fix."""
    from axiom import axiom_cli

    home = tmp_path / "home"
    (home / ".axi").mkdir(parents=True)
    _shim(home, tmp_path / "gone" / "bin" / "axi")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(axiom_cli, "_setup_checks", lambda: [])
    monkeypatch.setattr(axiom_cli, "_brand_health_extras", lambda: [])
    rows = [r for r in axiom_cli._gather_diagnostics()["checks"] if r["name"] == "Command shim"]
    assert len(rows) == 1
    assert rows[0]["ok"] is False
    assert "install-shim --force --target" in rows[0]["fix"]


def test_axpy_10_install_shim_checks_after_writing(tmp_path, capsys, monkeypatch):
    """AXPY-10: install-shim says nothing extra when healthy, and fails with the fix when the
    target's Python cannot import Axiom."""
    from axiom.extensions.builtins.install import shim_cli

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))

    good = _target(tmp_path, name="good")
    assert shim_cli.main(["--target", str(good)]) == 0
    out = capsys.readouterr()
    assert out.err == ""
    assert [ln for ln in out.out.splitlines() if ln.strip() and "PATH" not in ln
            and "note:" not in ln and "Add it" not in ln and "echo" not in ln
            and "zshrc" not in ln] == [f"  wrote shim: {home / '.local' / 'bin' / 'axi'} -> {good}"]

    bad = _target(tmp_path, interpreter=str(_broken_python(tmp_path)), name="bad")
    rc = shim_cli.main(["--force", "--target", str(bad)])
    err = capsys.readouterr().err
    assert rc != 0
    assert "axiom.vega.identity.node_key" in err
    assert "install-shim --force --target" in err


def test_axpy_12_a_shim_pointing_at_a_shim_is_followed_and_a_shell_is_never_the_python(tmp_path):
    """AXPY-12: a wrapper that execs another wrapper is followed to the real Python; a loop,
    or a wrapper with no Python behind it, is a plain finding, never ``bash -c "import ..."``."""
    good = _target(tmp_path)
    inner = _shim(tmp_path / "inner_home", good)
    assert shim_mod.interpreter_of(inner) == Path(sys.executable)

    home = tmp_path / "home"
    _shim(home, inner)
    health = shim_mod.check_shim(home_override=home)
    assert health.ok, health.problem
    assert health.interpreter == Path(sys.executable)

    loop_home = tmp_path / "loop"
    loop = loop_home / ".local" / "bin" / "axi"
    _shim(loop_home, loop)  # execs itself
    health = shim_mod.check_shim(home_override=loop_home)
    assert not health.ok
    assert "cannot tell which Python" in health.problem
