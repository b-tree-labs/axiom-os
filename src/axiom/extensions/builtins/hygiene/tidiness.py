# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""How eagerly KEEL clears finished work: one setting, three levels.

``hygiene.tidiness`` is ``cautious``, ``balanced`` (the default) or ``tidy``. It moves
the knobs a person would reasonably want to move together:

=============================================  ========  ========  ======
Knob                                           cautious  balanced  tidy
=============================================  ========  ========  ======
a finished worktree is removed after (hours)   168       24        6
worktrees removed per run                      3         5         20
removed ignored files kept for (days)          90        30        14
pushed work with no pull request is flagged    30 days   14 days   7 days
after
closed-with-a-reason and duplicate worktrees   ask       remove    remove
remote branches pruned                         no        yes       yes
a finished development lane is released        propose   yes       yes
its database is archived then dropped after    never     10 wkdys  3 wkdys
a leftover lane database no record names is    propose   adopted   adopted
=============================================  ========  ========  ======

A finished development lane (its checkout gone, or its branch landed) is released on
KEEL's heartbeat; that is reversible, the lane is claimed again in a second. Its database
waits out the grace period, counted in workdays (Monday to Friday, so a lane released on a
Friday keeps its database through the weekend), then is dumped, the dump is verified to hold every table, and
only then is it dropped. The dump is kept as long as any other archive (the retention row
above). A database the lane registry does not attribute to a released lane, the
platform's own database, and a database anything is connected to are never dropped.

What no level changes: only work proven landed is ever removed; everything removed
is archived first and can be restored; nothing is forced; branches an open pull
request uses, and anything a process is running from, are never touched. A
configuration file for one tool (the reaper's ``worktree-reap.json``) still wins
over the level for that tool.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

SETTING = "hygiene.tidiness"
LEVELS = ("cautious", "balanced", "tidy")
DEFAULT = "balanced"


@dataclass(frozen=True)
class Tidiness:
    level: str
    reap_min_age_hours: float
    reap_batch: int
    archive_retention_days: float
    idle_days: float
    #: Remove what the report calls a judgment call (a pull request closed with a
    #: stated reason, a spare copy of work held elsewhere). False asks a person.
    remove_judgment_calls: bool
    prune_remote_branches: bool
    #: Release a finished development lane, then archive and drop its database after
    #: ``lane_database_grace_workdays``. False only proposes (``axi hygiene reclaim``).
    release_finished_lanes: bool = False
    #: Counted in workdays (Monday to Friday): a Friday release is not dropped on Monday.
    lane_database_grace_workdays: int = 20
    #: Fixed at every level; here so a test can say so.
    only_landed_work: bool = True
    archive_first: bool = True
    note: str = ""


_PRESETS = {
    "cautious": Tidiness("cautious", 168.0, 3, 90.0, 30.0, False, False),
    "balanced": Tidiness("balanced", 24.0, 5, 30.0, 14.0, True, True,
                         release_finished_lanes=True, lane_database_grace_workdays=10),
    "tidy": Tidiness("tidy", 6.0, 20, 14.0, 7.0, True, True,
                     release_finished_lanes=True, lane_database_grace_workdays=3),
}


def preset(level: str) -> Tidiness:
    return _PRESETS[level]


def current(get: Callable[..., Any] | None = None) -> Tidiness:
    """The level this person chose (``axi settings set hygiene.tidiness <level>``)."""
    if get is None:
        try:
            from axiom.extensions.builtins.settings.store import SettingsStore

            get = SettingsStore().get
        except Exception:  # noqa: BLE001 - no settings store means the default
            return _PRESETS[DEFAULT]
    raw = str(get(SETTING, DEFAULT) or DEFAULT).strip().lower()
    if raw in _PRESETS:
        return _PRESETS[raw]
    return replace(
        _PRESETS[DEFAULT],
        note=f"{SETTING} = {raw!r} is not one of {', '.join(LEVELS)}; using {DEFAULT}",
    )


__all__ = ["DEFAULT", "LEVELS", "SETTING", "Tidiness", "current", "preset"]
