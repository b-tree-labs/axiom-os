# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The incident stage's two scheduled capabilities (ADR-249 D2, D6; ADR-252).

- ``notifications.incident_tick`` runs every minute: it releases incidents
  whose hold has run out (heal first, then send ``urgent`` / ``high``, keep
  ``normal`` / ``low`` for the digest) and resolves incidents that have been
  quiet long enough.
- ``notifications.digest`` runs every 15 minutes and sends each person their
  weekly digest when their slot comes (Tuesday 9:30 in their time zone): what
  agents fixed, what is held for the digest, what is still open after a person
  was sent it, and what was resolved. A week with nothing open sends nothing;
  the month's first digest carries a line that says HERALD is running, so
  silence never hides a stopped notifier (prd-notices NT-SL-2, NT-LV-2).
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from axiom.infra.skills import SkillContext, SkillResult

_DELIVERED = ("succeeded", "suppressed_duplicate")


def _stage():
    from axiom.extensions.builtins.notifications.incidents import default_stage

    return default_stage()


def incident_tick(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    report = _stage().tick()
    return SkillResult(
        ok=True,
        value=report,
        actions_taken=[", ".join(f"{k}={v}" for k, v in report.items())],
    )


def _cadence(params: dict[str, Any], site=None):
    """The cadence for a person the site file does not declare: the site's cold start
    (Tuesday 9:30 by default) in the time zone given, else UTC, or off when the site's digest
    is off. A declared person's own time zone, working hours and quiet days come from the
    site file (prd-notices NT-CF-3)."""
    from axiom.extensions.builtins.notifications.incidents.weekly import Cadence

    if site is not None and site.digest == "off":
        return Cadence(off=True)
    tz = str(params.get("timezone") or "UTC")
    cold = params.get("cold_start") or (site.cold_start if site is not None else "")
    cadence = Cadence.parse(str(cold), timezone=tz) if cold else Cadence(timezone=tz)
    cadence.zone  # noqa: B018 - an unknown time zone fails here, before anything is sent
    return cadence


def _people(stage, site, params: dict[str, Any], now) -> tuple[dict, dict]:
    """Who this run serves, resolved from the tenant's site file at send time: each role
    holder at their own cadence, reading their own and their roles' items; then anyone an
    item was for whom no declared person reads, at the default cadence, so nothing addressed
    is dropped. With no recipients declared, everyone an item was for and ``@operator``."""
    from axiom.extensions.builtins.notifications.incidents.weekly import recipients_of
    from axiom.extensions.builtins.notifications.preferences import role_name

    default = _cadence(params, site)
    if params.get("recipient"):
        who = str(params["recipient"])
        declared = who in site.people or who in site.holders()
        cadence = site.cadence_for(who) if declared else default
        _, covers = site.digest_people()
        return {who: cadence}, ({who: covers[who]} if who in covers else {})
    cadences, covers = site.digest_people()
    read = set().union(*covers.values()) if covers else set()
    for handle in recipients_of(stage, now=now):
        if handle in read or f"@{role_name(handle)}" in read:
            continue
        cadences[handle] = default
    return cadences, covers


def _deliver(recipient: str, subject: str, body: str, key: str):
    from axiom.extensions.builtins.notifications.send import (
        NotificationPayload,
        Priority,
        send,
    )
    from axiom.extensions.builtins.notifications.skills.send import _ctx
    from axiom.governance import Classification

    return send(
        _ctx(),
        actor="@herald",
        recipient=recipient,
        payload=NotificationPayload(summary=subject, body=body),
        classification=Classification.INTERNAL,
        priority=Priority.LOW,
        intent="notification.digest",
        dedup_key=key,
    )


def digest(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """The weekly digest (prd-notices NT-SL-2, NT-SL-5).

    Scheduled (``when`` omitted or ``due``): send each person's digest whose weekly slot has
    come and is unused; an empty week sends nothing; the month's first slot carries the line
    that says HERALD is running. ``when = "now"``: send one person's digest at once, for a
    person who asked (nothing is sent when nothing is open)."""
    from datetime import UTC, datetime

    from axiom.extensions.builtins.notifications.comms_config import load_site
    from axiom.extensions.builtins.notifications.incidents.weekly import footer, run_weekly

    when = str(params.get("when") or "due")
    if when not in ("due", "now"):
        return SkillResult(ok=False, errors=[f"when must be 'due' or 'now', got {when!r}"])
    site = load_site(str(params.get("tenant") or ""))
    try:
        cadence = _cadence(params)
    except Exception as exc:  # noqa: BLE001 - a bad cold start or time zone is the caller's
        return SkillResult(ok=False, errors=[str(exc)])
    stage = _stage()
    now = datetime.now(UTC)

    if when == "now":
        try:
            days = float(params.get("window_days") or 7)
        except (TypeError, ValueError):
            return SkillResult(
                ok=False,
                errors=[f"window_days must be a number, got {params.get('window_days')!r}"],
            )
        recipient = str(params.get("recipient") or "@operator")
        d = stage.digest(window=timedelta(days=days), recipient=recipient, now=now)
        value = {"recipient": recipient, "quiet": d.quiet, "sent": False}
        if d.quiet:
            return SkillResult(ok=True, value=value, actions_taken=["nothing open: not sent"])
        from axiom.extensions.builtins.notifications.incidents.stage import digest_subject

        body = f"{stage.digest_text(d)}\n\n{footer(cadence, cadence.latest_slot(now))}"
        key = f"notifications.digest:{recipient}:now:{now.strftime('%Y-%m-%dT%H:%MZ')}"
        receipt = _deliver(recipient, digest_subject(d), body, key)
        delivered = receipt.outcome in _DELIVERED
        return SkillResult(
            ok=delivered,
            value={**value, "sent": delivered, "outcome": receipt.outcome},
            errors=[] if delivered else [f"digest not delivered: {receipt.outcome}"],
            actions_taken=[f"digest for {recipient} -> {receipt.outcome}"],
        )

    from axiom.extensions.builtins.notifications.skills.send import _ctx

    try:
        people, covers = _people(stage, site, params, now)
    except Exception as exc:  # noqa: BLE001 - a bad cold start or time zone is the caller's
        return SkillResult(ok=False, errors=[str(exc)])
    failed: list[str] = []

    def deliver(recipient: str, subject: str, body: str, key: str):
        receipt = _deliver(recipient, subject, body, key)
        if receipt.outcome not in _DELIVERED:
            failed.append(f"digest for {recipient} not delivered: {receipt.outcome}")
        return receipt

    outcomes = run_weekly(
        stage,
        people,
        now=now,
        consumed=_ctx().dedup_log,
        deliver=deliver,
        covers=covers,
    )
    return SkillResult(
        ok=not failed,
        value={"digests": [o.as_dict() for o in outcomes]},
        errors=failed,
        actions_taken=[
            f"digest for {o.recipient} -> {'sent' if o.sent else 'empty week, nothing sent'}"
            for o in outcomes
        ],
    )


__all__ = ["digest", "incident_tick"]
