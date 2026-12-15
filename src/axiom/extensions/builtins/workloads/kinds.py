# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Workload kinds: what may be offered, who stewards it, and its two schemas (ADR-297 D8).

A kind's schemas are JSON Schema objects, the same style a skill uses for its
``input_schema``. This module declares kinds as data and holds them in a small
registry. It validates nothing against them and builds nothing for them: a kind
with ``first_release = False`` is a row the contract carries from the start,
and its schemas are filled in by the slice that implements it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from axiom.extensions.builtins.agents.a2a.vocabulary import VocabularyError, parse_principal

_KIND_NAME = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")


class KindError(ValueError):
    """A kind declaration that is malformed, or declared twice."""


class UnknownKind(LookupError):
    """A kind nobody declared."""


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(v) for v in value)
    return value


def _schema(value: Any, what: str, kind: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or value.get("type") != "object":
        raise KindError(f"the {what} schema of {kind or 'a kind'} must be a JSON Schema object")
    return _freeze(value)


@dataclass(frozen=True)
class WorkloadKind:
    name: str
    """Namespaced: ``<area>.<what>``, lower case."""
    steward: str
    """The agent responsible for work of this kind, as a principal. Empty when the
    steward is whichever extension owns the thing the work is about."""
    summary: str
    input_schema: Mapping[str, Any]
    output_schema: Mapping[str, Any]
    steward_rule: str = ""
    """Who stewards it, in words, when ``steward`` is empty."""
    first_release: bool = False

    def __post_init__(self) -> None:
        if not _KIND_NAME.match(self.name or ""):
            raise KindError(f"{self.name!r} is not a kind name; a kind is <area>.<what>, lower case")
        if self.steward:
            try:
                parse_principal(self.steward)
            except VocabularyError as exc:
                raise KindError(f"the steward of {self.name} must be a principal: {exc}") from exc
        elif not self.steward_rule:
            raise KindError(f"{self.name} names a steward, or says in words who it is")
        object.__setattr__(self, "input_schema", _schema(self.input_schema, "input", self.name))
        object.__setattr__(self, "output_schema", _schema(self.output_schema, "output", self.name))


class KindRegistry:
    """The kinds that may be offered. Each is declared once."""

    def __init__(self, kinds: Iterable[WorkloadKind] = ()) -> None:
        self._kinds: dict[str, WorkloadKind] = {}
        for kind in kinds:
            self.register(kind)

    def register(self, kind: WorkloadKind) -> WorkloadKind:
        if kind.name in self._kinds:
            raise KindError(f"the kind {kind.name} is already declared")
        self._kinds[kind.name] = kind
        return kind

    def get(self, name: str) -> WorkloadKind:
        try:
            return self._kinds[name]
        except KeyError:
            declared = ", ".join(self.names()) or "none"
            raise UnknownKind(
                f"no workload kind is called {name!r}; the declared kinds are {declared}"
            ) from None

    def names(self) -> tuple[str, ...]:
        return tuple(self._kinds)

    def __contains__(self, name: object) -> bool:
        return name in self._kinds


#: A schema for a kind whose slice has not been built: an object, contents undecided.
_OPEN: dict[str, Any] = {"type": "object"}

#: What a forge's queued-job event carries and what a runner for it needs, read from the
#: control service this path replaces. The forge intake (a later slice) fills these.
_BUILD_JOB_INPUT: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "repository",
        "repository_private",
        "run_id",
        "job_id",
        "job",
        "head_sha",
        "head_repository",
        "fork",
        "labels",
    ],
    "properties": {
        "repository": {
            "type": "string",
            "description": "The repository the job belongs to, as owner/name.",
        },
        "repository_private": {
            "type": "boolean",
            "description": "Whether that repository is private. The first backend hosts private code only.",
        },
        "run_id": {
            "type": "string",
            "description": "The forge's id for the workflow run the job is part of.",
        },
        "run_attempt": {
            "type": "integer",
            "minimum": 1,
            "description": "Which attempt of the run this is; a re-run after a lost host counts up.",
        },
        "job_id": {"type": "string", "description": "The forge's id for the queued job."},
        "job": {"type": "string", "description": "The job's name in its workflow."},
        "head_sha": {"type": "string", "description": "The commit the job builds."},
        "head_repository": {
            "type": "string",
            "description": "The repository the commit comes from, as owner/name.",
        },
        "fork": {
            "type": "boolean",
            "description": "Whether the commit comes from a fork: the head repository is not the repository.",
        },
        "labels": {
            "type": "array",
            "items": {"type": "string"},
            "description": "The runner labels the job asks for, all of them.",
        },
        "size": {
            "type": "string",
            "description": "The size class the job asks for, when one of its labels names one.",
        },
    },
}

_BUILD_JOB_OUTPUT: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["conclusion", "runner_name"],
    "properties": {
        "conclusion": {"type": "string", "enum": ["success", "failure", "cancelled"]},
        "runner_name": {
            "type": "string",
            "description": "The single-use runner that took the job, as the forge names it "
            "in its completed event.",
        },
        "host_lost": {
            "type": "boolean",
            "description": "Whether the job ended because its host was taken away, so a "
            "re-run is not a retry of a real failure.",
        },
        "log_ref": {"type": "string", "description": "A pointer to the job's log."},
        "artifacts": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Pointers to the outputs the job declared.",
        },
    },
}


def _later(name: str, summary: str, *, steward: str = "", steward_rule: str = "") -> WorkloadKind:
    return WorkloadKind(
        name=name,
        steward=steward,
        steward_rule=steward_rule,
        summary=summary,
        input_schema=_OPEN,
        output_schema=_OPEN,
    )


#: Every kind the design names. Only ``build.job`` belongs to the first release.
DECLARED_KINDS: tuple[WorkloadKind, ...] = (
    WorkloadKind(
        name="build.job",
        steward="@rivet",
        summary="One forge job, hosted on the organization's own capacity.",
        input_schema=_BUILD_JOB_INPUT,
        output_schema=_BUILD_JOB_OUTPUT,
        first_release=True,
    ),
    _later("build.batch", "A test suite on a queue.", steward="@rivet"),
    _later("publish.mirror", "Private work published to its public place.", steward="@press"),
    _later(
        "agent.work",
        "Work one agent accepts from another.",
        steward_rule="the extension that receives the work",
    ),
    _later("fix.attempt", "A repair written by a model, tried in isolation.", steward="@rivet"),
    _later(
        "compute.run",
        "One input model run on a code.",
        steward_rule="the extension that owns the code's kind",
    ),
    _later("data.assemble", "Build a versioned training set.", steward="@plinth"),
    _later(
        "compute.train",
        "Train a model from a versioned training set.",
        steward_rule="the extension that owns the model's kind",
    ),
    _later(
        "compute.validate",
        "Validate a trained model.",
        steward_rule="the extension that owns the model's kind",
    ),
)

FIRST_RELEASE_KINDS: tuple[str, ...] = tuple(k.name for k in DECLARED_KINDS if k.first_release)


def declared_kinds() -> KindRegistry:
    """A new registry holding every declared kind."""
    return KindRegistry(DECLARED_KINDS)


__all__ = [
    "DECLARED_KINDS",
    "FIRST_RELEASE_KINDS",
    "KindError",
    "KindRegistry",
    "UnknownKind",
    "WorkloadKind",
    "declared_kinds",
]
