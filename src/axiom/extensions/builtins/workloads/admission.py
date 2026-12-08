# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Admission: one decision, three questions, one receipt (ADR-297 D3).

1. **May this principal offer this kind, at this tier, here?** GUARD. The
   ``guard`` argument is the agent gate's decider shape
   (``(actor, intent, resource) -> Decision``) and :data:`default_guard` is the
   gate's own path to ``decide()``, so there is one rule engine. The intent is
   ``workloads.offer.<tier>`` and the resource is the principal the offer is
   addressed to. An ``act`` offer from another node is held for a person
   whatever was decided (ADR-276 rule 7).
2. **Can the node afford it now?** KEEL. The ``afford`` argument answers for
   one workload on one target: yes, no with the reason, or not before a time.
3. **Does a target fit?** Matching, with the tie-break of D4.

The cap is per target, so the second question is asked of each target whose
declared limits the workload fits, and the third chooses among those that did
not say no. The receipt lists the three answers in the order above.

Every refusal carries a code, the reason and the fix. A refusal for want of
capacity also names the pool's fallback plan. The function is handed its
store, its clock and its answers, so it reaches no node and no database of its
own accord.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import jsonschema

from axiom.agents.runs.handle import RunHandle
from axiom.extensions.builtins.agents.a2a import gate
from axiom.extensions.builtins.agents.a2a.gate import Decider, Decision
from axiom.extensions.builtins.agents.a2a.vocabulary import (
    TIERS,
    TaskState,
    VocabularyError,
    parse_principal,
    principal_resource,
)
from axiom.extensions.builtins.workloads import record
from axiom.extensions.builtins.workloads.afford import (
    LATER,
    NO,
    Afford,
    AffordAsk,
    AffordFn,
    free_fraction,
)
from axiom.extensions.builtins.workloads.envelope import (
    OfferEnvelope,
    body_digest,
    priority_rank,
    thaw,
)
from axiom.extensions.builtins.workloads.fallback import (
    FallbackAction,
    FallbackPlan,
    FallbackResolution,
    resolve_fallback,
)
from axiom.extensions.builtins.workloads.fit import (
    ExecutionTarget,
    Match,
    Needs,
    Refusal,
    fits,
    match,
)
from axiom.extensions.builtins.workloads.joins import parent_ending
from axiom.extensions.builtins.workloads.kinds import KindRegistry, UnknownKind, declared_kinds
from axiom.extensions.builtins.workloads.queue import QueuePolicy, Queued, plan_starts
from axiom.extensions.builtins.workloads.receipts import (
    AdmissionReceipt,
    new_admission_receipt,
    next_receipt,
)
from axiom.extensions.builtins.workloads.record import REASON_HELD, Workload
from axiom.extensions.builtins.workloads.store import WorkloadEntry, WorkloadStore

#: The gate's own path to ``decide()``: the same envelope, rules and receipts the agent seam uses.
default_guard: Decider = gate.axiom_decider

#: ``(origin, idempotency_key)`` admits once for at least this long (ADR-276 rule 5). The
#: store keeps the pair for as long as it keeps the workload, which is longer.
IDEMPOTENCY_WINDOW = timedelta(hours=24)

#: ``matcher(needs, candidates, free) -> Match``: the third question. The default is the
#: contract's own ``match()``; ``corral_policy.corral_matcher`` asks the registry instead, so
#: placement is one registry lookup with one receipt.
Matcher = Callable[[Needs, Sequence[ExecutionTarget], Mapping[str, float]], Match]


def default_matcher(needs: Needs, candidates: Sequence[ExecutionTarget], free: Mapping[str, float]) -> Match:
    return match(needs, candidates, free=free)


#: ``new_run(workload) -> RunHandle``: creates the run admission binds the workload to.
NewRun = Callable[[Workload], RunHandle]


@dataclass(frozen=True)
class AdmissionResult:
    """What the offerer learns: admitted and working, admitted and queued until about when,
    held for a person, or refused and why."""

    workload: Workload | None
    """The recorded workload. ``None`` only when an idempotency key was reused with another body."""
    receipt: AdmissionReceipt
    target_id: str = ""
    queued_until: datetime | None = None
    fallback: FallbackResolution | None = None
    repeated: bool = False
    """True when this offer was already recorded and the existing workload is returned."""

    @property
    def status(self) -> str:
        w = self.workload
        if w is None or w.state is TaskState.REJECTED:
            return "rejected"
        if w.state is TaskState.SUBMITTED:
            return w.reason or "submitted"
        return w.state.value

    def unmet(self) -> list[dict[str, Any]]:
        """Each reason, as ``{id, why, fix}``."""
        return [thaw(u) for u in self.receipt.unmet]


