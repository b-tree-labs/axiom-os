# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``readings.status``: every instrument's capture and counters, with no credential in any of it."""

from __future__ import annotations

from typing import Any

from axiom.infra.skills import SkillContext, SkillResult

from ..connector import ConnectorNotFound, NotAReadingsConnector
from ..status import all_status
from ._common import command, instrument_name, refuse, state_dir


def run(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    name = instrument_name(params) or None
    try:
        rows = all_status(state_dir=state_dir(ctx), name=name)
    except (ConnectorNotFound, NotAReadingsConnector) as exc:
        return refuse(str(exc), f"`{command()} list` shows the declared instruments")
    from ..boot import service_status

    return SkillResult(value={"instruments": rows, "service": service_status(state_dir(ctx))})


__all__ = ["run"]
