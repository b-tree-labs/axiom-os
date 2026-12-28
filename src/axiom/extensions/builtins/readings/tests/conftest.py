# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Fixtures for the readings extension: a state directory, a sensor, its channel map, a declaration."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from .helpers import source_params, write_map
from .sensor import FakeSensor


@pytest.fixture(autouse=True)
def _no_receipt_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """Receipts off, as the repo's own suite runs: every capability call passes the
    authority gate, which otherwise probes the platform database for its receipt table."""
    monkeypatch.setenv("AXIOM_AUTHORITY_RECEIPTS", "off")


@pytest.fixture(autouse=True)
def _quick_verify(monkeypatch: pytest.MonkeyPatch) -> None:
    """A verify reads for a fraction of a second here, not for its few seconds."""
    from axiom.extensions.builtins.readings import connector

    monkeypatch.setattr(connector, "VERIFY_S", 0.3)


@pytest.fixture
def state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "state"
    path.mkdir()
    monkeypatch.setenv("AXI_STATE_DIR", str(path))
    return path


@pytest.fixture
def sensor() -> Iterator[FakeSensor]:
    found = FakeSensor()
    try:
        yield found
    finally:
        found.close()


@pytest.fixture
def channel_map(tmp_path: Path) -> Path:
    return write_map(tmp_path / "meter-v1.toml")


@pytest.fixture
def declare(state_dir: Path, sensor: FakeSensor, channel_map: Path) -> Callable[..., Any]:
    """Write a connector file for ``name`` against the sensor; keyword arguments override."""
    from axiom.extensions.builtins.readings.connector import ReadingsConnector, save

    def _declare(name: str = "meter-1", *, source: dict[str, Any] | None = None, **fields: Any):
        connector = ReadingsConnector(
            name=name,
            source=source or source_params(sensor),
            channel_map=str(fields.pop("channel_map", channel_map)),
            **fields,
        )
        save(connector, state_dir=state_dir, overwrite=True)
        return connector

    return _declare


@pytest.fixture
def ctx(state_dir: Path):
    from axiom.extensions.builtins.readings import skills
    from axiom.infra.skills import SkillContext, SkillRegistry

    registry = SkillRegistry()
    skills.bind(registry)
    return SkillContext(
        registry=registry, state_dir=state_dir, logger=logging.getLogger("test.readings")
    )


@pytest.fixture
def call(ctx):
    """Invoke a readings capability the way every surface does: through the gateway."""
    from axiom.infra.skill_dispatch import CLI_SURFACE, invoke_capability

    def _call(capability: str, **params: Any):
        return invoke_capability(ctx.registry, capability, params, ctx, surface=CLI_SURFACE)

    return _call


@pytest.fixture
def supervise(state_dir: Path) -> Iterator[Callable[..., Any]]:
    """Run supervisors in this process, fast, and stop every one when the test ends."""
    from axiom.extensions.builtins.readings.capture import InstrumentSupervisor

    made: list[InstrumentSupervisor] = []

    def _supervise(connector: Any, **kwargs: Any) -> InstrumentSupervisor:
        kwargs.setdefault("poll_s", 0.05)
        kwargs.setdefault("status_interval_s", 0.05)
        kwargs.setdefault("should_run", lambda: True)
        sup = InstrumentSupervisor(connector, state_dir=state_dir, **kwargs)
        made.append(sup)
        sup.start()
        return sup

    yield _supervise
    for sup in made:
        sup.stop(timeout=5)
