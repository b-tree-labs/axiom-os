# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Reading a picture into text: its words, a description, and the entities in both.

A figure, a scan or a photo of a whiteboard is read three ways, and each part
of the reading says how it was made, because all of it is machine-read:

1. **The words in it** (:func:`axiom.rag.ocr.read_image_words`): titles, axis
   labels, legends, table cells, numbers. No model; the engine the machine has.
   This always runs.
2. **A short description** from a vision model, only when one is configured on
   the LLM gateway (``use_for`` includes ``"vision"``) *and* the item's routing
   tier admits it. The tier comes from the item (:func:`routing_tier_for`); a
   control marking among the words read raises it to export-controlled. A
   provider the tier forbids is never sent the picture: the description is
   withheld and the reading says why. The gateway's own guard checks again.
3. **Entities** from (1) and (2), by the platform's one deterministic document
   extractor (:mod:`axiom.graph.extractors.deterministic`), never a second one.

The person who filed the picture may correct the description
(``library.update`` with ``caption``). The correction is kept on the item, wins
over every later machine reading, and is what search and chat then read.
"""

from __future__ import annotations

import base64
import io
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from axiom.extensions.builtins.library.extract.contract import ExtractionContext, TextSection

log = logging.getLogger(__name__)

CONTROLLED = "export_controlled"
WORDS_TITLE = "Words in the image (machine-read by OCR, {engine})"
DESCRIPTION_TITLE = "Description (machine-read by {model} on {provider})"
CORRECTED_TITLE = "Description (written by {by})"
ENTITIES_TITLE = "Entities found in the image"

#: The longest side of the picture a vision model is sent, in pixels.
MAX_SIDE = 1568
#: The output budget of one description, reasoning included where a model reasons anyway.
MAX_TOKENS = 4096
#: The words kept in the catalog, in characters.
MAX_WORDS = 20000

PROMPT = (
    "Describe this image in two to four plain sentences for a search index: what kind of image it is "
    "(a chart, a table, a diagram, a photo, a scan), what it shows, and the title, axes, units, legend "
    "entries or labels you can read. Do not guess values you cannot read."
)

_GATEWAY_FACTORY: Callable[[], Any] | None = None


def set_gateway_factory(factory: Callable[[], Any] | None) -> None:
    """Where the LLM gateway comes from (a test's gateway, or none); ``None`` restores the node's own."""
    global _GATEWAY_FACTORY
    _GATEWAY_FACTORY = factory


def _gateway() -> Any:
    if _GATEWAY_FACTORY is not None:
        return _GATEWAY_FACTORY()
    from axiom.llm.gateway import Gateway

    return Gateway()


# ------------------------------------------------------------------ the item's tier


def routing_tier_for(item: Any) -> tuple[str, str]:
    """``(routing tier, why)`` for sending this item's content to a model. Unknown is controlled.

    Public only when a person has confirmed a ``public`` or ``internal`` label and no
    export-control screen of the item said otherwise; anything else is ``export_controlled``.
    """
    from axiom.extensions.builtins.library import labels
    from axiom.governance.classification import Classification

    verdict = (getattr(item, "ec", None) or {}).get("verdict")
    if verdict in ("held", "sensitive"):
        return CONTROLLED, f"its export-control screen found it {verdict}"
    label = labels.confirmed(item)
    if label is None:
        return CONTROLLED, "it has no confirmed label yet, so it is treated as export-controlled"
    if label.classification in (Classification.REGULATED, Classification.CONTROLLED):
        return CONTROLLED, f"it is labelled {label.classification.value}"
    return "public", f"it is labelled {label.classification.value}"


def _effective(tier: str) -> str:
    """The tier the gateway will route at: local-only and a labelled turn only ever tighten it."""
    try:
        from axiom.llm.local_only import effective_tier

        return effective_tier(tier, record=False)
    except Exception:  # noqa: BLE001 - the restrictive reading
        return CONTROLLED


# ------------------------------------------------------------------ the description


def vision_providers(gateway: Any, tier: str) -> list[Any]:
    """Providers declared for vision that may receive content of ``tier``, best first."""
    from axiom.llm.placement import placement_of
    from axiom.llm.tier_policy import admits

    out = []
    for p in getattr(gateway, "providers", None) or []:
        if "vision" not in (p.use_for or []) or not p.is_usable or not admits(p.routing_tier, tier):
            continue
        if tier == CONTROLLED and placement_of(p).placement == "cloud":
            continue  # as the gateway does: controlled content stays off hosted providers
        out.append(p)
    return sorted(out, key=lambda p: p.priority)


def _data_url(path: Path) -> str:
    from PIL import Image

    with Image.open(str(path)) as im:
        im.seek(0)
        frame = im.convert("RGB")
        if max(frame.size) > MAX_SIDE:
            frame.thumbnail((MAX_SIDE, MAX_SIDE))
        buf = io.BytesIO()
        frame.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def describe(path: Path, *, tier: str, why: str, principal: str = "") -> dict[str, Any]:
    """A vision model's description of the picture, or the reason there is none. Never raises."""
    out: dict[str, Any] = {"status": "none", "routing_tier": tier, "tier_reason": why, "method": "vision-model",
                           "machine_read": True}
    try:
        gateway = _gateway()
    except Exception as exc:  # noqa: BLE001 - no gateway is no description, not a failed upload
        return {**out, "reason": f"the LLM gateway could not start: {type(exc).__name__}"}
    declared = [p for p in (getattr(gateway, "providers", None) or []) if "vision" in (p.use_for or [])]
    if not declared:
        return {**out, "reason": "no vision model is configured on this node"}
    tier = _effective(tier)
    out["routing_tier"] = tier
    allowed = vision_providers(gateway, tier)
    if not allowed:
        return {**out, "status": "withheld",
                "reason": f"no vision model is cleared for {tier} content ({why}); only the words were read"}
    chosen = allowed[0]
    started = time.monotonic()
    messages = [{"role": "user", "content": [
        {"type": "text", "text": PROMPT},
        {"type": "image_url", "image_url": {"url": _data_url(path)}},
    ]}]
    try:
        # A description needs no reasoning; where a provider declares how, it is turned off. A thinking model
        # that reasons anyway still needs room to answer after it (600 tokens answered nothing on real figures).
        resp = gateway.complete_with_tools(messages=messages, max_tokens=MAX_TOKENS, task="vision", routing_tier=tier,
                                           prefer=chosen.name, principal=principal or None, reasoning_effort="none")
    except Exception as exc:  # noqa: BLE001
        return {**out, "status": "failed", "provider": chosen.name, "model": chosen.model,
                "reason": f"the vision model call failed: {type(exc).__name__}: {exc}"[:300]}
    seconds = round(time.monotonic() - started, 2)
    if not resp.success or not (resp.text or "").strip():
        return {**out, "status": "failed", "provider": chosen.name, "model": chosen.model, "seconds": seconds,
                "reason": f"the vision model gave no description: {resp.error or 'an empty answer'}"[:300]}
    if resp.provider and resp.provider != chosen.name:
        # The gateway answered from somewhere other than the cleared provider asked for: not kept.
        return {**out, "status": "failed", "reason": f"the gateway answered from {resp.provider}, not {chosen.name}"}
    return {**out, "status": "machine-read", "text": resp.text.strip(), "provider": chosen.name,
            "model": resp.model or chosen.model, "seconds": seconds}


# ------------------------------------------------------------------ entities and sections


def entities_of(text: str, source: str) -> list[dict[str, Any]]:
    """Entities in ``text``, by the platform's document extractor (the Document entity itself left out)."""
    from axiom.graph.extractors import deterministic

    if not (text or "").strip():
        return []
    found = deterministic.extract_from_document(text, source, "image")
    return [
        {"label": e.label, "name": e.name, "properties": dict(e.properties or {}), "confidence": e.confidence,
         "method": "deterministic"}
        for e in found.entities if e.label != "Document"
    ]


def sections(reading: dict[str, Any], correction: dict[str, Any] | None = None) -> list[TextSection]:
    """The retrieval text of a reading: the description (a person's correction wins), the words, the entities."""
    out: list[TextSection] = []
    desc = reading.get("description") or {}
    if correction and (correction.get("text") or "").strip():
        out.append(TextSection(correction["text"].strip(), CORRECTED_TITLE.format(by=correction.get("by") or "the filer")))
    elif desc.get("status") == "machine-read" and desc.get("text"):
        out.append(TextSection(desc["text"], DESCRIPTION_TITLE.format(model=desc.get("model", ""),
                                                                      provider=desc.get("provider", ""))))
    words = reading.get("words") or {}
    if (words.get("text") or "").strip():
        out.append(TextSection(words["text"], WORDS_TITLE.format(engine=words.get("engine") or "unknown engine")))
    ents = reading.get("entities") or []
    if ents:
        out.append(TextSection("\n".join(f"- {e['label']}: {e['name']}" for e in ents), ENTITIES_TITLE))
    return out


def with_correction(reading: dict[str, Any], correction: dict[str, Any] | None, source: str) -> dict[str, Any]:
    """The reading as served once a person corrected its description: entities re-read from their words."""
    if not correction or not (correction.get("text") or "").strip():
        return reading
    words = (reading.get("words") or {}).get("text") or ""
    return {**reading, "entities": entities_of("\n".join([correction["text"], words]), source)}


def read(ctx: ExtractionContext) -> tuple[dict[str, Any], list[TextSection]]:
    """Read the picture at ``ctx.path``: ``(reading, retrieval sections)``. Never raises."""
    from axiom.rag.ec_screening import screen_document
    from axiom.rag.ocr import read_image_words

    started = time.monotonic()
    w = read_image_words(ctx.path)
    words: dict[str, Any] = {
        "method": "ocr", "machine_read": True, "engine": w.engine, "confidence": round(w.confidence, 3),
        "text": w.text[:MAX_WORDS], "seconds": round(time.monotonic() - started, 2),
    }
    if not w.text.strip():
        words["reason"] = w.reason or "no words were found in it"
    tier, why = ctx.routing_tier or CONTROLLED, ctx.routing_reason
    if w.text.strip():
        screen = screen_document(ctx.file_name, w.text)
        if screen.severity != "none":
            tier = CONTROLLED
            why = "the words read from it carry a control marking (" + ", ".join(screen.markers_found[:4]) + ")"
    description = describe(ctx.path, tier=tier, why=why, principal=ctx.principal)
    combined = "\n".join(t for t in (description.get("text") or "", w.text) if t)
    reading: dict[str, Any] = {
        "words": words,
        "description": description,
        "entities": entities_of(combined, ctx.file_name),
    }
    if not combined.strip():
        reading["unread_reason"] = words.get("reason") or description.get("reason") or "nothing was read from it"
    return reading, sections(reading)


__all__ = [
    "CONTROLLED",
    "describe",
    "entities_of",
    "read",
    "routing_tier_for",
    "sections",
    "set_gateway_factory",
    "vision_providers",
    "with_correction",
]
