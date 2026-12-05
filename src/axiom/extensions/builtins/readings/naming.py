# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The command a person typed, for every fix and usage line the readings extension writes,
in any of its processes.

A fix names the active distribution's CLI (``acme instrument readings start meter-1``
under a product branded ``acme``), never the platform's own. The capture service is a
separate process that runs under the platform's default branding, so whoever starts it
(``start``, the boot unit) passes the name in :data:`ENV`, and this reads that first.
"""

from __future__ import annotations

import os

#: Set by ``instrument readings start`` and by the boot unit for the capture process they start.
ENV = "AXIOM_READINGS_CLI"

#: Where the verbs sit on the command line: the noun, then the kind (ADR-256 D4).
COMMAND_PATH = "instrument readings"


def cli_name() -> str:
    """The active distribution's program (``axi``, or a consumer's), in any readings process."""
    named = os.environ.get(ENV, "").strip()
    if named:
        return named
    from axiom.infra.branding import get_branding

    return get_branding().cli_name


def command() -> str:
    """``<cli> instrument readings``: what every fix and usage line names before a verb."""
    return f"{cli_name()} {COMMAND_PATH}"


__all__ = ["COMMAND_PATH", "ENV", "cli_name", "command"]
