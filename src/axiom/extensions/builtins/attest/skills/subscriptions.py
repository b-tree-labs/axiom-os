# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``attest.subscriptions``: each log subscription's cursor and lag, and ``attest.subscriptions_tick``,
the delivery the schedule runs (ADR-292 D6)."""

from __future__ import annotations

from typing import Any

from axiom.infra.skills import SkillResult

from .. import subscriptions


def status(params: dict[str, Any], ctx: Any = None) -> SkillResult:
    rows = subscriptions.status()
    if params.get("subscription"):
        rows = [r for r in rows if r["subscription"] == params["subscription"]]
    return SkillResult(ok=True, value={"subscriptions": rows})


_service: subscriptions.SubscriptionService | None = None


def _the_service() -> subscriptions.SubscriptionService:
    """One service per process, so its lease is held across ticks."""
    global _service
    if _service is None:
        import socket

        from axiom.extensions.builtins.schedule.lease import LeaseManager

        _service = subscriptions.SubscriptionService(lease=LeaseManager(node_id=socket.gethostname()))
    return _service


def tick(params: dict[str, Any], ctx: Any = None) -> SkillResult:
    """Run by the schedule: deliver each subscription's new entries. A subscriber's failure is the
    cursor's state (it holds and backs off), not a failure of the tick."""
    r = _the_service().tick()
    return SkillResult(
        ok=True,
        value={"delivered": r.delivered, "failed": r.failed, "held": r.held,
               "backing_off": r.backing_off, "skipped": r.skipped, "errors": r.errors},  # fmt: skip
        actions_taken=[f"delivered {r.delivered}"] if r.delivered else [],
    )
