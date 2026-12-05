# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Render the figures for the realtime path: one timeline, a site's machines, and the
model registry with the twin runtime.

    python scripts/diagrams/realtime_path_diagrams.py [name ...]

Writes seven PNGs to docs/assets/diagrams/:

    timeline-reading-and-frame        docs/reference/realtime-path.md   (ADR-266)
    timeline-delay-chain              docs/reference/realtime-path.md   (ADR-266)
    site-machines-zones-conduits      docs/reference/realtime-path.md   (ADR-270)
    corral-four-layers                docs/prds/prd-model-corral-and-twin-runtime.md (ADR-235)
    corral-revision-lifecycle         docs/prds/prd-model-corral-and-twin-runtime.md (ADR-235)
    twin-host-worker-adapter          docs/prds/prd-model-corral-and-twin-runtime.md (ADR-235)
    twin-two-rails                    docs/prds/prd-model-corral-and-twin-runtime.md (ADR-235)

A numbered badge marks a decision not yet built or an open question. The number and its
words are listed under the figure in the document. The look lives in diagram_kit.py.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from diagram_kit import CORE, INK2, Box, Diagram, Pt, configure, render  # noqa: E402

OUT = Path(__file__).resolve().parents[2] / "docs" / "assets" / "diagrams"
configure("Axiom")

BADGE_FILL, BADGE_INK = "#ffd600", "#333f48"


def badge(d: Diagram, n: int, x: float, y: float) -> None:
    """A numbered marker: a gold disc with a dark number. The number carries the meaning."""
    d.dot(x, y, 11, BADGE_FILL, BADGE_INK, 1.25)
    d.text(x, y + 4.5, str(n), 12.5, 600, BADGE_INK, "middle", qa=False)


def badge_on(d: Diagram, b: Box, n: int, slot: int = 0) -> None:
    badge(d, n, b.x + b.w - 3 - slot * 27, b.y + 3)


def legend(d: Diagram, y: float, items: list[tuple[str, str]], badge_text: str) -> None:
    """items: (kind, text) with kind in {'review', 'built', 'dashed'}."""
    x = 36
    for kind, text in items:
        w = round(len(text) * 6.4 + 24)
        if kind == "review":
            d.chip(x, y, w, 28, text, "blue")
        elif kind == "built":
            d.chip(x, y, w, 28, text, "plain")
        else:
            d.node(x, y, w, 28, text, None, "plain", dash=True, size=12, radius=6)
        x += w + 14
    badge(d, 0, x + 11, y + 14)
    d.front.pop()  # the placeholder number text; replaced by a plain dot with a mark
    d.text(x + 11, y + 19, "n", 12.5, 600, BADGE_INK, "middle", qa=False)
    d.text(x + 30, y + 19, badge_text, 12, 400, INK2)


