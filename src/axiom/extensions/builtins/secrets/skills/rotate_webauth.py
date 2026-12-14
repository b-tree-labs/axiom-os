# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Provider-native rotation of the web sign-in key pair, in the vault.

``axi vault rotate webauth-signing-key`` and ``axi vault exposed
webauth-signing-key --where transcript`` land here. The node mints its own
signing key, so there is no issuer to call and nobody needs to paste anything:
a new key of the same type becomes active, the old one joins
``webauth-retired-keys`` with a retire-after time, and retired keys past their
time are dropped (``axiom.webauth.rotation``). Serving processes pick the
change up from the vault without a restart (``axiom.webauth.keys``).

The window defaults to the longest sign-in lifetime the webauth configuration
allows, so nobody is signed out; ``--overlap`` sets it explicitly. Like every
rotation here it runs inside ``guarded_act`` (agent ``keep``, op class
``secrets.rotate``), so it is journaled, honours a pause, and records metadata
and key ids only.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from axiom.infra.skills import SkillContext, SkillResult
from axiom.policy.agent_action_guard import AgentAction, guarded_act

from ..foreign.store import ForeignCredentialStore

AGENT = "keep"
OP_CLASS = "secrets.rotate"


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="seconds")


def rotate_webauth(
    name: str, params: dict[str, Any], ctx: SkillContext, store: ForeignCredentialStore,
) -> SkillResult:
    from axiom.webauth import rotation

    if name != rotation.ACTIVE_NAME:
        return SkillResult(ok=False, errors=[
            f"provider {rotation.PROVIDER_KIND!r} rotates {rotation.ACTIVE_NAME!r} only; "
            f"{name!r} is not that key",
        ])
    if params.get("value"):
        return SkillResult(ok=False, errors=[
            f"{name!r} is minted by the node, not supplied: drop --value",
        ])
    raw_overlap = params.get("overlap")
    try:
        overlap = None if raw_overlap in (None, "") else float(raw_overlap)
    except (TypeError, ValueError):
        return SkillResult(ok=False, errors=[f"--overlap must be a number of seconds, not {raw_overlap!r}"])
    if overlap is None and params.get("exposed"):
        # A leak: the old key could sign forged sessions while it is retired, so it
        # verifies for one browser session, not the routine "remember me" window.
        overlap = rotation.leak_overlap().total_seconds()

    def read(entry: str) -> str | None:
        if not store.exists(entry):
            return None
        with store.get(entry) as secret:
            return secret.as_str()

    def write(entry: str, text: str) -> None:
        store.set(entry, text.encode("utf-8"), last_rotated_at=_iso(time.time()))

    outcome: dict[str, Any] = {}

    def do_one(_candidate: str) -> bool:
        try:
            outcome["report"] = rotation.rotate_signing_key(
                read, write, now=time.time(), overlap_seconds=overlap,
            )
            return True
        except (rotation.KeyRotationError, KeyError, RuntimeError, ValueError) as exc:
            outcome["error"] = f"rotation failed: {exc}"
            return False

    action = AgentAction(
        agent=AGENT,
        op_class=OP_CLASS,
        name="rotate_signing_key_pair",
        candidates=[name],
        reversible=True,
        metadata={"provider": rotation.PROVIDER_KIND, "surface": params.get("surface", "cli")},
    )
    from axiom.infra.state_snapshots import take_snapshot_before

    take_snapshot_before(f"secrets rotate {name}", state_dir=ctx.state_dir)
    decision = guarded_act(action, do_one=do_one, state_dir=ctx.state_dir)

    from .rotate_foreign import _action_id_for

    action_id = _action_id_for(ctx.state_dir, name)
    report = outcome.get("report")
    value: dict[str, Any] = {
        "name": name,
        "provider": rotation.PROVIDER_KIND,
        "rotated": report is not None,
        "action_id": action_id,
    }
    if report is not None:
        value.update(report.to_dict())
        value["new_version"] = report.new_kid
        value["retire_after_iso"] = _iso(report.retire_after)

    if not decision.proceed:
        return SkillResult(ok=False, value=value, errors=[
            f"rotation refused by the action guard: {decision.reason}",
        ])
    if report is None:
        return SkillResult(ok=False, value=value, errors=[outcome.get("error", "rotation did not complete")])

    actions = [
        f"rotated {name!r} in the vault: new key {report.new_kid} signs from now on",
        (
            f"the previous key {report.old_kid} verifies existing sessions until "
            f"{_iso(report.retire_after)} ({int(report.overlap_seconds)}s), then retires"
            if report.overlap_seconds
            else f"the previous key {report.old_kid} retired now: sessions it signed have ended"
        ),
    ]
    if report.pruned_kids:
        actions.append(f"dropped {len(report.pruned_kids)} retired key(s) past their time")
    actions.append(
        "serving processes reading the vault pick this up without a restart; "
        "one with WEBAUTH_SIGNING_KEY in its environment does not"
    )
    actions.append("journaled to the action ledger" + (f" (record {action_id})" if action_id else ""))
    from ..foreign import backup_hook

    actions += backup_hook.hint(backup_hook.after_change(ctx.state_dir, f"secrets rotate {name}"))
    return SkillResult(ok=True, value=value, actions_taken=actions)


__all__ = ["rotate_webauth"]
