# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``attest.around``: what was happening around an entry, and ``attest.pin`` to keep some of it
(ADR-292 D1, D3).

``around`` asks each source the reader may see for a bounded window (10 minutes either side of
the entry unless told), shows the rows and stores none. ``pin`` is a person's act: the chosen
rows become one hashed attachment on a supplement to the entry, naming the source, the query and
the time they were fetched. Nothing else is copied.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from axiom.infra.skills import SkillResult

from .. import doors, references, service
from ..service import AttestRefused
from ._common import fail

DEFAULT_MINUTES = 10


def _entry_time(row: dict[str, Any]) -> datetime:
    when = row.get("occurred_at") or row.get("recorded_at")
    if isinstance(when, str):
        when = datetime.fromisoformat(when.replace("Z", "+00:00"))
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _ask(params: dict[str, Any], ctx: Any) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
    """``(answer, entry, error)``: the rows for the window around the entry (or ``at``)."""
    from axiom.extensions.builtins.log import sources

    aid = str(params.get("attestation_id") or "").strip()
    if not aid:
        return None, None, "attestation_id is required: the entry to look around"
    row = references._gold_row(attestation_id=aid)
    if row is None:
        return None, None, "not found"
    resolver = references.LogResolver()
    facts = resolver.facts(aid)
    code = resolver.admit(doors.caller_from_ctx(ctx), facts)  # the entry's own door, and its read record
    if code is not None:
        return None, None, "not found" if code in ("not_found", "revoked") else f"you may not read this entry ({code})"
    try:
        minutes = max(0, int(params.get("minutes") or DEFAULT_MINUTES))
    except (TypeError, ValueError):
        return None, None, "minutes is a whole number"
    at = _entry_time(row)
    window = sources.Window(at - timedelta(minutes=minutes), at + timedelta(minutes=minutes))
    if not params.get("sources"):
        sources.ensure_loaded()
    reader = sources.reader_from_ctx(ctx, site=row["site_id"])
    try:
        answer = sources.around(reader, window, filters=params.get("filters") or {},
                                limit=int(params.get("limit") or 200), only=params.get("sources") or None)  # fmt: skip
    except ValueError as exc:
        return None, None, str(exc)
    entry = {"attestation_id": aid, "logbook": row["logbook"], "site": row["site_id"], "at": at.isoformat()}
    return answer, entry, None


def run(params: dict[str, Any], ctx: Any = None) -> SkillResult:
    answer, entry, err = _ask(params, ctx)
    if err:
        return fail(err)
    return SkillResult(ok=True, value={**answer, "entry": entry})


def pin(params: dict[str, Any], ctx: Any = None) -> SkillResult:
    """Pin rows from one source's "around this time" to the entry as a hashed attachment."""
    from .. import attachments
    from ..roles import roles_for
    from ..service import Signatory
    from . import supplement as _  # noqa: F401 - keeps the skill modules together

    source = str(params.get("source") or "").strip()
    if not source:
        return fail("source is required: the source whose rows to keep")
    if ctx is None or getattr(ctx, "principal", None) is None:
        return fail("pinning is a person's act; nothing was written")
    answer, entry, err = _ask({**params, "sources": [source]}, ctx)
    if err:
        return fail(err)
    rows = answer["rows"]
    picked = params.get("rows")
    if picked:
        try:
            rows = [rows[int(i) - 1] for i in picked if int(i) >= 1]
        except (IndexError, ValueError, TypeError):
            return fail(f"rows are numbered 1 to {len(rows)}")
    if not rows:
        return fail("there are no rows to keep for that source and window")
    fetched = datetime.now(UTC).isoformat()
    doc = {"source": source, "query": {"window": answer["window"], "filters": params.get("filters") or {}},
           "fetched_at": fetched, "rows": rows}  # fmt: skip
    data = json.dumps(doc, sort_keys=True, default=str, ensure_ascii=False).encode("utf-8")
    body = f"Evidence kept from {source}: {len(rows)} rows fetched {fetched}."
    handle, site, logbook, aid = ctx.principal.handle, entry["site"], entry["logbook"], entry["attestation_id"]
    try:
        ref = attachments.make_ref(data, "application/json", name=f"around-{source}.json")
        from .. import registry

        if registry.get(logbook).signed:
            draft_id = service.create_supplement_draft(
                site_id=site, target=aid, reason="addition", content={"body": body},
                origin="human", for_principal=handle, logbook=logbook)  # fmt: skip
            attachments.attach(draft_id, data, "application/json", by=handle, name=ref.get("name"))
            return SkillResult(ok=True, value={"draft_id": draft_id, "attachment": ref, "signed": False},
                               actions_taken=["drafted a supplement carrying the evidence; sign it to keep it"])
        who = Signatory(principal=ctx.principal, roles=roles_for(handle, site, state_dir=ctx.state_dir),
                        display=handle)  # fmt: skip
        record = service.record_supplement(
            site_id=site, logbook=logbook, target=aid, reason="addition", content={"body": body},
            by=who, source="cli", attachments=[ref], attachment_bytes={ref["sha256"]: data})  # fmt: skip
    except (AttestRefused, ValueError) as exc:
        return fail(str(exc))
    return SkillResult(ok=True, value={"record": record, "attachment": ref, "signed": True},
                       actions_taken=[f"kept {len(rows)} rows from {source} on {aid}"])  # fmt: skip


__all__ = ["pin", "run"]
