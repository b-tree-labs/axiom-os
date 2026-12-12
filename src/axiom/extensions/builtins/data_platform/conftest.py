# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Test config for the data platform."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True, scope="session")
def _kit_code_has_a_process():
    """A runner with no sandbox runtime still runs the kit rows (see ``tests/_kit_sandbox.py``).

    For the whole session: a module's own fixture (a kit tried once for every row) is set up
    before any per-test fixture, and it needs the same process.
    """
    from tests._kit_sandbox import kit_code_has_a_process

    with pytest.MonkeyPatch.context() as monkeypatch:
        kit_code_has_a_process(monkeypatch)
        yield
