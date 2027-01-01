# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The default answer to "can the node afford it now", read from what the node already records.

Nothing is measured here. Two existing records are read, and then the cap:

* **maintenance windows** (``node/windows.py``): an open window, overdue or
  not, blocks, exactly as it blocks a deploy or a long job;
* **KEEL's last vitals verdict**, through the chain ledger's
  ``resource_level``, which is how chains already ask. ``pressure`` and
  ``critical`` block. So does ``blind``: a node with no fresh reading has not
  shown that it has room, and hosted work is background work that can wait;
* **the cap** (``afford.within_cap``): what the target hosts plus this
  workload stays within the target's cap, or the answer is "not yet".

Hosted work always yields (ADR-297 D6), so every doubt here is a no.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from axiom.extensions.builtins.node import windows
from axiom.extensions.builtins.workloads.afford import Afford, AffordAsk, AffordFn, all_of, within_cap
from axiom.infra import chain_ledger


def _when(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat()


def node_afford(state_dir: Any, *, scope: Sequence[str] = ("node",)) -> AffordFn:
    """The node's answer for work hosted under ``state_dir``'s node, then the cap.

    ``scope`` is what hosted work touches, in the windows' own terms. The
    default, ``node``, is blocked by a window on anything.
    """

    def node(ask: AffordAsk) -> Afford:
        open_windows = windows.blocking(state_dir, list(scope))
        if open_windows:
            w = open_windows[0]
            return Afford.no(
                "maintenance_window_open",
                f"maintenance window {w.window_id} ({w.owner}: {', '.join(w.scope)}) is open on "
                f"this node, expected to end {_when(w.expected_end)}; hosted work is not admitted "
                "inside a window",
                f"wait until {w.owner} closes window {w.window_id}, or let the work take its fallback",
            )
        level, where = chain_ledger.resource_level(state_dir, ask.now.timestamp())
        if level in ("pressure", "critical"):
            return Afford.no(
                "vitals_over_limit",
                f"the node's vitals are at {level} ({where}); hosted work yields to what the node serves",
                "wait for the node's vitals to return to an even keel, or let the work take its fallback",
            )
        if level:
            return Afford.no(
                "vitals_blind",
                f"the node has no reading that shows room ({where}), and no reading is not room",
                "have the node steward take a fresh vitals reading, then offer again",
            )
        return Afford.yes()

    return all_of(node, within_cap)


__all__ = ["node_afford"]
