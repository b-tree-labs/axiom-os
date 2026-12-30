# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The one way the platform runs code it does not trust (ADR-20261207-1637).

A sandbox is a policy, a runtime that has passed the probe on this machine, and one
channel. It is a place, not the work done in it (a call, a run, a workload)::

    from axiom.infra.sandbox import Mount, SandboxPolicy, open_session

    policy = SandboxPolicy(mounts=(Mount("kit", "/path/to/kit"),))
    with open_session(policy, modules=["/path/to/kit/conform/rows.py"]) as session:
        out = session.call("normalize", {"ref": "example/frame-v1", "records": [...]})

``open_session`` refuses, with the reason and the fix, when the policy breaks a rule,
when no runtime on this machine has passed the probe at the grade asked, or when the
session's canary fails. There is no other way to run the code and nothing falls back.
"""

from __future__ import annotations

from collections.abc import Sequence

from . import probe as _probe
from .channel import Offered
from .policy import (
    OPEN_WEB,
    Attach,
    Lifetime,
    Limits,
    Mount,
    PolicyRefused,
    SandboxPolicy,
    State,
    Tier,
)
from .probe import DEVELOPMENT, FAILED, PRODUCTION, ProbeReport, ProbeStore
from .runtimes import Refusal, Runtime, SandboxRefused, known_runtimes, sweep
from .session import GuestFailed, SandboxError, Session, SessionEnded

_store: ProbeStore | None = None


def default_store() -> ProbeStore:
    """Probe results for this node, kept in its state directory."""
    global _store
    if _store is None:
        from axiom.infra.paths import get_platform_state_dir

        _store = ProbeStore(get_platform_state_dir() / "sandbox" / "probe.json")
    return _store


def select_runtime(
    policy: SandboxPolicy,
    *,
    least: str = PRODUCTION,
    candidates: Sequence[Runtime] | None = None,
    store: ProbeStore | None = None,
) -> Runtime:
    """The first runtime on this machine that has passed the probe at ``least`` grade."""
    try:
        policy.check()
    except PolicyRefused as exc:
        raise SandboxRefused(
            [Refusal("sandbox.policy_refused", str(exc), "correct the policy")]
        ) from None
    store = store if store is not None else default_store()
    refusals: list[Refusal] = []
    for runtime in candidates if candidates is not None else known_runtimes():
        if runtime.unavailable() is not None:
            continue
        if not policy.accepts(runtime.tier):
            refusals.append(
                Refusal(
                    "sandbox.tier_not_available",
                    f"the policy needs the {policy.tier.value} tier and {runtime.name} is "
                    f"{runtime.tier.value} tier",
                    "no kernel-tier runtime is built yet; this work cannot run on this node",
                )
            )
            continue
        failed = _probe.refusal(_probe.ensure(runtime, policy, store), least=least)
        if failed is None:
            return runtime
        refusals.append(failed)
    if not refusals:
        refusals.append(
            Refusal(
                "sandbox.no_runtime",
                "this machine has no sandbox runtime",
                "install bubblewrap on Linux; macOS uses its own sandbox-exec",
            )
        )
    raise SandboxRefused(refusals)


def open_session(
    policy: SandboxPolicy,
    modules: Sequence[str] = (),
    *,
    offered: Offered | None = None,
    max_calls: int | None = 1000,
    least: str = PRODUCTION,
    runtime: Runtime | None = None,
    store: ProbeStore | None = None,
) -> Session:
    """Start a sandbox under ``policy`` with ``modules`` loaded, and open its channel.

    ``least`` is the probe grade the caller accepts: ``production`` on a node that
    serves others, ``development`` only for an author trying code on their own machine.
    """
    chosen = select_runtime(
        policy, least=least, candidates=[runtime] if runtime is not None else None, store=store
    )
    child = chosen.start(policy, modules)
    session = Session(
        child,
        offered=offered,
        max_calls=max_calls,
        wall_clock_seconds=policy.limits.wall_clock_seconds,
        max_frame_bytes=policy.limits.reply_bytes,
    )
    try:
        session.hello()
        failed = _probe.canary(session)
    except BaseException:
        session.close()
        raise
    if failed is not None:
        session.close()
        raise SandboxRefused([failed])
    return session


__all__ = [
    "DEVELOPMENT",
    "FAILED",
    "OPEN_WEB",
    "PRODUCTION",
    "Attach",
    "GuestFailed",
    "Lifetime",
    "Limits",
    "Mount",
    "PolicyRefused",
    "ProbeReport",
    "ProbeStore",
    "Refusal",
    "Runtime",
    "SandboxError",
    "SandboxPolicy",
    "SandboxRefused",
    "Session",
    "SessionEnded",
    "State",
    "Tier",
    "default_store",
    "open_session",
    "select_runtime",
    "sweep",
]
