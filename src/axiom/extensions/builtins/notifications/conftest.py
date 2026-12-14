# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""HERALD tests never touch the developer's real config or state.

``axi notifications setup`` writes ``<config-dir>/herald.toml``. A test that
reaches that writer without redirecting the config directory would leave its
fixture values (a tenant id, a channel name) in the real file, where they
change what the developer's own node sends. Every test under this extension
therefore starts with the config and state directories pointed at a tmp dir.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _herald_config_is_never_the_real_one(tmp_path, monkeypatch):
    monkeypatch.setenv("AXIOM_CONFIG_DIR", str(tmp_path / "herald-config"))
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path / "herald-state"))
