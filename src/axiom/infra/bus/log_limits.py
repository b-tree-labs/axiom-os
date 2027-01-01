# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The bus log's limits, derived from the node and overridable, each naming where it came from.

Four limits bound the node's bus log (``<state dir>/bus``, :mod:`axiom.infra.bus.durable_log`):

- ``max_bytes``: everything in ``bus/``, active file and archives. Derived as 1% of the
  filesystem the state dir is on, at least :data:`MAX_FLOOR` and at most :data:`MAX_CEILING`.
- ``file_bytes``: one file before it rolls. Derived as ``max_bytes / 16``, at most
  :data:`FILE_CEILING`; never more than a quarter of ``max_bytes`` from any source, because the
  cap keeps room for one active and one file being archived.
- ``retention_days``: how many days an archive is kept. Derived from the deployment environment,
  read as the rest of Axiom reads it (``AXIOM_ENVIRONMENT``, then ``ENVIRONMENT``, then
  ``development``; see ``features.flag_registry.get_environment``).
- ``min_free_bytes``: below this much free space on that filesystem the log stops writing.
  Derived as 2% of the filesystem, at least :data:`MIN_FREE_FLOOR`, at most :data:`MIN_FREE_CEILING`.

Each is taken from, in order: the env var (``AXIOM_BUS_LOG_MAX_BYTES``, ``..._FILE_BYTES``,
``..._RETENTION_DAYS``, ``..._MIN_FREE_BYTES``), the setting (``bus_log.max_bytes`` and so on),
then the derivation. A size may be written ``512K``, ``64M`` or ``2G``. Env vars are per process;
for one node-wide value use the setting.
"""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

KiB: Final[int] = 1024
MiB: Final[int] = 1024 * KiB
GiB: Final[int] = 1024 * MiB

MAX_FRACTION: Final[float] = 0.01
MAX_FLOOR: Final[int] = 64 * MiB
MAX_CEILING: Final[int] = 2 * GiB
FILE_DIVISOR: Final[int] = 16
FILE_CEILING: Final[int] = 64 * MiB
MIN_FREE_FRACTION: Final[float] = 0.02
MIN_FREE_FLOOR: Final[int] = 256 * MiB
MIN_FREE_CEILING: Final[int] = 4 * GiB
#: Retention days per deployment environment; anything else gets :data:`DEFAULT_RETENTION_DAYS`.
RETENTION_BY_ENVIRONMENT: Final[dict[str, int]] = {
    "production": 7, "prod": 7, "staging": 5, "stage": 5,
}  # fmt: skip
DEFAULT_RETENTION_DAYS: Final[int] = 3

ENV: Final[dict[str, str]] = {
    "max_bytes": "AXIOM_BUS_LOG_MAX_BYTES",
    "file_bytes": "AXIOM_BUS_LOG_FILE_BYTES",
    "retention_days": "AXIOM_BUS_LOG_RETENTION_DAYS",
    "min_free_bytes": "AXIOM_BUS_LOG_MIN_FREE_BYTES",
}
SETTING_PREFIX: Final[str] = "bus_log."

#: The filesystem probe; a module attribute so a test can give a fake filesystem.
disk_usage: Callable[[Any], Any] = shutil.disk_usage

_SIZE = re.compile(r"^\s*(\d+)\s*([kmgt]?)(i?b)?\s*$", re.I)
_UNITS = {"": 1, "k": KiB, "m": MiB, "g": GiB, "t": 1024 * GiB}


@dataclass(frozen=True)
class Limit:
    value: int
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {"value": self.value, "source": self.source}


@dataclass(frozen=True)
class Limits:
    max_bytes: Limit
    file_bytes: Limit
    retention_days: Limit
    min_free_bytes: Limit
    environment: str = ""
    filesystem_total: int | None = None
    filesystem_free: int | None = None

    @classmethod
    def explicit(cls, *, max_bytes: int, file_bytes: int, retention_days: int,
                 min_free_bytes: int) -> Limits:  # fmt: skip
        """Limits a caller names outright (tests, an embedding that knows better)."""
        if file_bytes > max_bytes // 4:
            raise ValueError("file_bytes must be at most a quarter of max_bytes")
        return cls(
            Limit(max_bytes, "argument"), Limit(file_bytes, "argument"),
            Limit(retention_days, "argument"), Limit(min_free_bytes, "argument"),
        )  # fmt: skip

    def to_dict(self) -> dict[str, Any]:
        return {
            "limits": {
                "max_bytes": self.max_bytes.to_dict(),
                "file_bytes": self.file_bytes.to_dict(),
                "retention_days": self.retention_days.to_dict(),
                "min_free_bytes": self.min_free_bytes.to_dict(),
            },
            "environment": self.environment,
            "filesystem": {"total_bytes": self.filesystem_total, "free_bytes": self.filesystem_free},
        }


def human(n: int | None) -> str:
    if n is None:
        return "unknown"
    for unit, size in (("GiB", GiB), ("MiB", MiB), ("KiB", KiB)):
        if n >= size:
            return f"{n / size:.1f} {unit}".replace(".0 ", " ")
    return f"{n} B"


def parse_size(raw: Any) -> int | None:
    """``123``, ``512K``, ``64MiB``, ``2G`` as bytes; ``None`` for anything else or below 1."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    match = _SIZE.match(str(raw or ""))
    if not match:
        return None
    value = int(match.group(1)) * _UNITS[match.group(2).lower()]
    return value if value > 0 else None


