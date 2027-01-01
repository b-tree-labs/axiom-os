# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``secrets.exposed`` — the leaked-credential closer (ADR-095).

`axi vault exposed <ref> --where transcript [--detail "…"] [--strategy K] [--value V]`

A credential that appears on any observable surface — a session transcript, a
pasted log, a chat message, a URL — is leaked, full stop. Assessing "how bad"
costs more than rotating. This skill encodes the response as one verb:

1. **Record the exposure** as an append-only event
   (``<state>/secrets/exposures.jsonl``) *before* attempting anything else —
   the exposure is a fact even if rotation then fails.
2. **Force-rotate** the ref by delegating to ``secrets.rotate`` with
   ``force=True`` (exposure always overrides cadence; a caller-supplied
   ``force=False`` is ignored).
3. **Record the rotation outcome** as a second event, linked by ref, so the
   audit trail answers "was that leak closed, and when?" without spelunking.

Like ``rotate``, this skill NEVER prints a secret value — only refs, surfaces,
and outcomes. If rotation fails the skill fails loudly with the exposure
already on record; retry with ``axi vault exposed`` (idempotent: another
exposure event is harmless) or ``axi vault rotate --force`` once the backend
issue is fixed.
"""

from __future__ import annotations

import time
from typing import Any

from axiom.infra.skills import SkillContext, SkillResult
from axiom.infra.state import locked_append_jsonl

from . import rotate as rotate_skill


def _brand_cli() -> str:
    """The command the operator actually typed.

    These lines said "axi" unconditionally, so a consumer distribution's CLI
    told the operator to run a command that does not exist on their machine.
    """
    try:
        from axiom.infra.branding import get_branding

        return get_branding().cli_name
    except Exception:  # noqa: BLE001
        return "axi"


def _without_values(detail: Any) -> Any:
    """The detail as recorded: a value pasted into it is redacted before it reaches the log."""
    if not isinstance(detail, str):
        return detail
    from axiom.infra.secret_scan import redact_values

    return redact_values(detail)[0]


def _exposure_log(ctx: SkillContext):
    return ctx.state_dir / "secrets" / "exposures.jsonl"


def run(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    raw_ref = params.get("ref")
    if not raw_ref:
        return SkillResult(
            ok=False, errors=["exposed needs a SecretRef (e.g. openbao://kv/data/x)"]
        )
    where = (params.get("where") or "").strip()
    if not where:
        return SkillResult(
            ok=False,
            errors=[
                "exposed needs --where — the surface the credential appeared on "
                "(transcript, log, chat, url, …)"
            ],
        )
    try:
        ref = rotate_skill.ref_for(raw_ref, ctx)
    except ValueError as exc:
        return SkillResult(ok=False, errors=[f"bad ref {raw_ref!r}: {exc}"])

    log = _exposure_log(ctx)
    log.parent.mkdir(parents=True, exist_ok=True)

    exposure = {
        "event": "exposure",
        "ts": time.time(),
        "ref": str(ref),
        "where": where,
        "detail": _without_values(params.get("detail")),
    }
    locked_append_jsonl(log, exposure)  # the fact lands before rotation is attempted
    actions = [f"recorded exposure of {ref} on {where!r} → {log}"]

    # Older vault backups still hold the leaked value. Mark them (names and fingerprints only) BEFORE
    # rotation, while the index still describes the exposed value: they leave `latest`, and the value
    # is withheld on restore. Purging them needs the recovery code: `vault scrub`.
    if ref.scheme == "foreign":
        from ..foreign import backup_hook

        tainted = backup_hook.taint_exposed(ctx.state_dir, ref.path, where)
        if tainted:
            actions.append(
                f"{len(tainted)} vault backup(s) hold the exposed value: excluded from `latest` and withheld "
                f"on restore. Purge it from them: `{_brand_cli()} vault scrub --name {ref.path}`"
            )

    rotate_params = dict(params)
    rotate_params["force"] = True  # exposure overrides cadence, always
    rotate_params["exposed"] = True  # a rotation that knows its reason can shorten the overlap
    rotate_params.pop("where", None)
    rotate_params.pop("detail", None)
    outcome = rotate_skill.run(rotate_params, ctx)

    rotation_event = {
        "event": "rotation",
        "ts": time.time(),
        "ref": str(ref),
        "ok": outcome.ok,
        "new_version": (outcome.value or {}).get("new_version") if outcome.ok else None,
        "errors": outcome.errors or None,
    }
    locked_append_jsonl(log, rotation_event)

    if not outcome.ok:
        return SkillResult(
            ok=False,
            errors=[
                *outcome.errors,
                "exposure is on record; rotation failed and must be retried "
                f"({_brand_cli()} vault rotate --force once the backend issue is fixed)",
            ],
            actions_taken=actions + list(outcome.actions_taken or []),
            value={"exposure": exposure, "rotation": None},
        )

    # The rotation that just succeeded already triggered the (debounced) post-change vault backup.
    return SkillResult(
        ok=True,
        value={"exposure": exposure, "rotation": outcome.value},
        actions_taken=actions + list(outcome.actions_taken or []),
    )
