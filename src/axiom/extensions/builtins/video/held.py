# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A label held over time: the rule ``reference-match`` and ``color-marker`` share.

spec-video §Design, ``reference-match``, *Over time* and *Events*. Each read frame gives
one thing a label or none (with its reasons). :class:`Held` turns those readings, on
the frames' own clock, into a state and the events a trigger writes: a label is
reported once it has held for ``dwell_s`` and left after ``leave_s`` without
agreement; a change is one episode (``started``, then ``ended`` under the same key);
a return to the same label is flagged and is not a change; and every thing writes a
heartbeat at least every ``heartbeat_s``, in every state.

What a trigger reads, and what its events say beyond this, is its own: :meth:`Held.step`
returns :class:`Said` items (a kind, an episode and the fields of the rule), and the
trigger turns each into a ``TriggerEvent`` with its own detail.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

#: The states the rule gives besides a label; no set may name a label with them.
CHANGING, UNKNOWN = "changing", "unknown"


@dataclass(frozen=True)
class Said:
    """One event the rule calls for: its kind, its episode and the rule's own fields."""

    kind: str
    episode: str
    extra: dict[str, Any] = field(default_factory=dict)


class Held:
    """One thing's label over time: its runs, its state and its keys."""

    def __init__(self, name: str, labels: Iterable[str]) -> None:
        self.name = name
        self.labels = tuple(labels)
        self.status = f"{name}-status-{uuid.uuid4().hex[:8]}"
        self.reported: str | None = None
        self.left = False
        self.run: str | None = None
        self.run_t = 0.0
        self.run_ts = ""
        self.agree_t = 0.0
        self.agree_ts = ""
        self.state = UNKNOWN
        self.since: str | None = None
        self.reasons: tuple[str, ...] = ()
        self.said_t: float | None = None
        self.change: str | None = None
        self.change_key: str | None = None
        self.change_from: str | None = None
        self.change_ts: str | None = None
        self.counts = {**{label: 0 for label in self.labels}, UNKNOWN: 0}
        self.changes = 0
        self.returned = 0

    def restart_run(self) -> None:
        """A new session, or a clock stepped back: what was seen before does not count."""
        self.run = None

    def clamp(self, t: float) -> None:
        """A clock stepped back: no clock of this thing is ahead of the frames'."""
        self.agree_t = min(self.agree_t, t)
        if self.said_t is not None:
            self.said_t = min(self.said_t, t)

    def step(
        self,
        t: float,
        ts: str,
        label: str | None,
        reasons: tuple[str, ...],
        *,
        dwell_s: float,
        leave_s: float,
        heartbeat_s: float,
        guards: tuple[str, ...],
        key: Callable[[str], str],
    ) -> list[Said]:
        """One reading at time ``t`` (``ts``): ``label``, or ``None`` with its ``reasons``.

        ``guards`` are the reasons that make a left label ``unknown`` rather than
        ``changing``; ``key`` makes a change's incident key from its episode.
        """
        observed = label or UNKNOWN
        self.counts[observed] = self.counts.get(observed, 0) + 1
        if self.said_t is None:
            self.said_t = t  # the heartbeat clock starts at the first reading
        if observed != self.run:
            self.run, self.run_t, self.run_ts = observed, t, ts
        if self.reported is not None and observed == self.reported:
            self.agree_t, self.agree_ts = t, ts
        before, last_seen = self.reported, self.agree_ts
        transition = first = left_now = False
        if label is not None and t - self.run_t >= dwell_s:
            if self.reported is None:
                transition = first = True
            elif label != self.reported or self.left:
                transition = True
            self.reported, self.left = label, False
            self.agree_t, self.agree_ts = t, ts
        elif self.reported is not None and not self.left and t - self.agree_t >= leave_s:
            self.left = left_now = True
        # The state, and since when.
        if self.reported is None:
            state, why = UNKNOWN, reasons or ("settling",)
        elif not self.left:
            state, why = self.reported, ()
        elif any(r in guards for r in reasons):
            state, why = UNKNOWN, reasons
        else:
            state, why = CHANGING, reasons
        if transition:
            self.since = self.run_ts
        elif state != self.state or self.since is None:
            self.since = ts
        self.state, self.reasons = state, tuple(why)

        said: list[Said] = []
        if transition and first:
            said.append(Said("occurred", self.status, {"first": True, "since": self.since}))
        elif transition:
            if self.change is None:  # reported before it was left: dwell_s < leave_s
                said.append(self._started(ts, before, last_seen, key))
            to = self.reported
            returned = self.change_from == to
            assert self.change is not None
            said.append(
                Said(
                    "ended",
                    self.change,
                    {
                        "from": self.change_from,
                        "to": to,
                        "since": self.since,
                        "started": self.change_ts,
                        "returned": returned,
                    },
                )
            )
            if returned:
                self.returned += 1
            else:
                self.changes += 1
            self.change = self.change_key = self.change_from = self.change_ts = None
        elif left_now and self.change is None:
            said.append(self._started(ts, self.reported, last_seen, key))
        elif t - self.said_t >= heartbeat_s:
            said.append(Said("occurred", self.status, {"heartbeat": True, "since": self.since}))
        if said:
            self.said_t = t
        return said

    def _started(
        self, ts: str, left: str | None, last_seen: str, key: Callable[[str], str]
    ) -> Said:
        self.change = f"{self.name}-{uuid.uuid4().hex[:8]}"
        self.change_key = key(self.change)
        self.change_from, self.change_ts = left, ts
        return Said("started", self.change, {"from": left, "last_seen": last_seen})


__all__ = ["CHANGING", "Held", "Said", "UNKNOWN"]