def environment(environ: Mapping[str, str] | None = None) -> tuple[str, str]:
    """The deployment environment and the variable it came from, the way Axiom reads it."""
    env = os.environ if environ is None else environ
    for name in ("AXIOM_ENVIRONMENT", "ENVIRONMENT"):
        value = (env.get(name) or "").strip().lower()
        if value:
            return value, name
    return "development", "default"


def probe(directory: Path) -> tuple[int | None, int | None]:
    """``(total, free)`` bytes of the filesystem ``directory`` is on (its nearest existing
    ancestor); ``(None, None)`` when it cannot be read."""
    path = Path(directory)
    while not path.exists() and path != path.parent:
        path = path.parent
    try:
        usage = disk_usage(path)
    except OSError:
        return None, None
    return int(usage.total), int(usage.free)


def _settings() -> Mapping[str, Any]:
    """The node's settings; empty when the settings store is not readable here."""
    try:
        from axiom.extensions.builtins.settings.store import SettingsStore

        return SettingsStore().all()
    except Exception:  # noqa: BLE001 - no settings store is "not set"
        return {}


def _clamp(value: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, value))


def resolve(
    directory: Path,
    *,
    environ: Mapping[str, str] | None = None,
    disk_usage: Callable[[Any], Any] | None = None,
    settings: Mapping[str, Any] | None = None,
) -> Limits:
    """The effective limits for a bus log in ``directory``; see the module doc for the order."""
    env = os.environ if environ is None else environ
    conf = _settings() if settings is None else settings
    if disk_usage is not None:
        try:
            usage = disk_usage(Path(directory) if Path(directory).exists() else Path(directory).parent)
            total, free = int(usage.total), int(usage.free)
        except OSError:
            total, free = None, None
    else:
        total, free = probe(Path(directory))

    def given(name: str, parse: Callable[[Any], int | None]) -> Limit | None:
        raw = env.get(ENV[name])
        if raw not in (None, ""):
            value = parse(raw)
            if value is not None:
                return Limit(value, f"env {ENV[name]}")
        raw = conf.get(SETTING_PREFIX + name)
        if raw not in (None, ""):
            value = parse(raw)
            if value is not None:
                return Limit(value, f"setting {SETTING_PREFIX}{name}")
        return None

    max_bytes = given("max_bytes", parse_size)
    if max_bytes is None:
        if total is None:
            max_bytes = Limit(MAX_FLOOR, "derived: filesystem size unknown, the floor")
        else:
            value = _clamp(int(total * MAX_FRACTION), MAX_FLOOR, MAX_CEILING)
            max_bytes = Limit(
                value,
                f"derived: 1% of the {human(total)} filesystem, floor {human(MAX_FLOOR)}, "
                f"ceiling {human(MAX_CEILING)}",
            )

    file_bytes = given("file_bytes", parse_size)
    if file_bytes is None:
        value = _clamp(max_bytes.value // FILE_DIVISOR, 1, FILE_CEILING)
        file_bytes = Limit(
            value, f"derived: max_bytes / {FILE_DIVISOR}, ceiling {human(FILE_CEILING)}"
        )
    if file_bytes.value > max_bytes.value // 4:
        file_bytes = Limit(
            max_bytes.value // 4, f"{file_bytes.source}; clamped to a quarter of max_bytes"
        )

    env_name, env_from = environment(env)
    retention = given("retention_days", lambda raw: parse_size(str(raw).strip()))
    if retention is None:
        days = RETENTION_BY_ENVIRONMENT.get(env_name, DEFAULT_RETENTION_DAYS)
        retention = Limit(days, f"derived: environment {env_name!r} ({env_from})")

    min_free = given("min_free_bytes", parse_size)
    if min_free is None:
        if total is None:
            min_free = Limit(MIN_FREE_FLOOR, "derived: filesystem size unknown, the floor")
        else:
            value = _clamp(int(total * MIN_FREE_FRACTION), MIN_FREE_FLOOR, MIN_FREE_CEILING)
            min_free = Limit(
                value,
                f"derived: 2% of the {human(total)} filesystem, floor {human(MIN_FREE_FLOOR)}, "
                f"ceiling {human(MIN_FREE_CEILING)}",
            )

    return Limits(max_bytes, file_bytes, retention, min_free, env_name, total, free)


__all__ = [
    "DEFAULT_RETENTION_DAYS",
    "ENV",
    "FILE_CEILING",
    "FILE_DIVISOR",
    "GiB",
    "KiB",
    "Limit",
    "Limits",
    "MAX_CEILING",
    "MAX_FLOOR",
    "MAX_FRACTION",
    "MIN_FREE_CEILING",
    "MIN_FREE_FLOOR",
    "MIN_FREE_FRACTION",
    "MiB",
    "RETENTION_BY_ENVIRONMENT",
    "environment",
    "human",
    "parse_size",
    "probe",
    "resolve",
]