def run_factory(manager: Any) -> NewRun:
    """``new_run`` over a run manager. A hosted run is not agent-backed, so it needs no token."""

    def new_run(workload: Workload) -> RunHandle:
        made = manager.submit(
            workload.kind,
            principal=str(workload.owner),
            agent_backed=False,
            workload_id=workload.id,
        )
        if made.handle is None:
            raise RuntimeError(f"no run could be created for {workload.id}: {list(made.unmet)}")
        return made.handle

    return new_run


def _evidence(question: str, answer: str, **more: Any) -> dict[str, Any]:
    return {"question": question, "answer": answer, **{k: v for k, v in more.items() if v not in ("", None)}}


def _fallback_from(receipt: AdmissionReceipt) -> FallbackResolution | None:
    doc = next((e["fallback"] for e in reversed(receipt.evidence) if "fallback" in e), None)
    if doc is None:
        return None
    return FallbackResolution(doc["pool"], doc["repository"], FallbackAction(doc["action"]), doc["source"])


def _check_offer(envelope: OfferEnvelope, kinds: KindRegistry, store: WorkloadStore) -> Refusal | None:
    """Whether the offer is well formed for its kind. Asked before any of the three questions."""
    tier = envelope.offer.tier
    if tier not in TIERS:
        return Refusal(
            "unknown_tier",
            f"{tier!r} is not a tier an offer can ask for",
            f"offer it at one of: {', '.join(TIERS)}",
        )
    try:
        kind = kinds.get(envelope.kind)
    except UnknownKind as exc:
        return Refusal("unknown_kind", str(exc), "offer a declared kind, or declare this one with its schemas")
    if envelope.needs.kind != envelope.kind:
        return Refusal(
            "kind_mismatch",
            f"the offer is of kind {envelope.kind} and its needs are stated for {envelope.needs.kind}",
            "state the needs for the kind that is offered",
        )
    errors = sorted(
        jsonschema.Draft202012Validator(thaw(kind.input_schema)).iter_errors(thaw(envelope.inputs)),
        key=lambda e: list(e.absolute_path),
    )
    if errors:
        return Refusal(
            "inputs_do_not_match_schema",
            f"the inputs do not match the input schema of {envelope.kind}: "
            + "; ".join(e.message for e in errors[:5]),
            f"send the inputs {envelope.kind} declares",
        )
    if envelope.parent is not None:
        parent = store.get(envelope.parent)
        ending = parent_ending(parent is not None, parent.workload.state if parent else None)
        if ending:
            return Refusal(
                ending,
                f"the parent workload {envelope.parent} is "
                + ("not known here" if parent is None else parent.workload.state.value)
                + ", and a child ends with its parent",
                "offer it without that parent, or under a parent that is still going",
            )
    if envelope.needs.controlled_code:
        return Refusal(
            "controlled_code_no_run_list",
            "the workload runs a controlled code and no run list can be resolved yet, so "
            "nothing can show that its accountable person is authorized on any target",
            "run it through the code's own authorized path until run lists can be resolved here",
        )
    return None


