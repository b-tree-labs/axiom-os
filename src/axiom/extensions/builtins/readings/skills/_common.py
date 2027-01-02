# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""What every readings skill does the same way: name the instrument, find the state, say the fix."""

from __future__ import annotations

import functools
from collections.abc import Callable
from pathlib import Path
from typing import Any

from axiom.extensions.builtins.instrument.shared.state import InvalidInstrumentName, checked_name
from axiom.infra.skills import SkillContext, SkillResult


def cli() -> str:
    """The active distribution's program, for fixes that name another noun."""
    from ..naming import cli_name

    return cli_name()


def command() -> str:
    """``<cli> instrument readings``, for fixes that name a readings verb."""
    from ..naming import command as _command

    return _command()


def state_dir(ctx: SkillContext | None) -> Path:
    found = getattr(ctx, "state_dir", None)
    if found:
        return Path(found)
    from axiom.infra.paths import get_user_state_dir

    return get_user_state_dir()


def instrument_name(params: dict[str, Any]) -> str:
    return str(params.get("name") or "").strip()


def checks_the_name(
    fn: Callable[[dict[str, Any], SkillContext], SkillResult],
) -> Callable[[dict[str, Any], SkillContext], SkillResult]:
    """A verb that takes an existing instrument's name refuses one that is not a name.

    The name builds the instrument's paths, and it comes from outside: a command line, or
    an agent's call. It is checked here, once for every verb, before the verb does
    anything; the shared state refuses it again where the paths are built.
    """

    @functools.wraps(fn)
    def run(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
        name = instrument_name(params)
        if name:
            try:
                checked_name(name)
            except InvalidInstrumentName as exc:
                return SkillResult(ok=False, errors=[str(exc)])
        return fn(params, ctx)

    return run


def refuse(message: str, fix: str = "", **value: Any) -> SkillResult:
    return SkillResult(
        ok=False, value=value or None, errors=[f"{message}. Fix: {fix}" if fix else message]
    )


def need_name(verb: str) -> SkillResult:
    return refuse(
        f"name the instrument to {verb}", f"`{command()} list` shows the declared instruments"
    )


__all__ = [
    "checks_the_name",
    "cli",
    "command",
    "instrument_name",
    "need_name",
    "refuse",
    "state_dir",
]
