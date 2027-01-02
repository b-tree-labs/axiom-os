# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The one lookup, with two policies (spec-model-corral section 5, ADR-294 D4).

The record's kind sets the policy; a request cannot change it. Both policies first run the same
filters, in this order, recording each removal with its code:

1. the record comes from a verified source (``copy_unverified``);
2. its state is servable (``not_servable``);
3. its target's reach is admitted by the mode (``reach_exceeds_mode``);
4. its target's labels admit the request (``label_not_admitted``).

**Ranked** (ADR-234 parts 1 to 4 and 8): candidates are (trained model, execution target) pairs
of one kind, an execution target naming the trained model it serves in ``kind_fields.serves``.
The kind's guard removes with a code from :data:`RANKED_REMOVALS`; the kind's ranking orders
the survivors; fallbacks are the rest, and one that leaves the first choice's homogeneous group
(labels, placement, retention) goes back through the guard.

**Strict**: this module fixes the request, the result and the refusal reasons. The policy
itself is the kind's (``KindSpec.strict``); a strict kind without one refuses ``no_profile``.

Every call writes exactly one receipt (section 6), a refusal included.

Copy age never refuses, under either policy, a control path included (owner decision
2026-12-01, #2589): a result read from a copy whose registry is unconfirmed past its expected
cadence carries a ``registry_unconfirmed`` warning and the confirmation field.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from . import lifecycle, receipts
from .kinds import KindSpec
from .records import Revision
from .sources import Catalog, Entry, RecordSource

#: The filters both policies run, then ADR-234 part 3's guard codes. A removal outside this set is a bug.
FILTER_CODES = ("copy_unverified", "not_servable", "reach_exceeds_mode", "label_not_admitted")
RANKED_REMOVALS = frozenset(FILTER_CODES) | frozenset({
    "label_regime", "placement_residency", "deployment_tier", "retention", "gateway_agreement", "hosted_router",
    "capability_need", "budget", "parent_set", "health", "quarantined", "unpaired",
})
#: Spec 5.1's reasons, plus the contract's own (``policy_mismatch``, ``unknown_kind``). Copy age is never one
#: (owner decision 2026-12-01, #2589): an unconfirmed copy warns.
STRICT_REASONS = frozenset({
    "stale_configuration", "no_qualified_revision", "configuration_uncertain", "uncorroborated",
    "declared_envelope_on_control_path", "tier_not_strictest", "not_validated_on_target", "no_profile",
    "copy_unverified", "reach_exceeds_mode", "policy_mismatch", "unknown_kind", "request_invalid",
})
RUNGS = ("model", "shadow", "twin")
#: Reach classes each mode admits (spec 7.2). ``site`` is admitted in local-only mode only when the
#: site declares the target inside its controlled zone (``derived.reach.controlled_zone``).
_ADMITS = {"connected": {"node", "enclosure", "site", "outside"}, "local_only": {"node", "enclosure"},
           "air_gapped": {"node", "enclosure"}}


@dataclass(frozen=True)
class Mode:
    local_only: bool = False
    air_gapped: bool = False
    #: How old a reach check may be and still count (twice ``corral.reach.interval_s``, spec 7.1).
    reach_max_age_s: float = 1800.0

    @property
    def name(self) -> str:
        return "air_gapped" if self.air_gapped else "local_only" if self.local_only else "connected"

    def admits(self, reach: Mapping[str, Any] | None, now: datetime | None = None) -> bool:
        if self.name == "connected":
            return True
        cls = reach_class(reach, now or datetime.now(UTC), self.reach_max_age_s)
        if cls in _ADMITS[self.name]:
            return True
        return self.name == "local_only" and cls == "site" and bool((reach or {}).get("controlled_zone"))


REACH_STATES = ("verified", "unverified", "stale")


def reach_state(reach: Mapping[str, Any] | None, now: datetime, max_age_s: float) -> str:
    """``verified`` only with a receipt and a check inside ``max_age_s``; ``stale`` past it; else ``unverified``."""
    r = reach or {}
    if r.get("state") != "verified" or not r.get("receipt") or not r.get("checked_at"):
        return "unverified"
    at = r["checked_at"]
    try:
        at = at if isinstance(at, datetime) else datetime.fromisoformat(str(at))
    except ValueError:
        return "unverified"
    at = at.replace(tzinfo=UTC) if at.tzinfo is None else at
    return "stale" if (now - at).total_seconds() > max_age_s else "verified"


def reach_class(reach: Mapping[str, Any] | None, now: datetime, max_age_s: float) -> str:
    """The class a lookup acts on: the measured class when verified, else the widest (``outside``)."""
    if reach_state(reach, now, max_age_s) != "verified":
        return "outside"
    return str((reach or {}).get("class") or "outside")


@dataclass(frozen=True)
class Need:
    model_class: str = ""
    capabilities: tuple[str, ...] = ()
    context_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True)
class RankedRequest:
    kind: str
    need: Need = field(default_factory=Need)
    labels: tuple[str, ...] = ()
    local_only: bool = False
    deadline_ms: int | None = None
    budget_usd: float | None = None
    conversation_key: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["need"]["capabilities"] = list(self.need.capabilities)
        d["labels"] = list(self.labels)
        d["conversation_key"] = "set" if self.conversation_key else None  # the key itself is not recorded
        return d


