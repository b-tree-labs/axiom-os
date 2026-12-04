# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The preconditions the readings skills declare (ADR-185), each with its exact fix."""

from __future__ import annotations

from typing import Any

from axiom.extensions.builtins.instrument.shared.state import NAME
from axiom.infra.skill_declarations import Precondition

from ._common import instrument_name, state_dir

#: Said before any path is built from the name (it comes from a command line or an agent).
_NOT_A_NAME = (
    "{name!r} is not an instrument name (lowercase letters, digits, - and _, starting with a "
    "letter or digit, at most 64 characters), so nothing by that name is declared"
)


def instrument_declared(params: dict[str, Any], ctx: Any) -> tuple[bool, str]:
    from ..connector import ConnectorNotFound, NotAReadingsConnector, load
    from ..sources import InvalidSourceConfig

    name = instrument_name(params)
    if not name:
        return False, "no instrument was named"
    if NAME.fullmatch(name) is None:
        return False, _NOT_A_NAME.format(name=name)
    try:
        load(name, state_dir=state_dir(ctx))
    except (ConnectorNotFound, NotAReadingsConnector, InvalidSourceConfig) as exc:
        return False, str(exc)
    return True, ""


def instrument_verified(params: dict[str, Any], ctx: Any) -> tuple[bool, str]:
    from ..state import read_verify_record

    name = instrument_name(params)
    if name and NAME.fullmatch(name) is None:
        return False, _NOT_A_NAME.format(name=name)
    record = read_verify_record(name, state_dir(ctx)) if name else None
    if record is None:
        return False, f"{name or 'the instrument'} has never been verified, so it is not active"
    if not record.ok:
        return False, f"{name}'s last verify failed ({record.error}), so it is not active"
    return True, ""


INSTRUMENT_DECLARED = Precondition(
    "instrument-declared",
    "the instrument must be declared (a connector of kind readings)",
    check=instrument_declared,
    fix="declare it with `{cli} instrument readings add {name} --kind tcp_struct --host <host> --port <port> "
    "--format <struct format> --fields <a,b,c> --time <field> --channel-map <file>`; "
    "`{cli} instrument readings list` shows what is declared",
)

INSTRUMENT_VERIFIED = Precondition(
    "instrument-verified",
    "the instrument must have passed a verify: it is not active until its last verify passed",
    check=instrument_verified,
    fix="run `{cli} instrument readings verify {name}`; if it fails, "
    "`{cli} instrument readings diagnose {name}` names the rung and its fix",
)

__all__ = [
    "INSTRUMENT_DECLARED",
    "INSTRUMENT_VERIFIED",
    "instrument_declared",
    "instrument_verified",
]
