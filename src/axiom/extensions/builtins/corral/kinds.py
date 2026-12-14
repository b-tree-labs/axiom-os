# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Kinds: namespaced, schema-checked extensions of the record types (spec-model-corral section 3).

A kind adds fields to one or more record types. It never removes or redefines a core field, it
sets the lookup policy for its records (a request cannot change it), and it may bring the hooks
its policy needs: a guard and a ranking for ``ranked``, a strict policy for ``strict``. A kind
added later never changes the lookup contract.

The core fields of each record type (spec 2.4) live in ``kind_fields`` under the reserved key
``core`` and are checked here against :data:`CORE_SCHEMAS`, so no kind can shadow them.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from .errors import Refused
from .records import HASHED_FIELDS, RECORD_TYPES

CORE_KIND = "axiom:record"
CORE_NAMESPACE = "axiom"
POLICIES = ("strict", "ranked")
_KIND_ID = re.compile(r"^[a-z][a-z0-9-]*:[a-z][a-z0-9-]*$")

#: Names a kind's schema may never declare: the core record's fields and the reserved ``core`` key.
RESERVED_FIELDS = frozenset(HASHED_FIELDS) | frozenset(
    {"core", "derived", "content_sha256", "created_at", "created_by", "source"})

_REFS = {"type": "array", "items": {"type": "string", "pattern": "^corral:"}}
_DATASET = {"type": "object", "required": ["dataset", "version"], "properties": {
    "dataset": {"type": "string"}, "version": {"type": "string"},
    "window": {"type": ["array", "null"], "items": {"type": "string"}, "minItems": 2, "maxItems": 2}}}
_VALIDATION = {"type": "object", "required": ["target", "hardware_class", "passed", "at"], "properties": {
    "target": {"type": "string", "pattern": "^corral:"}, "hardware_class": {"type": "string"},
    "latency_ms_p99": {"type": "number"}, "deadline_ms": {"type": "integer"}, "passed": {"type": "boolean"},
    "report": {"type": "object"}, "at": {"type": "string"}}}

#: Core fields per record type (spec 2.4). ``derived`` fields are listed in :data:`CORE_DERIVED`.
CORE_SCHEMAS: Mapping[str, Mapping[str, Any]] = {
    "trained_model": {"type": "object", "required": ["output_class"], "properties": {
        "output_class": {"enum": ["predicted", "estimated"]},
        "approximates": _REFS,
        "training_data": {"type": "array", "items": _DATASET},
        "validation": {"type": "array", "items": _VALIDATION}}},
    "input_model": {"type": "object", "required": ["code", "code_versions"], "properties": {
        "code": {"type": "string", "minLength": 1}, "code_versions": {"type": "string", "minLength": 1},
        "derived_from": _REFS, "written_from": {"type": "array", "items": {"type": "string"}},
        "benchmarks": {"type": "array", "items": _DATASET}}},
    "code": {"type": "object", "required": ["version"], "properties": {
        "version": {"type": "string", "minLength": 1},
        "requires_controlled_execution": {"type": "boolean"},
        "licence_servers": {"type": "array", "items": {"type": "string"}}}},
    "execution_target": {"type": "object", "required": ["executor", "placement"], "properties": {
        "executor": {"enum": ["host", "workspace", "node", "remote", "queue", "twin-host"]},
        "placement": {"enum": ["local", "site", "hosted", "peer"]},
        "dependencies": {"type": "array", "items": {"type": "object", "required": ["what", "address"], "properties": {
            "what": {"enum": ["artifact", "endpoint", "licence", "name-lookup", "queue", "other"]},
            "address": {"type": "string"}}}},
        "requires_controlled_execution": {"type": "boolean"},
        "hardware_class": {"type": "string"}}},
    "recipe": {"type": "object", "required": ["recipe"], "properties": {
        "recipe": {"type": "object"}, "reuse": {"type": "boolean"}}},
}
CORE_DERIVED: Mapping[str, frozenset[str]] = {
    "trained_model": frozenset(), "input_model": frozenset(), "code": frozenset(),
    "execution_target": frozenset({"reach"}), "recipe": frozenset({"executable"}),
}


class KindError(ValueError):
    """A kind declaration that is malformed, reuses a version, or claims a reserved name."""


@dataclass(frozen=True)
class Role:
    role: str
    signed: bool = False
    required: bool = False


#: ``guard(revision, request, mode) -> reason code | None``: a kind's own removals (ranked policy).
Guard = Callable[..., "str | None"]
#: ``rank(survivors, request) -> [(revision, score, features)]``: highest score first (ranked policy).
Rank = Callable[..., list]