# --------------------------------------------------------------------------------------
# ADR-266
# --------------------------------------------------------------------------------------
def timeline_reading_and_frame() -> Diagram:
    d = Diagram("timeline-reading-and-frame", "What a reading's time means, and how a frame is built", 850)

    d.zone(36, 86, 170, 306, "Sources", "none")
    names = ["Fixed-rate\nsampler", "Change-only\ndisplay feed", "On-change\narchive", "Camera"]
    src = [d.node(47, 114 + i * 68, 148, 56, t, size=13) for i, t in enumerate(names)]
    d.arrow(Pt(206, 239, "h"), Pt(266, 239, "h"), "readings", at=0.5)

    d.zone(266, 86, 270, 306, "What a reading carries", "blue")
    d.node(278, 114, 246, 76, "Source time", "when the source has one: its\nclock and the clock's kind (hardware,\nnetwork, host, inferred)", tone="blue", size=13)
    d.node(278, 200, 246, 52, "Receive time", "when this machine took the reading", tone="blue", size=13)
    off = d.node(278, 262, 246, 58, "Offset estimate", "this machine's clock against the\nreference, with its uncertainty", tone="blue", size=13)
    d.chip(278, 330, 246, 32, "Site declares its reference clock", "blue", size=12)
    badge_on(d, off, 3)

    d.zone(596, 86, 328, 306, "Coordinator", "blue")
    d.node(608, 114, 304, 56, "Builds the frame for step time t", "each channel's latest value at or\nbefore t, with its age", tone="blue", size=13)
    d.node(608, 182, 304, 56, "Ages come from a monotonic clock", "and sequence numbers, never wall\ntime", tone="blue", size=13)
    d.node(608, 250, 304, 56, "Each channel declares", "an age limit, and whether a value\nmay be held", tone="blue", size=13)
    d.node(608, 318, 304, 56, "A pure function of readings", "and the declaration, so replay of the\njournal gives the same frames", tone="blue", size=13)
    d.arrow(Pt(536, 239, "h"), Pt(596, 239, "h"), "stamped", at=0.5)

    d.zone(36, 424, 888, 140, "Frame for step time t: one value per channel, each with its age", "blue")
    d.node(52, 454, 200, 90, "Channel with a value", "the latest at or before t,\nwith its age", tone="blue", size=13)
    d.node(264, 454, 200, 90, "Channel past its limit", "the frame is stale for\nwhatever needs it", tone="blue", size=13)
    d.node(476, 454, 250, 90, "Derived channel", "says it is derived, names its\nfilter and its source; its age\nincludes the filter's delay", tone="blue", size=13)
    d.node(738, 454, 170, 90, "No invented values", "nothing interpolated\nor padded on the\nrealtime path", tone="blue", size=13)
    d.arrow(Pt(760, 392, "v"), Pt(760, 424, "v"), "frame", at_xy=(772, 413), anchor="start")

    d.node(36, 594, 888, 58, "Consumers: model host, control law and display",
           "all read frames from one coordinator, so what was predicted, commanded and shown\ncan be compared on one timeline", size=13)
    d.arrow(Pt(480, 564, "v"), Pt(480, 594, "v"), "read by", at_xy=(492, 583), anchor="start")

    d.zone(36, 682, 888, 112, "Decided in ADR-266, not built", "none")
    todo = [(3, "Offset exchange", "measured by whichever side\nmay open the connection"),
            (4, "Realtime lane in the platform", "every reading published as read,\nbefore it is journaled"),
            (6, "Lag between sources", "declared pairs cross-correlated;\nalarm when the lag drifts"),
            (7, "Offline alignment", "continuous channels may be\ninterpolated, step-held only held")]
    for i, (n, t, s) in enumerate(todo):
        b = d.node(52 + i * 217, 712, 204, 70, t, s, dash=True, size=13)
        badge_on(d, b, n)

    legend(d, 810, [("review", "in review: draft PR #2420"), ("dashed", "decided, not built")],
           "decision number in ADR-266")
    return d


def timeline_delay_chain() -> Diagram:
    d = Diagram("timeline-delay-chain", "Where delay adds up between a sample and its use", 450)
    d.zone(36, 86, 888, 176, "Delay adds up along this row", "halo")
    steps = [("Sample", "the source reads\nthe quantity", "plain"),
             ("Filter", "a declared filter\nmakes a derived\nchannel; its delay is\ncarried in the age", "blue"),
             ("Block", "a source that\ndelivers in\nblocks labels\nsamples about\none block late", "plain"),
             ("Transport", "through files: about\nten seconds. On the\nin-memory lane: a\nfew milliseconds", "plain"),
             ("Step period", "the consumer takes\none frame a step", "plain"),
             ("Use", "the consumer acts\non the value", "plain")]
    nodes = []
    for i, (t, s, tone) in enumerate(steps):
        nodes.append(d.node(50 + i * 144, 120, 128, 124, t, s, tone=tone, size=13))
    for a, b in zip(nodes, nodes[1:]):
        d.arrow(a.r(), b.l())
    badge_on(d, nodes[3], 4)

    d.node(36, 294, 436, 78, "How a frame reports it",
           "the age counts from receipt on a monotonic clock and\nadds a filter's delay, so a clock step cannot make\nstale data look fresh", tone="blue", size=13)
    lag = d.node(488, 294, 436, 78, "Lag between sources",
                 "declared channel pairs are cross-correlated; the lag\nis recorded with its uncertainty, and drift raises\nan alarm", dash=True, size=13)
    badge_on(d, lag, 6)
    d.text(36, 398, "Block and transport figures were measured on a bench with two source formats.", 12, 400, INK2)
    legend(d, 410, [("review", "in review: draft PR #2420"), ("dashed", "decided, not built")],
           "decision number in ADR-266")
    d.h = 460
    return d


