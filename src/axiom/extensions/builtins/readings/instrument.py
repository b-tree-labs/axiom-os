# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Readings as instrument kind ``readings``: ``<cli> instrument readings <verb>`` (ADR-275 D1).

The sensor sends numbers; the instrument declared on the node, and its capture, turns
them into readings: quantities with a unit, one per channel. This object is all the
``instrument`` noun sees of readings: a name, a line, what it yields, the kind's own
command line, and two summaries read from the status view ``readings.list`` and
``readings.status`` read. Importing it imports nothing heavy.
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Mapping

from axiom.extensions.builtins.instrument.kinds import HEALTH_STATES, InstrumentRow, KindStatus


class ReadingsKind:
    """Instrument kind ``readings`` (spec-instrument §``InstrumentKind``)."""

    name = "readings"
    description = "Instruments that send numbers: each quantity a declared channel with a unit"
    yields = "readings"

    @property
    def skill_for_verb(self) -> Mapping[str, str]:
        """Every verb of ``instrument readings``, and the ``readings.<verb>`` skill it wraps."""
        from .commands import cli

        return {verb: cli.skill_for(verb) for verb in cli.VERBS}

    def build_parser(self, prog: str) -> argparse.ArgumentParser:
        from .commands import cli

        return cli.get_parser(prog)

    def main(self, argv: list[str], prog: str) -> int:
        from .commands import cli

        return cli.main(list(argv), prog=prog)

    def list(self) -> list[InstrumentRow]:
        """One row per declared instrument: its health, capture state and source kind."""
        return [
            InstrumentRow(
                kind=self.name,
                name=str(row["name"]),
                health=str(row["health"]),
                state=str(row["state"]),
                detail=", ".join(
                    part for part in (str(row["kind"]), "started" if row["started"] else "") if part
                ),
            )
            for row in _rows()
        ]

    def status(self) -> KindStatus:
        """The instruments counted by health, in one line, with the fix when one is not ready."""
        from .naming import command

        rows = _rows()
        counts = Counter(str(r["health"]) for r in rows)
        if not rows:
            return KindStatus(
                kind=self.name,
                ok=True,
                summary=f"no instruments declared; `{command()} add` declares one",
            )
        n = len(rows)
        parts = [f"{n} instrument" + ("" if n == 1 else "s")]
        running = sum(1 for r in rows if r["state"] == "running")
        if running:
            parts.append(f"{running} running")
        parts += [f"{counts[h]} {h}" for h in HEALTH_STATES if counts.get(h)]
        unwell = n - counts.get("ready", 0)
        fix = (
            f"`{command()} status` shows each instrument; `{command()} diagnose <name>` names "
            "what is wrong"
            if unwell
            else None
        )
        return KindStatus(
            kind=self.name, ok=True, summary=", ".join(parts), counts=dict(counts), fix=fix
        )


def _rows() -> list[dict]:
    from .skills._common import state_dir
    from .status import all_status

    return all_status(state_dir=state_dir(None))


#: What ``[[instrument_kinds]] name = "readings"`` names.
KIND = ReadingsKind()

__all__ = ["KIND", "ReadingsKind"]
