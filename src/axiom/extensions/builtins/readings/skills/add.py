# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``readings.add``: declare a readings instrument and verify it (ADR-238 D5 ``connect`` then ``verify``).

The declaration is checked first: a name, a channel map that says what each channel is,
a source kind and its settings, and the channels against the map. Then it is written and
verified; an instrument that does not verify is declared but inactive, and the result
says why and how to fix it.
"""

from __future__ import annotations

from typing import Any

from axiom.infra.skills import SkillContext, SkillResult

from ..connector import (
    DEFAULT_MAX_JOURNAL_MB,
    DEFAULT_SENSITIVITY,
    ReadingsConnector,
    connect,
    connector_path,
    verify,
)
from ..sources import InvalidSourceConfig, UnknownSourceKind, source_kind, source_kinds
from ._common import command, instrument_name, refuse, state_dir


def _size(raw: Any) -> Any:
    if raw is None or raw == "":
        return DEFAULT_MAX_JOURNAL_MB
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return raw


def run(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    sd = state_dir(ctx)
    name = instrument_name(params)
    kind_name = str(params.get("kind") or "").strip()
    known = ", ".join(k.kind for k in source_kinds())
    if not name:
        return refuse("name the instrument", "pass a name like meter-1")
    if not kind_name:
        return refuse("name the instrument's reader", f"pass kind, one of: {known}")
    try:
        kind = source_kind(kind_name)
    except UnknownSourceKind as exc:
        return refuse(str(exc), f"pass kind, one of: {known}")

    given = {k: v for k, v in dict(params.get("source") or {}).items() if k != "kind"}
    source: dict[str, Any] = {"kind": kind.kind}
    for param in kind.params:
        value = given.pop(param.name, params.get(param.name))
        if value in (None, ""):
            value = param.default
        if value is not None:
            source[param.name] = param.value(value)
    source.update(given)

    connector = ReadingsConnector(
        name=name,
        source=source,
        channel_map=str(params.get("channel_map") or "").strip(),
        credential_ref=str(params.get("credential_ref") or "").strip() or None,
        sensitivity=str(params.get("sensitivity") or DEFAULT_SENSITIVITY),
        max_journal_mb=_size(params.get("max_journal_mb")),
    )
    try:
        path = connect(connector, state_dir=sd)
    except InvalidSourceConfig as exc:
        return refuse(str(exc), exc.fix)
    except UnknownSourceKind as exc:
        return refuse(str(exc), f"pass kind, one of: {known}")
    except FileExistsError as exc:
        return refuse(
            str(exc),
            f"choose another name, or edit {connector_path(name, state_dir=sd)} and run "
            f"`{command()} verify {name}`",
        )

    record = verify(name, state_dir=sd)
    actions = [f"declared readings instrument {name} ({kind.kind}) at {path}"]
    value = {
        "resource": "readings_instrument",
        "name": name,
        "kind": kind.kind,
        "path": str(path),
        "verify": record.as_dict(),
        "active": record.ok,
    }
    if record.ok:
        report = record.report or {}
        actions.append(f"verified {name}: {report.get('records')} records")
        return SkillResult(ok=True, value=value, actions_taken=actions)
    return SkillResult(
        ok=False,
        value=value,
        errors=[
            f"declared {name}, but it did not verify, so it is not active: {record.error}. "
            f"Fix: {record.fix}"
        ],
        actions_taken=actions,
    )


__all__ = ["run"]