# --------------------------------------------------------------------------------------
# ADR-270
# --------------------------------------------------------------------------------------
def site_machines_zones_conduits() -> Diagram:
    d = Diagram("site-machines-zones-conduits", "A site's machines, zones and conduits", 890)

    d.zone(36, 86, 888, 80, "Outside the control zone", "none")
    srcs = d.node(52, 114, 330, 40, "Sources", None, size=13)
    ppl = d.node(578, 114, 330, 40, "People and signed updates", None, size=13)

    d.zone(36, 226, 888, 150, "Control zone (most trusted)", "core")
    proc = d.node(52, 262, 340, 96, "Realtime processor", "collector, timing coordinator,\nmodel host, controller", size=13)
    cmd = d.node(408, 262, 250, 96, "Command station", "inside the zone, wherever\nits screen sits", size=13)
    act = d.node(674, 262, 234, 96, "Actuator", "may be moved by the\ncontrol machine", size=13)

    d.arrow(Pt(330, 166, "v"), Pt(330, 262, "v"), "one way in: diode or\nenforced one-way link", at_xy=(344, 206), anchor="start")
    d.arrow(Pt(743, 166, "v"), Pt(743, 226, "v"), "maintenance window only: closed in\noperation, opened by approval", at_xy=(730, 206), anchor="end", dash=True)

    d.zone(36, 432, 888, 136, "Site zone", "halo")
    stor = d.node(338, 468, 290, 86, "Storage buffer", "landing, local medallion,\nspool for the outbound conduit", size=13)
    mon = d.node(52, 468, 270, 86, "Monitoring display", "fed one way; it cannot command;\nshows its own data age", size=13)
    rel = d.node(644, 468, 264, 86, "Relay", "forwards records onward", size=13)
    d.arrow(Pt(480, 376, "v"), Pt(480, 468, "v"), "records leave one way", at_xy=(494, 426), anchor="start")
    d.arrow(Pt(180, 376, "v"), Pt(180, 468, "v"), "status frames, one way", at_xy=(194, 426), anchor="start")
    d.arrow(stor.r(), rel.l())

    d.zone(36, 618, 888, 78, "Off-site zone", "none")
    off = d.node(644, 640, 264, 44, "Records go onward", None, size=13)
    d.arrow(Pt(776, 568, "v"), Pt(776, 640, "v"), "one way out", at_xy=(790, 604), anchor="start")

    n1 = d.node(36, 726, 888, 46, "Isolated by design shows as isolated, with the age of its last status frame, never as down", None, size=13)
    rules = d.node(36, 780, 888, 62,
           "Two rules, and the platform refuses a declaration that breaks them",
           "nothing in a less trusted zone opens a connection into a more trusted one, except through\na maintenance-window conduit; no function in the control zone depends on a conduit closed in operation",
           tone="blue", size=13, sub_size=12)
    badge_on(d, n1, 1)
    badge_on(d, rules, 1)
    legend(d, 852, [("dashed", "maintenance-window conduit")], "listed as new work in ADR-270")
    d.h = 898
    return d


# --------------------------------------------------------------------------------------
# ADR-235 and the PRD
# --------------------------------------------------------------------------------------
def corral_four_layers() -> Diagram:
    d = Diagram("corral-four-layers", "Four layers, and what each supplies", 600)
    d.text(262, 100, "SUPPLIES", 11, 500, INK2, mono=True, spacing=0.8)
    d.text(700, 100, "MUST NOT CONTAIN", 11, 500, INK2, mono=True, spacing=0.8)
    rows = [
        ("Platform", "core", "Registry and runtime",
         "Model Corral: revisions, lineage, lifecycle states, resolve by\noperating configuration, packages, promotion record. Twin\nruntime: host, worker protocol, delivery, switch, watchdog,\nrails, control boundary. The adapter contract, conformance suite.",
         "any domain noun, model\nlibrary or domain rule"),
        ("Domain layer", "blue", "Vocabulary and evidence",
         "Extension schema (kinds and metadata), credibility profile,\nservice-class names, operating-configuration variables,\nworker adapters for its libraries, verbs.",
         "facts about one site"),
        ("Site layer", "halo", "Values and bindings",
         "Configuration values, model inventory, channel maps,\nenvelope limits, drive and actuator bindings.",
         "platform behaviour\nor UI"),
        ("Model libraries", "none", "Mathematics",
         "Composition, training, stepping, checkpoints.",
         "hosting, registry\nor delivery"),
    ]
    y = 114
    for name, tone, t, s, no in rows:
        h = 112 if name == "Platform" else 84
        d.node(36, y, 180, h, name, None, tone, size=14)
        d.node(232, y, 450, h, t, s, align="l", size=13, sub_size=12.5)
        d.node(698, y, 226, h, no, None, tone="plain", size=12.5, dash=True)
        y += h + 18
    d.node(36, y + 4, 888, 50, "The test: remove the domain noun. If a capability remains, it belongs in the platform.", None, "blue", size=13)
    d.node(36, y + 62, 888, 50, "The host never imports a model library. Only a worker adapter does, in the worker's process.", None, "blue", size=13)
    d.h = y + 62 + 50 + 26
    return d


