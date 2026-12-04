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
