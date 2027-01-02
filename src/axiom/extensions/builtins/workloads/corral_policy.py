# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Matching as one registry lookup (ADR-297 D4, ADR-294 D4).

Execution targets live in the registry (the ``corral`` extension), not here.
This module is the only place the two meet, and the dependency runs one way:
workloads imports the registry; the registry's core imports nothing of
workloads.

* :func:`strict_policy` is this extension's ``fits()`` and ``match()``,
  attached to the execution-target kind as its strict policy with
  :func:`register`. The request body is the workload's needs, with two things
  only the caller knows beside them: which targets the node could afford
  (``among``) and how much of each target's cap is free (``free``).
* :func:`target_from_revision` reads a registry record as an
  ``ExecutionTarget``. The registry's field names are mapped here
  (``classification_ceiling``, ``accepts_kinds``); reach is derived by the
  registry, and a reach that is unverified or stale reads as ``outside``.
* :func:`corral_matcher` is the ``matcher`` admission takes: one lookup, one
  receipt, whose id admission records as its evidence for the third question.

The registry's refusal reasons are a closed set that predates placement, so a
refusal here uses ``no_qualified_revision`` and states the placement code
(``no_target_fits``, ``no_single_best_target``, each target's own) in the
result's warnings and scores.

The registry does not yet ship the execution-target kind. Until it does,
:func:`register` records the policy and nothing applies it, and admission's
default matcher is the contract's own ``match()`` over the in-memory table.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from axiom.extensions.builtins.workloads.envelope import (
    needs_from_document,
    needs_to_document,
    resources_from_document,
)
from axiom.extensions.builtins.workloads.fit import (
    Egress,
    ExecutionTarget,
    Isolation,
    Match,
    Needs,
    Placement,
    Reach,
    Refusal,
    fits,
    match,
)
from axiom.governance.classification import Classification

KIND = "axiom:execution-target"
RECORD_TYPE = "execution_target"
#: The registry's reason for "nothing here qualifies"; the placement code travels in the warnings.
REFUSED = "no_qualified_revision"


def register() -> bool:
    """Attach the strict policy to the execution-target kind. False when the registry is absent."""
    try:
        from axiom.extensions.builtins.corral import sources
    except ImportError:
        return False
    sources.register_policy(KIND, strict=strict_policy)
    return True


