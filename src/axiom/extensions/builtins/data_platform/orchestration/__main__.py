# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Run the orchestrator as a process: ``python -m ...data_platform.orchestration``.

Under ``python -m axiom.infra.switch --worker -- <this>`` it is switched by
overlap with no lost or doubled firing (ADR-182 D3).
"""

from __future__ import annotations

import argparse
import logging
import socket

from axiom.extensions.builtins.data_platform.orchestration.service import OrchestratorService

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    ap = argparse.ArgumentParser(description="The data orchestrator: PULSE's tick loop.")
    ap.add_argument("--once", action="store_true", help="one pass, then exit (for a host that wakes on a timer)")
    ap.add_argument("--sync", action="store_true", help="with --once: re-register declared schedules first")
    args = ap.parse_args()
    if args.once:
        # One lease name for every pass on this host, so a pass is not held off by the
        # previous pass's lease (a per-process name would wait out its expiry).
        OrchestratorService(node_id=f"{socket.gethostname()}-pass").run_once(sync=args.sync)
    else:
        OrchestratorService().run_forever()
