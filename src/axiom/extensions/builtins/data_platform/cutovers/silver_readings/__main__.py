# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Run the silver.readings cutover by hand, for the rehearsal and the approved production run.

    AXIOM_SILVER_READINGS_CUTOVER='rename silver.signals to silver.readings' \\
      python -m axiom.extensions.builtins.data_platform.cutovers.silver_readings upgrade

The database is ``AXIOM_DB_URL``; there is no default. ``status`` reads only and needs
no opt-in.
"""

from __future__ import annotations

import argparse
import os
import sys

from axiom.extensions.builtins.data_platform.cutovers import silver_readings as cut


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("action", choices=("status", "upgrade", "downgrade"))
    args = ap.parse_args(argv)
    url = os.environ.get("AXIOM_DB_URL")
    if not url:
        print("AXIOM_DB_URL is not set; name the database explicitly", file=sys.stderr)
        return 2
    try:
        if args.action == "upgrade":
            cut.upgrade(url)
        elif args.action == "downgrade":
            cut.downgrade(url)
    except cut.NotOptedIn as exc:
        print(exc, file=sys.stderr)
        return 3
    print(f"silver.readings cutover: {cut.current(url) or 'not applied'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