def corral_revision_lifecycle() -> Diagram:
    d = Diagram("corral-revision-lifecycle", "A revision's life, and served and challenger on the same frames", 720)
    d.zone(36, 86, 888, 104, "Registry state: a fact about the revision", "blue")
    st = [("candidate", None), ("verified", None), ("validated", None), ("staged", "a person promotes"),
          ("deployed", None), ("superseded or\nwithdrawn", None)]
    prev = None
    for i, (t, s) in enumerate(st):
        tone = "core" if t == "staged" else "plain"
        b = d.node(52 + i * 140, 124, 124, 50, t, s, tone=tone, size=13, sub_size=12)
        if prev:
            d.arrow(prev.r(), b.l())
        prev = b

    d.zone(36, 222, 888, 440, "Placement on one host: a fact about a revision on that host", "halo")
    s0 = d.node(52, 262, 190, 70, "No revision serving", None, size=13)
    s1 = d.node(340, 262, 200, 70, "One revision serving", None, size=13)
    s2 = d.node(640, 250, 268, 134, "Served revision and challenger",
                "the challenger proves readiness in an\nidle worker, then both receive the same\nlive frames. Only the served revision\nreaches consumers; the challenger's\noutput is journaled and labelled", tone="blue", size=13, sub_size=12)
    d.arrow(s0.r(), s1.l(), "first revision\nplaced", at=0.5)
    d.arrow(s1.r(0.5), Pt(640, 297, "h"), "challenger\nplaced", at=0.5)
    badge_on(d, s2, 1)
    badge_on(d, s2, 4, 1)

    s3 = d.node(640, 446, 268, 86, "New revision serving", "the previous revision is kept\nwarm for a declared time", size=13)
    d.arrow(s2.b(), s3.t(), "switch: prepare,\nprobe, commit", at_xy=(790, 416), anchor="start")
    badge(d, 3, 773, 416)
    s4 = d.node(640, 592, 268, 56, "Previous revision superseded", None, size=13)
    d.arrow(s3.b(), s4.t(), "warm time ends", at_xy=(790, 563), anchor="start")
    d.arrow(s3.l(), Pt(440, 332, "v"), "rollback: the previous\nrevision serves again", at_xy=(452, 400), anchor="start")

    obs = d.node(52, 446, 268, 86, "Observer", "stepped only for comparison,\nnever served", dash=True, size=13)
    badge_on(d, obs, 2)
    legend(d, 680, [("dashed", "a role the PRD does not yet define")], "open question")
    d.h = 726
    return d


