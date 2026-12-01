# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""What the readings tests build and read: a channel map, a source's settings, the journal."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .sensor import CHANNELS, FIELDS, FORMAT, FakeSensor


def write_map(
    path: Path, channels: dict[str, str] | None = None, *, schema_ref: str = "test/meter-v1"
) -> Path:
    lines = [f'schema_ref = "{schema_ref}"', ""]
    for name, unit in (CHANNELS if channels is None else channels).items():
        lines += [f'[channel."{name}"]', f'unit = "{unit}"', 'role = "test"', ""]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def source_params(sensor: FakeSensor, **overrides: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "kind": "tcp_struct",
        "host": sensor.host,
        "port": sensor.port,
        "format": FORMAT,
        "fields": list(FIELDS),
        "time": "ts",
        "connect_timeout_s": 2,
    }
    params.update(overrides)
    return params


def journaled(state_dir: Path, name: str = "meter-1") -> list[Any]:
    """Every record in the instrument's journal, in the order written."""
    from axiom.extensions.builtins.readings.journal import read_all

    return read_all(state_dir, name)


__all__ = ["journaled", "source_params", "write_map"]
