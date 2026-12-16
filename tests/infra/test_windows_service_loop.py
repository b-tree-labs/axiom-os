# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""On Windows a periodic service with a loop runs as one hidden loop started at logon.

Task Scheduler has no repeating trigger that runs a console program without showing its
window, and the provider ignored the interval entirely (one run per login). A service that
declares ``loop_module`` is started at logon as ``pythonw -m <module> --loop --interval N``.
"""

from __future__ import annotations

import logging
from pathlib import Path

import axiom.infra.services as services
from axiom.infra.services import ServiceDef, WindowsTaskProvider


class _Result:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = ""


def _loop_svc():
    return ServiceDef(name="background-service", binary="Axiom-Background-Service", args=[], env={},
                      interval_secs=30, loop_module="axiom.agents.background_service")


def _fake_python(tmp_path, monkeypatch, *, pythonw=True):
    py = tmp_path / "Scripts" / "python.exe"
    py.parent.mkdir(parents=True)
    py.write_text("")
    if pythonw:
        (py.parent / "pythonw.exe").write_text("")
    monkeypatch.setattr(services.sys, "executable", str(py))
    monkeypatch.setattr(services.shutil, "which", lambda n: str(tmp_path / "Scripts" / f"{n}.exe"))
    return py


def _capture(monkeypatch, query=_Result(1)):
    calls: list[list[str]] = []

    def run(cmd, *a, **k):
        calls.append(cmd)
        return query if cmd[:2] == ["schtasks", "/Query"] else _Result(0)

    monkeypatch.setattr(services.subprocess, "run", run)
    return calls


# W6
def test_a_periodic_loop_service_starts_a_hidden_loop_at_logon(tmp_path, monkeypatch):
    py = _fake_python(tmp_path, monkeypatch)
    calls = _capture(monkeypatch)
    assert WindowsTaskProvider().install(_loop_svc()) is True
    create = next(c for c in calls if c[:2] == ["schtasks", "/Create"])
    tr = create[create.index("/TR") + 1]
    assert str(Path(py).with_name("pythonw.exe")) in tr
    assert "-m axiom.agents.background_service --loop --interval 30" in tr
    assert create[create.index("/SC") + 1] == "ONLOGON" and "MINUTE" not in create
    assert "/RL" in create and "LIMITED" in create and "/F" in create


# W7
def test_without_pythonw_it_uses_python_and_says_a_window_will_show(tmp_path, monkeypatch, caplog):
    py = _fake_python(tmp_path, monkeypatch, pythonw=False)
    calls = _capture(monkeypatch)
    with caplog.at_level(logging.WARNING):
        assert WindowsTaskProvider().install(_loop_svc()) is True
    tr = next(c for c in calls if c[:2] == ["schtasks", "/Create"])
    assert str(py) in " ".join(tr)
    assert "pythonw" in caplog.text and "window" in caplog.text


# W8
def test_reinstalling_the_same_task_does_not_recreate_it(tmp_path, monkeypatch):
    py = _fake_python(tmp_path, monkeypatch)
    pyw = Path(py).with_name("pythonw.exe")
    existing = (f"<Command>{pyw}</Command>"
                "<Arguments>-m axiom.agents.background_service --loop --interval 30</Arguments>")
    calls = _capture(monkeypatch, query=_Result(0, existing))
    assert WindowsTaskProvider().install(_loop_svc()) is True
    assert not any(c[:2] == ["schtasks", "/Create"] for c in calls)


# W9
def test_the_background_service_declares_its_loop():
    from axiom.extensions.builtins.agents import cli

    mgr = cli._make_background_service_manager()
    assert mgr._svc.loop_module == "axiom.agents.background_service"
