# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Readings is instrument kind ``readings``, beside video, through the same door (RDG-016).

``instrument list`` shows a node's video sources and its readings instruments
together, and ``connector status`` lists them with every other connector.
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.acceptance("RDG-016")


def test_the_manifest_declares_the_kind_and_no_noun():
    from axiom.extensions.builtins import readings

    manifest = tomllib.loads(
        (Path(readings.__file__).parent / "axiom-extension.toml").read_text(encoding="utf-8")
    )
    assert manifest["instrument_kinds"] == [
        {"name": "readings", "entry": "axiom.extensions.builtins.readings.instrument:KIND"}
    ]
    provides = manifest["extension"].get("provides", [])
    assert not [p for p in provides if p.get("kind") == "cmd"], "the noun is instrument's"
    assert {"kind": "service", "name": "capture"}.items() <= next(
        p for p in provides if p.get("kind") == "service"
    ).items()


def test_instrument_list_shows_video_and_readings_together(state_dir, declare, monkeypatch):
    from axiom.extensions.builtins.instrument import registry
    from axiom.extensions.builtins.readings.connector import verify
    from axiom.extensions.builtins.readings.instrument import KIND
    from axiom.extensions.builtins.video.instrument import KIND as VIDEO

    declare()
    assert verify("meter-1", state_dir=state_dir).ok
    cat = registry.KindCatalog()
    cat.register(VIDEO)
    cat.register(KIND)
    monkeypatch.setattr(registry, "catalog", lambda *, refresh=False: cat)

    assert KIND.name == "readings" and KIND.yields == "readings"
    rows = KIND.list()
    assert [(r.kind, r.name, r.health) for r in rows] == [("readings", "meter-1", "ready")]
    assert "tcp_struct" in rows[0].detail
    status = KIND.status()
    assert status.ok and status.summary.startswith("1 instrument")


def test_connector_status_lists_readings_instruments(state_dir, declare):
    from axiom.extensions.builtins.readings import connector_status

    declare()
    rows = connector_status.rows(state_dir)
    assert [(r["connector"], r["kind"], r["source_kind"]) for r in rows] == [
        ("meter-1", "readings", "tcp_struct")
    ]


def test_the_kind_imports_nothing_heavy():
    import os
    import subprocess

    src = str(Path(__file__).resolve().parents[5])
    code = (
        "import sys\n"
        "from axiom.extensions.builtins.readings.instrument import KIND\n"
        "KIND.build_parser('axi instrument readings')\n"
        "print(sorted(m for m in ('numpy', 'cv2') if m in sys.modules))\n"
    )
    env = {**os.environ, "PYTHONPATH": src + os.pathsep + os.environ.get("PYTHONPATH", "")}
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=60
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "[]"
