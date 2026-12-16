#!/usr/bin/env python3
# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Render the Corral lookup figure (docs/adrs/adr-294-*.md).

    python scripts/diagrams/corral_lookup_diagrams.py

Writes docs/assets/diagrams/corral-one-lookup.png. The look lives in
diagram_kit.py; this file holds only what the figure says.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from diagram_kit import CORE, INK2, Diagram, configure, render  # noqa: E402

OUT = Path(__file__).resolve().parents[2] / "docs" / "assets" / "diagrams"
configure("Axiom")


def lookup() -> Diagram:
    d = Diagram("corral-one-lookup", "One registry, one lookup, two policies", 620)
    w, h = 140, 56
    x = [48 + i * 180 for i in range(4)] + [768]
    r1, r2, r3, r4, r5 = 128, 214, 300, 410, 530

    d.zone(36, 96, 164, 276, "Any caller", "halo")

    ec = d.node(x[0], r1, w, h, "Edge\ncontroller", size=13)
    lc = d.node(x[0], r2, w, h, "Local chat", size=13)
    wc = d.node(x[0], r3, w, h, "Web chat", size=13)

    lk = d.node(x[1], r2, w, h, "Lookup", "writes a receipt", fill=CORE, size=14)
    rk = d.node(x[2], r1, w, h, "Ranked", "need, labels,\ndeadline, budget", size=13)
    st = d.node(x[2], r3, w, h, "Strict", "snapshot, quantities,\nrung", size=13)
    ro = d.node(x[3], r1, w, h, "Survivors,\nranking, fallbacks", size=12.5)
    so = d.node(x[3], r3, w, h, "Select, transition\nor refuse", size=12.5)
    ad = d.node(
        x[4], r2, 156, 72, "Per-kind\nadapters", "gateway, worker,\njob submission", size=13
    )

    bd = d.node(x[0], r4, w, h, "Signed bundle", "across the gap", tone="halo", size=13)
    co = d.node(x[1], r4, w, h, "Corral", "signed read-only\ncopy", size=13)
    rf = d.node(x[3], r5, w, h, "Refusal rule", "hold, hand off, tell", size=13)
    sa = d.node(x[2], r5, w, h, "Supervising\nagent", "local models only", size=13)
    pe = d.node(x[1], r5, w, h, "Person", "local console,\nexport queued", size=13)

    for c in (ec, lc, wc):
        d.arrow(c.r(), lk.l())
    d.arrow(lk.r(0.3), rk.l())
    d.arrow(lk.r(0.7), st.l())
    d.arrow(rk.r(), ro.l())
    d.arrow(st.r(), so.l())
    d.arrow(ro.r(), ad.t())
    d.arrow(so.r(), ad.b())
    d.arrow(co.t(), lk.b(), "records,\nlocal-only filter", at=0.5)
    d.arrow(bd.r(), co.l())
    d.text(x[1] - 20, r4 - 10, "verified, recorded", 12, 400, INK2, "middle")
    d.arrow(so.b(), rf.t(), "refuse", at=0.5)
    d.arrow(rf.l(), sa.r())
    d.text(x[3] - 20, r5 - 10, "by exception", 12, 400, INK2, "middle")
    d.arrow(sa.l(), pe.r())
    d.text(x[2] - 20, r5 - 10, "one summary", 12, 400, INK2, "middle")
    return d


if __name__ == "__main__":
    render([lookup()], OUT, set(sys.argv[1:]) or None)