def admit(
    envelope: OfferEnvelope,
    *,
    targets: Iterable[ExecutionTarget],
    guard: Decider,
    afford: AffordFn,
    now: datetime,
    store: WorkloadStore,
    here: str,
    new_run: NewRun,
    kinds: KindRegistry | None = None,
    policy: QueuePolicy | None = None,
    fallbacks: Sequence[FallbackPlan] = (),
    matcher: Matcher = default_matcher,
) -> AdmissionResult:
    """Decide one offer and record the decision. See the module docstring."""
    kinds = kinds if kinds is not None else declared_kinds()
    policy = policy if policy is not None else QueuePolicy()
    this_digest = body_digest(envelope)

    # Delivery is at-least-once and effect once (D6a): an offer already recorded is not decided again.
    existing = store.by_offer(envelope.origin, envelope.idempotency_key)
    if existing is not None:
        if existing.body_digest == this_digest and existing.admission is not None:
            return AdmissionResult(
                workload=existing.workload,
                receipt=existing.admission,
                target_id=existing.target_id,
                fallback=_fallback_from(existing.admission),
                repeated=True,
            )
        refusal = Refusal(
            "idempotency_key_reused",
            f"the key {envelope.idempotency_key!r} from {envelope.origin} already identifies "
            f"workload {existing.workload.id}, whose offer had a different body",
            "send a new idempotency key for a different offer, or repeat the first offer unchanged",
        )
        return AdmissionResult(
            workload=None,
            receipt=new_admission_receipt(
                workload_id=existing.workload.id,
                chosen="reject",
                evidence=[_evidence("idempotency", "no", code=refusal.code)],
                decided_at=now,
                unmet=[refusal.to_unmet()],
            ),
        )

    # The offer is recorded: from here a workload exists (D0), whatever is decided about it.
    parent = store.get(envelope.parent) if envelope.parent is not None else None
    workload = record.new_workload(
        offer=envelope.offer,
        kind=envelope.kind,
        owner=envelope.owner,
        origin=envelope.origin,
        idempotency_key=envelope.idempotency_key,
        parent=parent.workload if parent is not None else None,
        deadline=envelope.deadline,
        priority=priority_rank(envelope.priority),
        inputs=envelope.inputs,
    )
    entry = WorkloadEntry(
        workload=workload,
        needs=envelope.needs,
        offerer=envelope.offerer,
        pool=envelope.pool,
        body_digest=this_digest,
        recorded_at=now,
    )
    last = next_receipt(None, workload_id=workload.id, state=workload.state.value, reason="", at=now, by=here)
    store.record(entry, last)
    evidence: list[dict[str, Any]] = []

    def close(
        chosen: str,
        changed: Workload,
        refusals: Sequence[Refusal] = (),
        *,
        receipt: AdmissionReceipt | None = None,
        target_id: str = "",
        queued_until: datetime | None = None,
        capacity: bool = False,
        started: bool = False,
    ) -> AdmissionResult:
        fallback = None
        if capacity:
            fallback = resolve_fallback(fallbacks, pool=envelope.pool, repository=envelope.offerer)
            evidence[-1]["fallback"] = fallback.to_dict()
        if receipt is None:
            receipt = new_admission_receipt(
                workload_id=workload.id, chosen=chosen, evidence=evidence, decided_at=now,
                unmet=[r.to_unmet() for r in refusals],
            )
        detail: dict[str, Any] = {"admission": receipt.id}
        if changed.run_id:
            detail.update(run_id=changed.run_id, target_id=target_id)
        if fallback is not None:
            detail["fallback"] = fallback.to_dict()
        store.record(
            WorkloadEntry(
                workload=changed,
                needs=envelope.needs,
                offerer=envelope.offerer,
                pool=envelope.pool,
                body_digest=this_digest,
                recorded_at=now,
                target_id=target_id,
                admission=receipt,
                started_at=now if started else None,
            ),
            next_receipt(
                last, workload_id=workload.id, state=changed.state.value, reason=changed.reason,
                at=now, by=here, detail=detail,
            ),
        )
        return AdmissionResult(
            workload=changed, receipt=receipt, target_id=target_id,
            queued_until=queued_until, fallback=fallback,
        )

    def refuse(refusals: Sequence[Refusal], *, capacity: bool = False) -> AdmissionResult:
        return close("reject", record.reject(workload, refusals[0].why), refusals, capacity=capacity)

    def hold(refusal: Refusal) -> AdmissionResult:
        return close("hold", record.with_reason(workload, REASON_HELD), [refusal])

    malformed = _check_offer(envelope, kinds, store)
    if malformed is not None:
        evidence.append(_evidence("offer", "no", code=malformed.code))
        return refuse([malformed])

    # ---- 1. GUARD -----------------------------------------------------------
    tier = envelope.offer.tier
    try:
        resource = principal_resource(envelope.offer.to)
        steward = parse_principal(envelope.offer.to)
    except VocabularyError as exc:
        evidence.append(_evidence("guard", "no", code="bad_recipient"))
        return refuse([Refusal("bad_recipient", str(exc), "address the offer to a principal, as @name:context")])
    decision: Decision = guard(envelope.offered_by, gate.offer_intent(tier), resource)
    asked = _evidence(
        "guard",
        "yes" if decision.permitted else ("ask" if decision.held else "no"),
        intent=gate.offer_intent(tier), actor=envelope.offered_by, resource=resource,
        decision=decision.decision, reason=decision.reason, receipt=decision.receipt,
    )
    evidence.append(asked)
    if decision.permitted and tier == gate.TIER_FLOOR_ASK and envelope.origin != here:
        asked["answer"] = "ask"
        return hold(
            Refusal(
                "act_offer_waits_for_a_person",
                f"an act offer from another node ({envelope.origin}) always waits for a person",
                "a person on this node approves or declines it in the Needs you queue",
            )
        )
    if decision.held:
        return hold(
            Refusal(
                "guard_asks_a_person",
                decision.reason or "this node's rules ask a person before taking this offer",
                "a person on this node approves or declines it in the Needs you queue",
            )
        )
    if not decision.permitted:
        return refuse(
            [
                Refusal(
                    "guard_refused",
                    decision.reason or f"the offer was not permitted ({decision.decision})",
                    f"ask whoever keeps this node's permission rules to let {envelope.offered_by} "
                    f"offer {envelope.kind} at tier {tier} to {envelope.offer.to}",
                )
            ]
        )

    # ---- which targets could take it at all (declared limits) -----------------
    # Intake matches only within the offer's pool.
    candidates = [t for t in targets if t.pool == envelope.pool]
    fitting = [t for t in candidates if fits(envelope.needs, t).ok]
    if not fitting:
        nothing = matcher(envelope.needs, candidates, {})
        evidence.append(_evidence("afford", "not asked"))
        evidence.append(_evidence("match", "no", code=nothing.code, receipt=nothing.receipt))
        return refuse([Refusal(nothing.code, nothing.why, nothing.fix), *nothing.refusals], capacity=True)

    # ---- 2. KEEL: can the node afford it now, on each target it fits ----------
    answers: dict[str, Afford] = {}
    hosted = {t.id: tuple(store.hosted(t.id)) for t in fitting}
    for t in fitting:
        answers[t.id] = afford(AffordAsk(needs=envelope.needs, target=t, hosted=hosted[t.id], now=now))
    affordable = [t for t in fitting if answers[t.id].answer != NO]
    if not affordable:
        said = [answers[t.id].refusal(t.id) for t in fitting]
        evidence.append(_evidence("afford", "no", code=said[0].code, why=said[0].why))
        return refuse(said, capacity=True)

    # ---- 3. matching ----------------------------------------------------------
    chosen = matcher(
        envelope.needs, affordable, {t.id: free_fraction(t, hosted[t.id]) for t in affordable}
    )
    if chosen.target is None:
        evidence.append(_evidence("afford", "yes"))
        evidence.append(_evidence("match", "no", code=chosen.code, receipt=chosen.receipt))
        return refuse([Refusal(chosen.code, chosen.why, chosen.fix)], capacity=True)
    target = chosen.target
    answer = answers[target.id]

    # When it would start, given what is hosted and who is ahead of it in line (D6a).
    me = Queued(
        id=workload.id, offerer=envelope.offerer, priority=workload.priority,
        deadline=envelope.deadline, arrived_at=now, resources=envelope.needs.resources,
    )
    start = plan_starts(
        target, hosted[target.id], [*store.queued(target.id), me], now=now, policy=policy
    )[workload.id]
    starts_now = answer.ok and start == now
    until = None if starts_now else (start if start is not None and start > now else answer.not_before)
    wall = timedelta(seconds=envelope.needs.resources.wall_clock_seconds)
    if envelope.deadline is not None:
        begins = now if starts_now else until
        if begins is None or begins + wall > envelope.deadline:
            when = "no start can be promised" if begins is None else f"it could not finish before {(begins + wall).isoformat()}"
            late = Refusal(
                "deadline_cannot_be_met",
                f"the deadline is {envelope.deadline.isoformat()} and on {target.id} {when}",
                "offer it with a later deadline, or let it take the pool's fallback now",
                target.id,
            )
            evidence.append(_evidence("afford", "no", code=late.code, not_before=until.isoformat() if until else None))
            evidence.append(_evidence("match", "yes", target=target.id, receipt=chosen.receipt))
            return refuse([late], capacity=True)
    evidence.append(
        _evidence(
            "afford", "yes" if starts_now else LATER,
            code="" if starts_now else "target_full",
            not_before=until.isoformat() if until else None,
        )
    )
    evidence.append(_evidence("match", "yes", target=target.id, receipt=chosen.receipt))

    # ---- admission binds: a steward is named and a run exists ------------------
    receipt = new_admission_receipt(
        workload_id=workload.id, chosen="admit" if starts_now else "queue", evidence=evidence, decided_at=now
    )
    run = new_run(workload)
    admitted = record.admit(
        workload, steward=steward, admission=receipt.id, run_id=run.id, queued=not starts_now
    )
    return close(
        receipt.chosen, admitted, receipt=receipt, target_id=target.id,
        queued_until=until, started=starts_now,
    )


__all__ = [
    "IDEMPOTENCY_WINDOW",
    "AdmissionResult",
    "Matcher",
    "NewRun",
    "admit",
    "default_guard",
    "default_matcher",
    "run_factory",
]