def twin_host_worker_adapter() -> Diagram:
    d = Diagram("twin-host-worker-adapter", "The host, the worker protocol and the adapter", 780)

    host = d.zone(36, 86, 280, 480, "Host (platform)", "core")
    items = [("Reconciler", "declared against what the\nregistry says is staged"),
             ("Frame delivery", "the same frames to each worker"),
             ("Switch sequence", "prepare, probe, commit, rollback"),
             ("Watchdog", "replaces a dead or stalled worker\nfrom its latest checkpoint"),
             ("Journal and rails", "the host publishes rows;\nno worker ever does"),
             ("Report of what runs", "revision, package and environment\nhash, library versions, health")]
    for i, (t, s) in enumerate(items):
        d.node(50, 116 + i * 74, 252, 64, t, s, size=13, sub_size=12)
    badge(d, 1, host.x + host.w - 3, host.y + 3)

    proto = d.zone(366, 86, 160, 480, "Worker protocol", "blue")
    verbs = ["load", "describe", "step", "evaluate", "checkpoint", "health", "drain"]
    for i, v in enumerate(verbs):
        d.chip(380, 118 + i * 40, 132, 30, v, "blue", mono=True, size=12)
    batch = d.node(380, 408, 132, 58, "batch or\nhorizon call", None, dash=True, size=12)
    badge_on(d, batch, 2)
    d.text(380, 500, "versioned", 12, 400, INK2)
    d.arrow(Pt(316, 326, "h"), Pt(366, 326, "h"), "calls", at=0.5, both=True)

    roles = [("Worker process: served revision", "halo", False), ("Worker process: challenger", "halo", False),
             ("Worker process: observer", "none", True)]
    for i, (lab, tone, dash) in enumerate(roles):
        y = 86 + i * 165
        z = d.zone(576, y, 348, 150, lab, tone)
        ad = d.node(590, y + 40, 150, 94, "Adapter", "a registered provider,\noutside the platform;\nimports the library", size=13, sub_size=12, dash=dash)
        lib = d.node(764, y + 40, 146, 94, "Model library", "composition, stepping,\ncheckpoints", size=13, sub_size=12, dash=dash)
        d.arrow(ad.r(), lib.l())
        d.arrow(Pt(526, y + 75, "h"), Pt(576, y + 75, "h"), both=True)
        if dash:
            badge(d, 3, z.x + z.w - 3, z.y + 3)

    d.node(36, 596, 436, 56, "The host never imports a model library", "only a worker adapter does, in the worker's process", tone="blue", size=13, sub_size=12)
    d.node(488, 596, 436, 56, "A step that misses its deadline publishes nothing", "and the stream reports stale", tone="blue", size=13, sub_size=12)
    d.node(36, 664, 888, 40, "One worker process hosts one revision: a crash cannot take down the host", None, size=13)
    legend(d, 724, [("dashed", "open question, not a requirement")], "open question")
    d.h = 770
    return d


def twin_two_rails() -> Diagram:
    d = Diagram("twin-two-rails", "The two rails, and what is kept for analysis", 720)
    out = d.node(36, 236, 150, 84, "Output frame", "from the served\nrevision", size=13)
    d.node(36, 340, 150, 74, "Neither rail can\nblock the other", None, "none", size=12.5)

    d.zone(236, 86, 688, 156, "Real-time rail", "blue")
    live = d.node(252, 122, 190, 96, "Live dispatcher", "a subscriber, with no\nstorage in its path", size=13)
    con = d.node(466, 122, 150, 96, "Consumers", "read frames as\nthey are produced", size=13)
    ctl = d.node(646, 122, 262, 96, "Named control path", "envelope check, an authority class\n(shadow, advisory, executing),\nevery command journaled", dash=True, size=13, sub_size=12)
    d.arrow(live.r(), con.l())
    d.arrow(con.r(), ctl.l())
    badge_on(d, ctl, 1)

    d.zone(236, 272, 688, 156, "Durable rail", "halo")
    jr = d.node(252, 308, 230, 96, "Journal", "survives restart and outage;\nan overflow follows a\ndeclared policy", size=13)
    tx = d.node(522, 308, 170, 96, "Transmitter", "ships journaled rows\nwhen connected", size=13)
    ex = d.node(732, 308, 176, 96, "Export bundle", "a new transport: rows\non removable media", dash=True, size=13, sub_size=12)
    d.arrow(jr.r(), tx.l())
    d.arrow(tx.r(), ex.l(), head=False)
    badge_on(d, ex, 2)

    d.arrow(out.r(), Pt(236, 164, "h"), "fans out", mid=211, at=0.25)
    d.arrow(out.r(), Pt(236, 350, "h"), mid=211)

    d.zone(36, 470, 888, 144, "Kept for analysis (from the journal)", "none")
    kept = [("Every served value", "names its revision", False),
            ("Challenger output", "journaled and labelled", False),
            ("Predictions and\nmeasurements", "in separate journals, so a model\nfault cannot stall measured data", False),
            ("Every command", "its inputs, decision, envelope\nverdict and authority", True)]
    for i, (t, s, dash) in enumerate(kept):
        k = d.node(52 + i * 220, 504, 196, 94, t, s, size=13, sub_size=12, dash=dash)
        if dash:
            badge_on(d, k, 1)
    d.arrow(Pt(480, 404, "v"), Pt(480, 470, "v"), "kept", at_xy=(494, 440), anchor="start")
    legend(d, 640, [("built", "exists in Axiom today"), ("dashed", "not built")], "see the list")
    d.h = 686
    return d


FIGURES = [timeline_reading_and_frame, timeline_delay_chain, site_machines_zones_conduits,
           corral_four_layers, corral_revision_lifecycle, twin_host_worker_adapter, twin_two_rails]

if __name__ == "__main__":
    render([f() for f in FIGURES], OUT, set(sys.argv[1:]) or None)