@dataclass(frozen=True)
class KindSpec:
    """One kind (spec 3.1). ``schemas`` maps each record type it extends to a JSON Schema 2020-12 object."""

    id: str
    record_types: tuple[str, ...]
    schemas: Mapping[str, Mapping[str, Any]]
    schema_version: int
    policy: str
    roles: tuple[Role, ...] = ()
    adapter: str | None = None
    credibility_profile: str | None = None
    derived: tuple[str, ...] = ()
    #: URI schemes beyond the core ones, for a registry address or a local endpoint this kind declares.
    uri_schemes: tuple[str, ...] = ()
    title: str = ""
    guard: Guard | None = field(default=None, compare=False, repr=False)
    rank: Rank | None = field(default=None, compare=False, repr=False)
    #: ``admits(target, labels) -> bool``: whether a target may receive content with these labels. ``None``:
    #: every request label must be one of the target's labels.
    admits: Callable[..., bool] | None = field(default=None, compare=False, repr=False)
    #: A strict kind's request body (JSON Schema 2020-12), checked before its policy runs.
    strict_request_schema: Mapping[str, Any] | None = None
    #: The strict policy (spec 5.1): ``(request, candidates, now) -> StrictResult``. ``None`` refuses
    #: ``no_profile``. An extension outside the core may attach it (``sources.register_policy``).
    strict: Callable[..., Any] | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        if not _KIND_ID.match(self.id or ""):
            raise KindError(f"{self.id!r} is not a kind id; a kind is <namespace>:<kind>, lowercase kebab")
        if not self.record_types or any(t not in RECORD_TYPES for t in self.record_types):
            raise KindError(f"{self.id}: record_types must be a non-empty subset of {list(RECORD_TYPES)}")
        if self.policy not in POLICIES:
            raise KindError(f"{self.id}: policy must be one of {POLICIES}")
        if not isinstance(self.schema_version, int) or self.schema_version < 1:
            raise KindError(f"{self.id}: schema_version is a positive integer")
        for record_type, schema in self.schemas.items():
            if record_type not in self.record_types:
                raise KindError(f"{self.id}: a schema for {record_type}, which the kind does not extend")
            try:
                Draft202012Validator.check_schema(dict(schema))
            except SchemaError as exc:
                raise KindError(f"{self.id}: the {record_type} schema is not JSON Schema 2020-12: {exc.message}") from exc
            named = set(schema.get("properties") or {}) | set(schema.get("required") or ())
            clash = sorted(named & RESERVED_FIELDS)
            if clash:
                raise KindError(f"{self.id}: the {record_type} schema names core field {clash[0]!r}; a kind adds "
                                "fields and never redefines one")
        clash = sorted(set(self.derived) & RESERVED_FIELDS)
        if clash:
            raise KindError(f"{self.id}: derived field {clash[0]!r} is a core field")
        if self.strict_request_schema is not None:
            if self.policy != "strict":
                raise KindError(f"{self.id}: only a strict kind declares a strict request schema")
            try:
                Draft202012Validator.check_schema(dict(self.strict_request_schema))
            except SchemaError as exc:
                raise KindError(f"{self.id}: the strict request schema is not JSON Schema 2020-12: {exc.message}") from exc
        if self.policy == "strict" and self.guard is not None:
            raise KindError(f"{self.id}: a strict kind brings a strict policy, not a ranked guard")

    def signature(self) -> tuple:
        """What a version pins: everything but the hooks."""
        return (self.record_types, {k: dict(v) for k, v in self.schemas.items()}, self.policy, self.roles,
                self.adapter, self.credibility_profile, self.derived, self.uri_schemes,
                dict(self.strict_request_schema or {}))

    def summary(self) -> dict[str, Any]:
        return {"id": self.id, "title": self.title, "record_types": list(self.record_types),
                "schema_version": self.schema_version, "policy": self.policy,
                "roles": [{"role": r.role, "signed": r.signed, "required": r.required} for r in self.roles],
                "derived": list(self.derived), "adapter": self.adapter,
                "credibility_profile": self.credibility_profile}


CORE_KIND_SPEC = KindSpec(id=CORE_KIND, record_types=RECORD_TYPES, schemas={}, schema_version=1, policy="ranked",
                          title="A record with only its record type's core fields")


