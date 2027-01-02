# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Batch landings: let main's run finish, then land everything ready in one pass (#2366).

The default branch's concurrency group keeps one run going and one waiting. A merge that
arrives while a run is going replaces the waiting one, so the heads in between never get a
result of their own and show as cancelled (``ci_health/head.py``). Landing one pull request
per green check keeps main in that state: the run that is going describes an older head,
and the current head waits.

``decide`` is the rule, and it is pure. It only ever adds a reason to wait: a pull request
that today's rules hold is not in ``landable`` and is never landed by this.

* Off (the default): land, as before.
* Main's state unknown or not read: land, as before.
* Main red: nothing to add; the red-main gate stands before the actor and already decided.
* Main's head run is running and younger than ``main_run_minutes``: hold, with the reason
  code ``batch-wait``, unless ``max_waiting`` pull requests are ready or one has been ready
  for ``max_wait_minutes``. Either limit lands the whole batch, so nothing piles up.
* A head RIVET landed less than ``settle_minutes`` ago with no run registered yet: hold,
  because that run is about to start.
* Otherwise: land every ready pull request in this pass, back to back.

The wait is bounded three ways: the run finishing, the run's age limit, and the two
pile-up limits. Not here: reading the forge (``ci_health.main_state``), the landing itself
(``lander.actor``), and the default branch's concurrency setting, which is the workflow's.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # the lander's config imports this module, and ci_health imports the lander
    from axiom.extensions.builtins.release.ci_health.main_state import MainState

#: ``ci_health.main_state``'s states, by value (a test pins them to that module's).
RUNNING, RED, NO_CONCLUSIVE_RUN, UNKNOWN = "running", "red", "no conclusive run", "unknown"

#: The hold's reason code in the decision ledger.
BATCH_WAIT = "batch-wait"
#: How the hold's reason text starts (``decisions._HOLD_PREFIX`` maps it to the code).
REASON_PREFIX = "batch wait"


@dataclass(frozen=True)
class BatchPolicy:
    """``[batch_landing]`` in the lander config. Off unless a repository turns it on."""

    enabled: bool = False
    #: A head run younger than this is given time to finish. Past it, landing resumes.
    main_run_minutes: float = 45
    #: This many ready pull requests land without waiting.
    max_waiting: int = 5
    #: A pull request ready for this long lands the batch without waiting.
    max_wait_minutes: float = 120
    #: After a landing, how long a head with no run yet counts as "its run is about to start".
    settle_minutes: float = 5


@dataclass(frozen=True)
class Waiting:
    """One pull request today's rules would land now, and since when it has been ready."""

    number: int
    since: datetime | None = None


@dataclass(frozen=True)
class BatchDecision:
    land: bool
    #: The pull requests to land in this pass, in landing order. Empty on a hold.
    batch: tuple[int, ...] = ()
    #: ``batch-wait`` on a hold, else empty.
    reason_code: str = ""
    #: The hold in words, starting with ``REASON_PREFIX``. Empty when landing.
    reason: str = ""
    #: Why it lands now: ``off``, ``main-unreadable``, ``main-red``, ``main-idle``,
    #: ``main-run-old``, ``count-limit``, ``age-limit`` or ``nothing-ready``.
    basis: str = ""
    #: The latest moment the wait ends on its own. None when landing.
    until: datetime | None = None

    def to_dict(self) -> dict:
        return {
            "land": self.land,
            "batch": list(self.batch),
            "reason_code": self.reason_code,
            "reason": self.reason,
            "basis": self.basis,
            "until": self.until.isoformat() if self.until else None,
        }


def _land(landable: Sequence[Waiting], basis: str) -> BatchDecision:
    return BatchDecision(True, tuple(item.number for item in landable), basis=basis)


def _hold(what: str, until: datetime) -> BatchDecision:
    reason = (
        f"{REASON_PREFIX}: {what}; RIVET lands this with the other ready pull requests when that "
        f"run finishes, and by {until:%H:%M} UTC at the latest"
    )
    return BatchDecision(False, (), BATCH_WAIT, reason, until=until)


def decide(
    main: MainState | None,
    landable: Sequence[Waiting],
    *,
    policy: BatchPolicy,
    now: datetime,
    last_landed_at: datetime | None = None,
) -> BatchDecision:
    """Land the ready pull requests now as one batch, or hold them with a reason."""
    landable = list(landable)
    if not policy.enabled:
        return _land(landable, "off")
    if main is None or main.state == UNKNOWN:
        return _land(landable, "main-unreadable")
    if not landable:
        return _land(landable, "nothing-ready")
    if main.state == RUNNING:
        if main.age_minutes >= policy.main_run_minutes:
            return _land(landable, "main-run-old")
        until = now + timedelta(minutes=policy.main_run_minutes - main.age_minutes)
        what = f"main's run on {main.sha[:7] or 'its head'} is still running"
    elif (
        main.state == NO_CONCLUSIVE_RUN
        and not main.run_id
        and last_landed_at is not None
        and now - last_landed_at < timedelta(minutes=policy.settle_minutes)
    ):
        until = last_landed_at + timedelta(minutes=policy.settle_minutes)
        what = f"main's run on {main.sha[:7] or 'its head'} is about to start"
    else:
        # Green, no conclusive run, or red (which the red-main gate has already decided).
        return _land(landable, "main-red" if main.state == RED else "main-idle")
    if len(landable) >= policy.max_waiting:
        return _land(landable, "count-limit")
    oldest = min((item.since for item in landable if item.since is not None), default=None)
    if oldest is not None and now - oldest >= timedelta(minutes=policy.max_wait_minutes):
        return _land(landable, "age-limit")
    return _hold(what, until)


def report_row(decision: BatchDecision | None, numbers: Sequence[int]) -> dict[str, Any] | None:
    """The report's ``batch_wait`` row: who waits and the sentence for their note. None when landing."""
    if decision is None or decision.land or not numbers:
        return None
    text = decision.reason[len(REASON_PREFIX) + 2 :] if decision.reason.startswith(REASON_PREFIX) else decision.reason
    return {
        "numbers": [int(n) for n in numbers],
        "reason_code": decision.reason_code,
        "sentence": text[:1].upper() + text[1:] + ".",
        "until": decision.until.isoformat() if decision.until else None,
    }


__all__ = ["BATCH_WAIT", "REASON_PREFIX", "BatchDecision", "BatchPolicy", "Waiting", "decide", "report_row"]
