# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The diagnose ladder: the first rung that fails names its exact fix (RDG-010).

``declared`` → ``kind-registered`` → ``channel-map`` → ``credential`` → *the source kind's
detect rungs* (for ``tcp_struct``: ``host-resolves`` → ``port-accepts`` →
``record-arrives`` → ``time-is-epoch-seconds``) → ``channels`` → ``verify``.

Every rung after the first failure is skipped. Diagnose writes nothing: its verify rung
reads the sensor as ``verify`` does and does not replace the recorded verify. The ladder
is every kind's (``instrument/shared/ladder``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from axiom.extensions.builtins.instrument.shared.ladder import Ladder

from .channels import coverage, read_channel_map
from .connector import (
    ConnectorNotFound,
    NotAReadingsConnector,
    add_hint,
    connector_path,
    load,
    measure,
    resolve_credential,
)
from .naming import command as _command
from .sources import (
    InvalidSourceConfig,
    ReadingsSourceError,
    UnknownSourceKind,
    source_kind,
    source_kinds,
)

#: The rungs before the kind's, and after them.
LEADING_STEPS = ("declared", "kind-registered", "channel-map", "credential")
TRAILING_STEPS = ("channels", "verify")


def diagnose(name: str, *, state_dir: Path) -> dict[str, Any]:
    """``{name, ok, steps, fix}``: ``fix`` is the first failing rung's, or ``""``."""
    ladder = Ladder()

    connector = None
    try:
        connector = load(name, state_dir=state_dir)
        ladder.rung("declared", True, f"declared at {connector_path(name, state_dir=state_dir)}")
    except ConnectorNotFound as exc:
        ladder.rung("declared", False, str(exc), f"declare it with {add_hint(name)}")
    except (NotAReadingsConnector, InvalidSourceConfig) as exc:
        ladder.rung(
            "declared",
            False,
            str(exc),
            f"choose another name; `{_command()} list` shows the readings instruments",
        )

    kind = None
    if connector is not None and not ladder.failed:
        try:
            kind = source_kind(connector.source_kind)
            kind.validate(connector.source_params())
            ladder.rung("kind-registered", True, f"{kind.kind}: {kind.description or 'registered'}")
        except UnknownSourceKind:
            known = ", ".join(k.kind for k in source_kinds())
            ladder.rung(
                "kind-registered",
                False,
                f"no reader {connector.source_kind!r} is registered",
                f"set kind under [connector.params.source] to a registered reader ({known}), or "
                f"install the package that provides {connector.source_kind!r}",
            )
        except InvalidSourceConfig as exc:
            ladder.rung("kind-registered", False, str(exc), exc.fix)
    else:
        ladder.skip("kind-registered")

    cmap = None
    if connector is not None and not ladder.failed:
        try:
            cmap = read_channel_map(connector.channel_map)
            ladder.rung(
                "channel-map",
                True,
                f"{cmap.path}: {cmap.schema_ref}, {len(cmap.units)} channels",
            )
        except InvalidSourceConfig as exc:
            ladder.rung("channel-map", False, str(exc), exc.fix)
    else:
        ladder.skip("channel-map")

    source = None
    if kind is not None and connector is not None and not ladder.failed:
        try:
            credential = resolve_credential(connector.credential_ref)
            source = kind.build(connector.source_params(), credential)
            ladder.rung(
                "credential",
                True,
                f"{connector.credential_ref} resolves"
                if connector.credential_ref
                else "no login is set (credential_ref is empty)",
            )
        except ReadingsSourceError as exc:
            ladder.rung("credential", False, str(exc), exc.fix)
    else:
        ladder.skip("credential")

    if source is not None and not ladder.failed:
        detected = source.detect()
        for r in (detected.details or {}).get("steps") or []:
            ladder.rung(r["step"], r["ok"], r.get("detail", ""), r.get("fix", ""))
    else:
        ladder.skip("detect")

    if source is not None and cmap is not None and not ladder.failed:
        problems = coverage(source.channels, cmap)
        if problems:
            ladder.rung(
                "channels",
                False,
                "; ".join(p.partition(". Fix: ")[0] for p in problems),
                "; ".join(p.partition(". Fix: ")[2] for p in problems),
            )
        else:
            ladder.rung("channels", True, f"{', '.join(source.channels)}: each in the channel map")
    else:
        ladder.skip("channels")

    if connector is not None and not ladder.failed:
        try:
            report = measure(connector)
            rate = f" at {report['rate_hz']:g} Hz" if report.get("rate_hz") else ""
            ladder.rung(
                "verify",
                True,
                f"{report['records']} records{rate}; the sensor's clock is "
                f"{report['clock_offset_s']:+g} s from this machine's",
            )
        except ReadingsSourceError as exc:
            ladder.rung("verify", False, str(exc), exc.fix)
    else:
        ladder.skip("verify")

    return ladder.result(name)


__all__ = ["LEADING_STEPS", "TRAILING_STEPS", "diagnose"]