class KindRegistry:
    """The kinds records may be registered under. A changed kind must raise its version."""

    def __init__(self, specs: Iterable[KindSpec] = ()) -> None:
        self._kinds: dict[str, KindSpec] = {}
        for spec in specs:
            self.register(spec, core=spec.id.startswith(f"{CORE_NAMESPACE}:"))

    @classmethod
    def with_core(cls) -> KindRegistry:
        return cls([CORE_KIND_SPEC])

    def register(self, spec: KindSpec, *, core: bool = False) -> KindSpec:
        if spec.id.startswith(f"{CORE_NAMESPACE}:") and not core:
            raise KindError(f"{spec.id}: namespace {CORE_NAMESPACE!r} is reserved for core kinds")
        current = self._kinds.get(spec.id)
        if current is not None:
            if current.signature() == spec.signature() and current.schema_version == spec.schema_version:
                return current
            if spec.schema_version <= current.schema_version:
                raise KindError(f"{spec.id}: a changed kind raises schema_version above {current.schema_version}")
        self._kinds[spec.id] = spec
        return spec

    def attach(self, kind_id: str, **hooks: Any) -> KindSpec:
        """Attach policy hooks (``strict``, ``guard``, ``rank``, ``admits``) to a registered kind.

        Hooks are not part of a kind's version: the extension that owns the policy attaches it, so
        the core never imports that extension (ADR-297 D4: workloads attaches placement).
        """
        unknown = set(hooks) - {"strict", "guard", "rank", "admits"}
        if unknown:
            raise KindError(f"{kind_id}: no hook named {sorted(unknown)[0]!r}")
        spec = self._kinds.get(kind_id)
        if spec is None:
            raise KindError(f"{kind_id}: attach a policy to a registered kind")
        if "strict" in hooks and spec.policy != "strict":
            raise KindError(f"{kind_id} is {spec.policy}; a strict policy attaches only to a strict kind")
        self._kinds[kind_id] = dataclasses.replace(spec, **hooks)
        return self._kinds[kind_id]

    def get(self, kind_id: str) -> KindSpec | None:
        return self._kinds.get(kind_id)

    def all(self) -> list[KindSpec]:
        return [self._kinds[k] for k in sorted(self._kinds)]

    def resolve(self, kind_id: str, record_type: str) -> KindSpec:
        spec = self._kinds.get(kind_id)
        if spec is None:
            raise Refused("unknown_kind", f"no kind {kind_id!r} is registered here", "kind")
        if record_type not in spec.record_types:
            raise Refused("unknown_kind", f"kind {kind_id} does not extend {record_type}", "kind")
        return spec

    def check_fields(self, spec: KindSpec, record_type: str, kind_fields: Mapping[str, Any]) -> None:
        core = kind_fields.get("core")
        if not isinstance(core, Mapping):
            raise Refused("kind_fields_invalid", f"kind_fields.core holds the {record_type} core fields", "kind_fields.core")
        supplied = sorted(set(core) & CORE_DERIVED[record_type])
        if supplied:
            raise Refused("derived_supplied", f"{supplied[0]} is derived by Corral, never supplied",
                          f"kind_fields.core.{supplied[0]}")
        _validate(CORE_SCHEMAS[record_type], dict(core), "kind_fields.core")
        own = {k: v for k, v in kind_fields.items() if k != "core"}
        supplied = sorted(set(own) & set(spec.derived))
        if supplied:
            raise Refused("derived_supplied", f"{supplied[0]} is derived by Corral, never supplied",
                          f"kind_fields.{supplied[0]}")
        schema = spec.schemas.get(record_type)
        if schema is not None:
            _validate(schema, own, "kind_fields")
        elif own:
            raise Refused("kind_fields_invalid", f"kind {spec.id} declares no fields for {record_type}",
                          f"kind_fields.{sorted(own)[0]}")


def _validate(schema: Mapping[str, Any], value: Any, prefix: str) -> None:
    errors = sorted(Draft202012Validator(dict(schema)).iter_errors(value), key=lambda e: list(e.absolute_path))
    if not errors:
        return
    err = errors[0]
    parts = [str(p) for p in err.absolute_path]
    if err.validator == "required" and not parts:
        missing = next((r for r in err.validator_value if r not in (value or {})), "")
        parts = [missing] if missing else []
    path = ".".join([prefix, *parts]) if parts else prefix
    raise Refused("kind_fields_invalid", f"{path}: {err.message}", path)


__all__ = ["CORE_DERIVED", "CORE_KIND", "CORE_KIND_SPEC", "CORE_SCHEMAS", "POLICIES", "RESERVED_FIELDS",
           "KindError", "KindRegistry", "KindSpec", "Role"]