@dataclass(frozen=True)
class StrictRequest:
    """A strict lookup: the kind, and a body the kind defines and its ``strict_request_schema`` checks.

    A trained-model kind's body is spec 5.1's (configuration, quantities, rung, control path,
    chosen, current). An execution-target kind's body is a workload's needs (ADR-297 D4).
    """

    kind: str
    body: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "body": dict(self.body)}


@dataclass
class RankedResult:
    survivors: list[dict[str, str]] = field(default_factory=list)
    removed: list[dict[str, str]] = field(default_factory=list)
    ranking: list[dict[str, Any]] = field(default_factory=list)
    fallbacks: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    confirmation: dict[str, Any] | None = None
    refusal: str | None = None
    receipt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StrictResult:
    decision: str = "refuse"
    revision: str | None = None
    target: str | None = None
    p_r: float | None = None
    warm: str | None = None
    reason: str | None = None
    fallback: str | None = None
    scores: list[dict[str, Any]] = field(default_factory=list)
    stamp: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)
    confirmation: dict[str, Any] | None = None
    receipt: str = ""

    def __post_init__(self) -> None:
        if self.decision not in ("select", "transition", "refuse"):
            raise ValueError(f"decision {self.decision!r}")
        if self.decision == "refuse" and self.reason not in STRICT_REASONS:
            raise ValueError(f"refusal reason {self.reason!r} is not in the closed set")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


#: A strict kind's policy: ``(request, candidates, now) -> StrictResult`` over entries that passed the filters.
StrictPolicy = Callable[[StrictRequest, list[Entry], datetime], StrictResult]


def _filter(entry: Entry, src: RecordSource) -> str | None:
    if not src.verified:
        return "copy_unverified"
    if entry.state() not in lifecycle.SERVABLE:
        return "not_servable"
    return None


def _admits_labels(spec: KindSpec, target: Revision, labels: tuple[str, ...]) -> bool:
    if spec.admits is not None:
        return bool(spec.admits(target, labels))
    return set(labels) <= set(target.labels)


def _group(target: Revision) -> tuple:
    return (tuple(sorted(target.labels)), target.core.get("placement"), target.kind_fields.get("retention"))


def _confirmation(sources: list[RecordSource], now: datetime) -> tuple[dict[str, Any] | None, list[str]]:
    """The weakest confirmation among the sources read, and its warning."""
    worst = None
    for src in sources:
        c = getattr(src, "confirmation", None)
        if c is not None and (worst is None or c.last_confirmed_at < worst.last_confirmed_at):
            worst = c
    if worst is None:
        return None, []
    d = worst.to_dict(now)
    if not d["warning"]:
        return d, []
    hours = d["since_s"] / 3600
    return d, [f"registry_unconfirmed: last confirmed {hours:.1f} h ago ({d['last_confirmed_at']}), past the "
               f"expected cadence of {worst.expected_cadence_s / 3600:.1f} h"]


def _copy(sources: list[RecordSource]) -> list[dict[str, Any]]:
    return [{"source": s.name, "copy_id": getattr(s, "copy_id", None), "segment": getattr(s, "segment", None),
             "verified": bool(s.verified)} for s in sources]


def _ranked(req: RankedRequest, spec: KindSpec, catalog: Catalog, mode: Mode, now: datetime) -> tuple[RankedResult, dict]:
    out = RankedResult()
    entries = catalog.find(kind=spec.id)
    models = {e.revision.ref: (e, s) for e, s in entries if e.revision.record_type == "trained_model"}
    targets = [(e, s) for e, s in entries if e.revision.record_type == "execution_target"]
    candidates: list[str] = []
    pairs: list[tuple[Revision, Revision]] = []
    paired: set[str] = set()
    used = {id(s): s for _, s in entries}
    for te, ts in targets:
        t = te.revision
        serves = str(t.kind_fields.get("serves") or "")
        candidates.append(t.ref)
        if serves not in models:
            out.removed.append({"ref": t.ref, "reason": "unpaired"})
            continue
        me, ms = models[serves]
        paired.add(serves)
        code = None
        for member, entry, src in ((serves, me, ms), (t.ref, te, ts)):
            code = _filter(entry, src)
            if code:
                out.removed.append({"ref": member, "reason": code})
                break
        if code:
            continue
        if not mode.admits(t.derived.get("reach"), now):
            out.removed.append({"ref": t.ref, "reason": "reach_exceeds_mode"})
            continue
        if not _admits_labels(spec, t, req.labels):
            out.removed.append({"ref": t.ref, "reason": "label_not_admitted"})
            continue
        code = spec.guard(me.revision, t, req, mode) if spec.guard else None
        if code:
            if code not in RANKED_REMOVALS:
                raise ValueError(f"{spec.id}'s guard removed {serves} with {code!r}, outside the closed set")
            out.removed.append({"ref": serves, "reason": code})
            continue
        pairs.append((me.revision, t))
    candidates.extend(sorted(set(models) - paired))
    ranked = spec.rank(pairs, req) if spec.rank else [(m, t, 0.0, {}) for m, t in pairs]
    ranked = sorted(ranked, key=lambda x: -x[2])
    out.ranking = [{"trained_model": m.ref, "target": t.ref, "score": s, "features": f} for m, t, s, f in ranked]
    out.survivors = [{"trained_model": m.ref, "target": t.ref} for m, t, _, _ in ranked]
    if ranked:
        home = _group(ranked[0][1])
        for m, t, _, _ in ranked[1:]:
            fb: dict[str, Any] = {"trained_model": m.ref, "target": t.ref}
            if _group(t) != home:
                fb["regarded"] = True
                code = spec.guard(m, t, req, mode) if spec.guard else None
                if code:
                    out.removed.append({"ref": m.ref, "reason": code, "as": "fallback"})
                    continue
            out.fallbacks.append(fb)
    out.confirmation, out.warnings = _confirmation(list(used.values()), now)
    return out, {"candidates": candidates, "scores": out.ranking, "sources": list(used.values())}


