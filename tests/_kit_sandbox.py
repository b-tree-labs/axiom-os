# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""For tests only: kit code gets a process on a machine whose sandbox cannot start.

A kit's ``conform/`` files run in a sandbox (ADR-20261207-1637), and the product never
falls back: a machine with no runtime that passed the probe is refused. The unit suite
also runs on runners with no runtime, and there the kit rows are about the kit, not the
confinement. So on such a machine the guest loop runs as a plain child process: the same
loop, the same channel, no confinement.

The per-system lane (``sandbox-runtimes``) sets ``AXIOM_SANDBOX_REQUIRE_RUNTIME=1``, and
there nothing is substituted: the same rows run on the real runtime or fail.
"""

from __future__ import annotations

import os
from typing import Any

_USE_PLAIN = {"decided": False}


def plain_session(policy: Any, modules: list[str], offered: Any = None) -> Any:
    from axiom.infra.sandbox.runtimes import Runtime
    from axiom.infra.sandbox.session import Session

    class Plain(Runtime):
        name = "plain-process-for-tests"

        def unavailable(self) -> None:
            return None

        def version(self) -> str:
            return "0"

        def confine(self, policy, inner, env, place, scratch):  # noqa: ANN001, ARG002
            return list(inner), ()

    child = Plain().start(policy, modules)
    session = Session(
        child,
        offered=offered,
        wall_clock_seconds=policy.limits.wall_clock_seconds,
        max_frame_bytes=policy.limits.reply_bytes,
    )
    try:
        session.hello()
    except BaseException:
        session.close()
        raise
    return session


def kit_code_has_a_process(monkeypatch: Any) -> None:
    """Patch the kit's ``open_guest`` so a refused sandbox becomes a plain child process."""
    from axiom.extensions.builtins.data_platform.kit import sandboxed
    from axiom.infra.sandbox import SandboxRefused

    real = sandboxed.open_guest
    required = os.environ.get("AXIOM_SANDBOX_REQUIRE_RUNTIME") == "1"

    def open_guest(policy: Any, modules: list[str], offered: Any = None) -> Any:
        if _USE_PLAIN["decided"]:
            return plain_session(policy, modules, offered)
        try:
            return real(policy, modules, offered)
        except SandboxRefused:
            if required:
                raise
            _USE_PLAIN["decided"] = True
            return plain_session(policy, modules, offered)

    monkeypatch.setattr(sandboxed, "open_guest", open_guest)
