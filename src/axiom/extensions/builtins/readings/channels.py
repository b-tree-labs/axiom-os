# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""What each channel is: the site's channel map, read as conformance reads it (RDG-003).

A channel map is the site's TOML file: ``schema_ref``, then ``[channel."<name>"]`` with
at least a ``unit``. Readings reads the schema, which becomes every record's
``schema_id``, and each channel's unit. Everything else in the file (role, derivation,
uncertainty, fault rules) belongs to its other readers.

**Coverage.** The channels a source yields must be exactly the map's: a channel the map
does not declare could not be conformed, and one the source does not yield would never
be read. Both are named, with the fix.
"""

from __future__ import annotations

import hashlib
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from .sources import InvalidSourceConfig


@dataclass(frozen=True)
class ChannelMap:
    path: Path
    schema_ref: str
    units: Mapping[str, str] = field(default_factory=dict)
    sha256: str = ""

    @property
    def channels(self) -> tuple[str, ...]:
        return tuple(self.units)


def _refuse(path: Path, why: str, fix: str) -> InvalidSourceConfig:
    return InvalidSourceConfig(f"channel map {path}: {why}", fix=fix, code="channel-map")


def read_channel_map(path: str | Path) -> ChannelMap:
    """The map at ``path``; :class:`InvalidSourceConfig` (code ``channel-map``) with the fix."""
    path = Path(path)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise _refuse(
            path,
            f"it cannot be read ({exc.strerror or exc})",
            f"point channel_map at the site's channel map; {path} is not one",
        ) from None
    try:
        doc = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise _refuse(path, f"it is not valid TOML ({exc})", f"fix {path}") from None
    schema = doc.get("schema_ref")
    if not isinstance(schema, str) or not schema.strip():
        raise _refuse(
            path,
            "it names no schema_ref, the schema every record it maps carries",
            f'add schema_ref = "<site>/<feed>-v1" at the top of {path}',
        )
    tables = doc.get("channel")
    if not isinstance(tables, Mapping) or not tables:
        raise _refuse(
            path,
            "it declares no channel",
            f'declare each channel as [channel."<name>"] with its unit in {path}',
        )
    units: dict[str, str] = {}
    for name, table in tables.items():
        unit = table.get("unit") if isinstance(table, Mapping) else None
        if not isinstance(unit, str) or not unit.strip():
            raise _refuse(
                path,
                f"channel {name!r} has no unit: a reading is a quantity with a unit",
                f'set unit = "<unit>" under [channel."{name}"] in {path} ("1" for a count or a ratio)',
            )
        units[str(name)] = unit.strip()
    return ChannelMap(
        path=path,
        schema_ref=schema.strip(),
        units=units,
        sha256=hashlib.sha256(raw).hexdigest(),
    )


def coverage(source_channels: Iterable[str], cmap: ChannelMap) -> list[str]:
    """Every way the source's channels and the map's differ, each with its fix; ``[]`` if none."""
    yielded = list(source_channels)
    declared = set(cmap.units)
    problems = [
        f"the reader yields {name!r}, which {cmap.path} does not declare. "
        f'Fix: declare it as [channel."{name}"] with its unit in {cmap.path}'
        for name in yielded
        if name not in declared
    ]
    problems += [
        f"{cmap.path} declares {name!r}, which the reader does not yield. "
        f"Fix: remove it from {cmap.path}, or add it to the reader's fields"
        for name in cmap.units
        if name not in set(yielded)
    ]
    return problems


def check_coverage(source_channels: Iterable[str], cmap: ChannelMap) -> None:
    """:class:`InvalidSourceConfig` (code ``channels``) naming every difference, or nothing."""
    problems = coverage(source_channels, cmap)
    if problems:
        message, _, fix = problems[0].partition(". Fix: ")
        rest = [p.partition(". Fix: ")[0] for p in problems[1:]]
        raise InvalidSourceConfig(
            "; ".join([message, *rest]),
            fix=fix
            if len(problems) == 1
            else "; ".join(p.partition(". Fix: ")[2] for p in problems),
            code="channels",
        )


__all__ = ["ChannelMap", "check_coverage", "coverage", "read_channel_map"]