def lookup(request: RankedRequest | StrictRequest, *, catalog: Catalog, sink: receipts.ReceiptSink,
           mode: Mode | None = None, now: datetime | None = None,
           extra_request: Mapping[str, Any] | None = None) -> RankedResult | StrictResult:
    """Run one lookup and write its receipt. ``extra_request`` (a caller's raw params) is never recorded."""
    started = time.monotonic()
    now = now or datetime.now(UTC)
    mode = mode or Mode(local_only=getattr(request, "local_only", False))
    strict = isinstance(request, StrictRequest)
    spec = catalog.kinds.get(request.kind)
    meta: dict[str, Any] = {"candidates": [], "scores": [], "sources": []}
    result: RankedResult | StrictResult
    if spec is None:
        result = StrictResult(reason="unknown_kind") if strict else RankedResult(refusal="unknown_kind")
    elif strict and spec.policy != "strict":
        result = StrictResult(reason="policy_mismatch")
    elif not strict and spec.policy != "ranked":
        result = RankedResult(refusal="policy_mismatch")
    elif strict:
        result, meta = _strict(request, spec, catalog, mode, now)  # type: ignore[arg-type]
    else:
        result, meta = _ranked(request, spec, catalog, mode, now)  # type: ignore[arg-type]
    result.receipt = receipts.new_id()
    decision = result.to_dict()
    decision.pop("receipt", None)
    sink.write(receipts.build(
        result.receipt, at=now, policy="strict" if strict else "ranked", request=request.to_dict(),
        copy=_copy(meta["sources"]), candidates=meta["candidates"],
        removed=list(getattr(result, "removed", [])) or meta.get("removed", []), scores=meta["scores"],
        decision=decision, mode={"name": mode.name, "local_only": mode.local_only, "air_gapped": mode.air_gapped},
        latency_ms=round((time.monotonic() - started) * 1000, 3)))
    return result


def _strict(req: StrictRequest, spec: KindSpec, catalog: Catalog, mode: Mode,
            now: datetime) -> tuple[StrictResult, dict]:
    entries = catalog.find(kind=spec.id)
    used = {id(s): s for _, s in entries}
    removed, passing = [], []
    for e, s in entries:
        code = _filter(e, s)
        if not code and e.revision.record_type == "execution_target" and not mode.admits(
                e.revision.derived.get("reach"), now):
            code = "reach_exceeds_mode"
        if code:
            removed.append({"ref": e.revision.ref, "reason": code})
        else:
            passing.append(e)
    meta = {"candidates": [e.revision.ref for e, _ in entries], "scores": [], "sources": list(used.values()),
            "removed": removed}
    problem = _invalid_body(spec, req.body)
    if problem:
        result = StrictResult(reason="request_invalid", warnings=[problem])
    elif spec.strict is None:
        result = StrictResult(reason="no_profile")
    elif entries and not passing and all(r["reason"] == "copy_unverified" for r in removed):
        result = StrictResult(reason="copy_unverified")
    else:
        result = spec.strict(req, passing, now)
        meta["scores"] = list(result.scores)
    result.confirmation, warnings = _confirmation(list(used.values()), now)
    result.warnings = [*result.warnings, *warnings]
    return result, meta


def _invalid_body(spec: KindSpec, body: Mapping[str, Any]) -> str | None:
    if spec.strict_request_schema is None:
        return None
    from jsonschema import Draft202012Validator

    errors = sorted(Draft202012Validator(dict(spec.strict_request_schema)).iter_errors(dict(body)),
                    key=lambda e: list(e.absolute_path))
    if not errors:
        return None
    path = ".".join(["body", *[str(p) for p in errors[0].absolute_path]])
    return f"{path}: {errors[0].message}"


__all__ = ["FILTER_CODES", "RANKED_REMOVALS", "REACH_STATES", "RUNGS", "STRICT_REASONS", "Mode", "Need",
           "RankedRequest", "reach_class", "reach_state",
           "RankedResult", "StrictPolicy", "StrictRequest", "StrictResult", "lookup"]
