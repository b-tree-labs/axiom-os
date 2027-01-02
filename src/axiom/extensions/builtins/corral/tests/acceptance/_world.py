# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Shared fixtures for the Corral acceptance rows: drafts of each record type and a test kind.

A plain module, not a ``conftest.py`` (test setup is a person's path, and nothing here needs
pytest's discovery).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from axiom.extensions.builtins.corral import kinds, records

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
HASH = "a" * 64

CORE_FIELDS_BY_TYPE: dict[str, dict[str, Any]] = {
    "trained_model": {"output_class": "predicted"},
    "input_model": {"code": "solver", "code_versions": ">=2,<3"},
    "code": {"version": "2.4.1"},
    "execution_target": {"executor": "host", "placement": "local", "hardware_class": "cpu-x86"},
    "recipe": {"recipe": {"intent": "build", "steps": []}},
}


def draft(record_type: str = "trained_model", *, name: str = "demo", revision: str = "1",
          kind: str = kinds.CORE_KIND, **extra: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "ref": f"corral:{name}@{revision}",
        "record_type": record_type,
        "kind": kind,
        "title": f"{name} {revision}",
        "owner": "@owner:site",
        "kind_fields": {"core": dict(CORE_FIELDS_BY_TYPE[record_type])},
    }
    d.update(extra)
    return d


def registry_with(*specs: kinds.KindSpec) -> kinds.KindRegistry:
    reg = kinds.KindRegistry.with_core()
    for spec in specs:
        reg.register(spec)
    return reg


def widget_kind(version: int = 1, schema: dict[str, Any] | None = None, **over: Any) -> kinds.KindSpec:
    base: dict[str, Any] = dict(
        id="test:widget",
        record_types=("trained_model",),
        schemas={"trained_model": schema or {
            "type": "object",
            "properties": {"size": {"type": "integer", "minimum": 1}, "colour": {"type": "string"}},
            "required": ["size"],
        }},
        schema_version=version,
        policy="ranked",
        roles=(kinds.Role("weights", signed=False, required=False),),
        derived=("score",),
    )
    base.update(over)
    return kinds.KindSpec(**base)


def build(d: dict[str, Any], reg: kinds.KindRegistry | None = None) -> records.Revision:
    return records.build_revision(d, kinds=reg or registry_with(), created_by="@agent:site", now=NOW)
