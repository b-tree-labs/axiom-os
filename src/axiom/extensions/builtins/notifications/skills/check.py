# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``notifications.check``: is each tenant's notices file usable (prd-notices NT-CF-4)?

Validates the file against the schema Axiom ships (unknown keys refused), checks what the
schema cannot (time zones, working hours, a declared brand value the resolver would reject,
urgency thresholds outside their kind's bounds), and shows what each tenant resolves to:
its sender, brand, schedule, recipients by role and thresholds. Fails when any tenant has an
error. A site checks a file before deploying it with ``--file``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from axiom.infra.skills import SkillContext, SkillResult


def run(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    from axiom.extensions.builtins.notifications.comms_config import check_sites

    tenant = params.get("tenant")
    file = params.get("file")
    try:
        reports = check_sites(
            str(tenant) if tenant is not None else None,
            path=Path(str(file)).expanduser() if file else None,
        )
    except ValueError as exc:  # a tenant id that is not one
        return SkillResult(ok=False, errors=[str(exc)])
    errors = [f"{r['tenant']}: {e} ({r['file']})" for r in reports for e in r["errors"]]
    return SkillResult(
        ok=not errors,
        value={"resource": "notices_check", "tenants": reports},
        errors=errors,
    )


__all__ = ["run"]
