# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Keep the database at the version of the code, on every kind of install.

``axi update`` migrates, but an install updated any other way (a source checkout moved
with git, a package upgraded in place) never ran its migrations, and one install fell
about forty revisions behind. Every scheduled job that touched a new column then failed,
once a minute.

The Background Service, which runs on every platform and install kind, calls
:func:`migration_fingerprint` each tick and, when the migrations on disk differ from the
last successful update, runs this module as a child process: every extension is brought
to its head through :func:`axiom.infra.db.provision_extension`. Migrations only add
(ADR-182); a revision that removes what an older release still reads stays held, exactly
as ``db migrate upgrade`` holds it, and is reported, never forced. Once every extension is
at its head (or held), jobs the scheduler paused because the database was behind are
resumed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

#: The reason a schedule is paused for, and how the update knows which pauses are its own.
SCHEMA_PAUSE_REASON = "paused: the database is behind this version; resumes after the schema update"

_SCHEMA_ERROR = re.compile(r"\b(UndefinedTable|UndefinedColumn)\b")


def is_schema_error(text: str | None) -> bool:
    """Whether a failure is the database lacking a table or column the code expects."""
    return bool(text) and bool(_SCHEMA_ERROR.search(str(text)))


def migration_fingerprint(extensions: Iterable[tuple[str, Path]] | None = None) -> str:
    """A short digest of every extension's revision files: it changes when a revision ships."""
    if extensions is None:
        from axiom.infra.db import extensions_with_migrations

        extensions = extensions_with_migrations()
    entries = []
    for name, directory in sorted(extensions, key=lambda e: e[0]):
        versions = Path(directory) / "versions"
        files = sorted(p.name for p in versions.glob("*.py")) if versions.is_dir() else []
        entries.append([name, files])
    return hashlib.sha256(json.dumps(entries).encode()).hexdigest()[:16]


def _resume_paused_for_schema() -> int:
    from sqlalchemy import select

    from axiom.extensions.builtins.schedule import api
    from axiom.extensions.builtins.schedule import store as pulse_store
    from axiom.extensions.builtins.schedule.db_models import ScheduleDefinition

    with pulse_store.session_scope() as session:
        ids = list(session.execute(
            select(ScheduleDefinition.id).where(
                ScheduleDefinition.state == "paused",
                ScheduleDefinition.paused_reason == SCHEMA_PAUSE_REASON,
            )
        ).scalars())
    for schedule_id in ids:
        api.resume(schedule_id)
    return len(ids)


def update_all(
    *,
    extensions: Iterable[tuple[str, Any]] | None = None,
    provision: Callable[[str], Any] | None = None,
    resume: Callable[[], int] | None = None,
) -> dict[str, Any]:
    """Bring every extension to its head; resume schema-paused jobs when that succeeds."""
    if extensions is None or provision is None:
        from axiom.infra.db import extensions_with_migrations, provision_extension

        extensions = extensions if extensions is not None else extensions_with_migrations()
        provision = provision or provision_extension
    results = [provision(name) for name, _ in extensions]
    current = all(r.ok or getattr(r, "skipped", "") or getattr(r, "held", "") for r in results)
    resumed = 0
    if current:
        try:
            resumed = (resume or _resume_paused_for_schema)()
        except Exception:  # noqa: BLE001 - the jobs stay paused and the next update retries
            current = False
    return {"ok": current, "results": [r.summary for r in results], "resumed": resumed}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bring the database to the version of the code.")
    parser.add_argument("--state", required=True, help="where to record the outcome")
    parser.add_argument("--fingerprint", required=True, help="the migrations this run brings in")
    args = parser.parse_args(argv)
    try:
        outcome = update_all()
    except Exception as exc:  # noqa: BLE001 - recorded, retried later; never a crash loop
        outcome = {"ok": False, "results": [f"schema update could not run: {type(exc).__name__}"], "resumed": 0}
    state = Path(args.state)
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"fingerprint": args.fingerprint, "at": time.time(), **outcome}, indent=1))
    return 0 if outcome["ok"] else 1


__all__ = [
    "SCHEMA_PAUSE_REASON",
    "is_schema_error",
    "main",
    "migration_fingerprint",
    "update_all",
]


if __name__ == "__main__":
    raise SystemExit(main())
