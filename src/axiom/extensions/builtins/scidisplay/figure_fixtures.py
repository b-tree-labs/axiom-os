# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Which channels are test fixtures, by a pattern list the install declares.

A site's simulator or test producer writes channels a reader usually does not want on a
chart. Which ones they are is the site's knowledge, so the platform names none: an install
declares glob patterns over ``feed:channel`` in the ``charts.fixture_patterns`` setting, and
a figure hides matching channels by default, says which, and shows them on request. With no
patterns declared nothing is a fixture and nothing is hidden.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from fnmatch import fnmatchcase

#: How a figure treats fixture channels: hide them (the default), draw them too, or only them.
FIXTURE_MODES = ("exclude", "include", "only")


def declared_patterns() -> list[str]:
    """The install's fixture patterns (``charts.fixture_patterns``); none when unset."""
    try:
        from axiom.extensions.builtins.settings.store import SettingsStore

        value = SettingsStore().get("charts.fixture_patterns", [])
    except Exception:  # noqa: BLE001 - no settings means no fixtures, never a failed figure
        return []
    if isinstance(value, str):
        value = [p for p in value.split(",")]
    return [str(p).strip() for p in (value or []) if str(p).strip()]


def is_fixture(feed: str, channel: str, patterns: Iterable[str]) -> bool:
    ref = f"{feed}:{channel}"
    return any(fnmatchcase(ref, p) or fnmatchcase(feed, p) for p in patterns)


def split(refs: Sequence[tuple[str, str]], patterns: Sequence[str], mode: str
          ) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """``(kept, withheld)`` for ``mode``. Raises ValueError for an unknown mode."""
    if mode not in FIXTURE_MODES:
        raise ValueError(f"fixtures must be one of {', '.join(FIXTURE_MODES)}, got {mode!r}")
    if mode == "include" or not patterns:
        return list(refs), []
    want_fixtures = mode == "only"
    kept = [r for r in refs if is_fixture(*r, patterns) is want_fixtures]
    return kept, [r for r in refs if r not in kept]


__all__ = ["FIXTURE_MODES", "declared_patterns", "is_fixture", "split"]