def request_body(
    needs: Needs,
    *,
    among: Sequence[str] | None = None,
    free: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """The lookup's request body: the workload's needs, and what only the caller measured."""
    body: dict[str, Any] = {"needs": needs_to_document(needs)}
    if among is not None:
        body["among"] = list(among)
    if free:
        body["free"] = {str(k): float(v) for k, v in free.items()}
    return body


def target_from_revision(revision: Any, now: datetime, *, reach_max_age_s: float | None = None) -> ExecutionTarget:
    """A registry execution-target record as the type matching compares needs with."""
    from axiom.extensions.builtins.corral.lookup import Mode, reach_state

    fields = revision.kind_fields
    reach = revision.derived.get("reach") or {}
    max_age = Mode().reach_max_age_s if reach_max_age_s is None else reach_max_age_s
    try:
        reach_class = Reach(str(reach.get("class") or Reach.OUTSIDE.value))
    except ValueError:
        reach_class = Reach.OUTSIDE
    return ExecutionTarget(
        id=revision.ref,
        placement=Placement(revision.core.get("placement", Placement.LOCAL.value)),
        kinds=tuple(fields.get("accepts_kinds") or ()),
        classification=Classification(fields.get("classification_ceiling") or Classification.PUBLIC.value),
        reach=reach_class,
        resources=resources_from_document(fields.get("resources") or {}),
        cap=resources_from_document({**dict(fields.get("cap") or {}), "wall_clock_seconds": 0}),
        isolation=tuple(Isolation(i) for i in sorted(set(fields.get("isolation") or ()))),
        requires_controlled_execution=bool(revision.core.get("requires_controlled_execution", False)),
        egress=tuple(Egress(address=e["address"], purpose=e["purpose"]) for e in fields.get("egress") or ()),
        data_readable=tuple(fields.get("data_readable") or ()),
        pool=str(fields.get("pool") or ""),
        reach_state=reach_state(reach, now, max_age),
        windows=tuple(str(w) for w in fields.get("windows") or ()),
        queue=str(fields.get("queue") or ""),
        allocation=str(fields.get("allocation") or ""),
        authorized_persons_ref=str(fields.get("authorized_persons_ref") or ""),
    )


def targets_in(catalog: Any, now: datetime) -> list[ExecutionTarget]:
    """Every execution target the catalog holds, for the questions asked before the lookup."""
    return [
        target_from_revision(entry.revision, now)
        for entry, _ in catalog.find(kind=KIND, record_type=RECORD_TYPE)
    ]


def _words(refusal: Refusal) -> dict[str, str]:
    return {"code": refusal.code, "why": refusal.why, "fix": refusal.fix, "target": refusal.target_id}


def strict_policy(request: Any, candidates: list[Any], now: datetime) -> Any:
    """The execution-target kind's strict policy: this extension's ``fits()`` and ``match()``."""
    from axiom.extensions.builtins.corral.lookup import StrictResult

    body = request.body
    needs = needs_from_document(body["needs"])
    among = body.get("among")
    targets = [
        target_from_revision(e.revision, now) for e in candidates if e.revision.record_type == RECORD_TYPE
    ]
    if among is not None:
        targets = [t for t in targets if t.id in set(among)]
    scores = []
    for t in targets:
        refusals = fits(needs, t).refusals
        scores.append({"target": t.id, "fits": not refusals, "refusals": [_words(r) for r in refusals]})
    chosen = match(needs, targets, free=body.get("free") or {})
    if chosen.target is not None:
        return StrictResult(
            decision="select", revision=chosen.target.id, target=chosen.target.id, scores=scores
        )
    overall = Refusal(chosen.code, chosen.why, chosen.fix)
    return StrictResult(
        decision="refuse",
        reason=REFUSED,
        warnings=[f"{overall.code}: {overall.why}", *[f"{r.code}: {r.why}" for r in chosen.refusals]],
        scores=[*scores, {"target": "", "fits": False, "refusals": [_words(overall)]}],
    )


def corral_matcher(
    catalog: Any,
    sink: Any,
    *,
    now: Callable[[], datetime],
    mode: Any = None,
) -> Callable[[Needs, Sequence[ExecutionTarget], Mapping[str, float]], Match]:
    """A ``matcher`` for admission that asks the registry: one lookup, one receipt."""
    from axiom.extensions.builtins.corral.lookup import StrictRequest, lookup

    def matcher(needs: Needs, candidates: Sequence[ExecutionTarget], free: Mapping[str, float]) -> Match:
        by_id = {t.id: t for t in candidates}
        result = lookup(
            StrictRequest(KIND, request_body(needs, among=list(by_id), free=free)),
            catalog=catalog,
            sink=sink,
            mode=mode,
            now=now(),
        )
        if result.decision == "select" and result.target in by_id:
            return Match(target=by_id[result.target], receipt=result.receipt)
        said = [
            Refusal(r["code"], r["why"], r["fix"], r.get("target", ""))
            for score in result.scores
            for r in score.get("refusals", ())
        ]
        overall = next((r for r in said if not r.target_id), None)
        if overall is None:
            overall = Refusal(
                result.reason or REFUSED,
                f"the registry refused the lookup ({result.reason})",
                "see the lookup's receipt for the records it read and why each was removed",
            )
        return Match(
            code=overall.code,
            why=overall.why,
            fix=overall.fix,
            refusals=tuple(r for r in said if r.target_id),
            receipt=result.receipt,
        )

    return matcher


__all__ = [
    "KIND",
    "corral_matcher",
    "register",
    "request_body",
    "strict_policy",
    "target_from_revision",
    "targets_in",
]
