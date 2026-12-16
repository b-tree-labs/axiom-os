# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``workloads``: one path for delegated work (ADR-297). This is slice A0, the contract.

Types, tables and pure functions only: the five forms, the workload record and
its link to a run, needs and execution targets with the strict fit, the backend
interface, kind declarations, the two node function names and the fallback
plan. Nothing here runs, listens, stores or connects. See ``docs/spec.md``.
"""

from __future__ import annotations

from axiom.extensions.builtins.workloads.adapters.container import (
    CacheMount,
    ContainerBackend,
    ContainerRefused,
    ContainerSpec,
    OutputLimits,
)
from axiom.extensions.builtins.workloads.adapters.fake import BackendCall, FakeBackend
from axiom.extensions.builtins.workloads.backend import (
    Backend,
    BackendHandle,
    BackendState,
    NotFinished,
    UnknownHandle,
)
from axiom.extensions.builtins.workloads.cap import (
    CapacityGroupNotSetUp,
    CapRoom,
    ResourceGroup,
    default_cap,
    resolve_resource_group,
    room,
)
from axiom.extensions.builtins.workloads.fallback import (
    DEFAULT_FALLBACK,
    FallbackAction,
    FallbackPlan,
    FallbackResolution,
    resolve_fallback,
)
from axiom.extensions.builtins.workloads.fit import (
    Egress,
    ExecutionTarget,
    Fit,
    Isolation,
    Match,
    Needs,
    Placement,
    Reach,
    Refusal,
    Resources,
    fits,
    match,
)
from axiom.extensions.builtins.workloads.forms import (
    PROMOTIONS,
    Form,
    FormError,
    Promotion,
    PromotionRefused,
    classify,
    heavier_than_needed,
    promote,
)
from axiom.extensions.builtins.workloads.functions import (
    CAPACITY,
    EQUIPMENT_FUNCTIONS,
    INTAKE,
    WORKLOAD_FUNCTIONS,
    CapacityRefused,
    check_node_functions,
    lends_capacity,
    runs_intake,
)
from axiom.extensions.builtins.workloads.kinds import (
    DECLARED_KINDS,
    FIRST_RELEASE_KINDS,
    KindError,
    KindRegistry,
    UnknownKind,
    WorkloadKind,
    declared_kinds,
)
from axiom.extensions.builtins.workloads.record import (
    REASON_HELD,
    REASON_QUEUED,
    RUN_STATE_TO_TASK_STATE,
    SUBMITTED_REASONS,
    TRANSITIONS,
    WORKLOAD_ID_PREFIX,
    IllegalWorkloadTransition,
    Workload,
    admit,
    advance,
    new_workload,
    new_workload_id,
    offer_key,
    reject,
    same_offer,
    with_reason,
)

__all__ = [
    "CAPACITY",
    "DECLARED_KINDS",
    "DEFAULT_FALLBACK",
    "EQUIPMENT_FUNCTIONS",
    "FIRST_RELEASE_KINDS",
    "INTAKE",
    "PROMOTIONS",
    "REASON_HELD",
    "REASON_QUEUED",
    "RUN_STATE_TO_TASK_STATE",
    "SUBMITTED_REASONS",
    "TRANSITIONS",
    "WORKLOAD_FUNCTIONS",
    "WORKLOAD_ID_PREFIX",
    "Backend",
    "BackendCall",
    "BackendHandle",
    "BackendState",
    "CacheMount",
    "CapRoom",
    "CapacityGroupNotSetUp",
    "CapacityRefused",
    "ContainerBackend",
    "ContainerRefused",
    "ContainerSpec",
    "Egress",
    "ExecutionTarget",
    "FakeBackend",
    "FallbackAction",
    "FallbackPlan",
    "FallbackResolution",
    "Fit",
    "Form",
    "FormError",
    "IllegalWorkloadTransition",
    "Isolation",
    "KindError",
    "KindRegistry",
    "Match",
    "Needs",
    "NotFinished",
    "OutputLimits",
    "Placement",
    "Promotion",
    "PromotionRefused",
    "Reach",
    "Refusal",
    "ResourceGroup",
    "Resources",
    "UnknownHandle",
    "UnknownKind",
    "Workload",
    "WorkloadKind",
    "admit",
    "advance",
    "check_node_functions",
    "classify",
    "declared_kinds",
    "default_cap",
    "fits",
    "heavier_than_needed",
    "lends_capacity",
    "match",
    "new_workload",
    "new_workload_id",
    "offer_key",
    "promote",
    "reject",
    "resolve_fallback",
    "resolve_resource_group",
    "room",
    "runs_intake",
    "same_offer",
    "with_reason",
]

# ---- slice A1: admission and matching. Appended, so the contract above reads as it did. ----
# ``admit`` above is the record's transition (A0). The admission decision is exported as
# ``admit_offer``; it is ``admission.admit``.
from axiom.extensions.builtins.workloads.admission import (  # noqa: E402
    IDEMPOTENCY_WINDOW,
    AdmissionResult,
    default_guard,
    run_factory,
)
from axiom.extensions.builtins.workloads.admission import admit as admit_offer  # noqa: E402
from axiom.extensions.builtins.workloads.admission import (  # noqa: E402
    Matcher,
    default_matcher,
)
from axiom.extensions.builtins.workloads.afford import (  # noqa: E402
    Afford,
    AffordAsk,
    Hosted,
    all_of,
    free_fraction,
    within_cap,
)
from axiom.extensions.builtins.workloads.envelope import (  # noqa: E402
    ENVELOPE_TYPE,
    ENVELOPE_VERSION,
    EnvelopeError,
    OfferEnvelope,
    body_digest,
    canonical_body,
    envelope_from_document,
    envelope_to_document,
    offer_from_text,
    offer_to_body,
)
from axiom.extensions.builtins.workloads.afford_node import node_afford  # noqa: E402
from axiom.extensions.builtins.workloads.events import bus_publisher  # noqa: E402
from axiom.extensions.builtins.workloads.inbound import (  # noqa: E402
    RESULT_TYPE,
    Heard,
    receive_offer,
    result_document,
    verify_result_document,
)
from axiom.extensions.builtins.workloads.joins import Join, JoinOutcome, join  # noqa: E402
from axiom.extensions.builtins.workloads.lifecycle import Expired, Host  # noqa: E402
from axiom.extensions.builtins.workloads.queue import (  # noqa: E402
    QueuePolicy,
    Queued,
    next_to_start,
    order,
    plan_starts,
)
from axiom.extensions.builtins.workloads.receipts import (  # noqa: E402
    AdmissionReceipt,
    StateReceipt,
    verify_chain,
)
from axiom.extensions.builtins.workloads.store import (  # noqa: E402
    InMemoryWorkloadStore,
    StoreError,
    WorkloadEntry,
    WorkloadStore,
)

__all__ += [
    "ENVELOPE_TYPE",
    "ENVELOPE_VERSION",
    "IDEMPOTENCY_WINDOW",
    "RESULT_TYPE",
    "AdmissionReceipt",
    "AdmissionResult",
    "Afford",
    "AffordAsk",
    "EnvelopeError",
    "Expired",
    "Heard",
    "Host",
    "Hosted",
    "InMemoryWorkloadStore",
    "Join",
    "JoinOutcome",
    "Matcher",
    "OfferEnvelope",
    "QueuePolicy",
    "Queued",
    "StateReceipt",
    "StoreError",
    "WorkloadEntry",
    "WorkloadStore",
    "admit_offer",
    "all_of",
    "body_digest",
    "bus_publisher",
    "canonical_body",
    "default_guard",
    "default_matcher",
    "envelope_from_document",
    "envelope_to_document",
    "free_fraction",
    "join",
    "next_to_start",
    "node_afford",
    "offer_from_text",
    "offer_to_body",
    "order",
    "plan_starts",
    "receive_offer",
    "result_document",
    "run_factory",
    "verify_chain",
    "verify_result_document",
    "within_cap",
]

# Placement is one registry lookup (ADR-297 D4): this extension's match is the
# execution-target kind's strict policy. Nothing happens when the registry is absent.
from axiom.extensions.builtins.workloads import corral_policy as _corral_policy  # noqa: E402

_corral_policy.register()
