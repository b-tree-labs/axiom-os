# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The brand a message is sent under, per tenant, in three layers (ADR-20261208-1913 D14).

A message is read outside the product, in a mail client beside everything else a person
receives, so who it is from has to be obvious and the same every time. Three layers
decide it, each optional, the later winning field by field:

1. **Axiom**, the base. It is complete on its own: a node with no configuration at all
   still sends a whole, legible message (prd-notices NT-SN-3).
2. **The domain product**, whatever the installed product supplies through the web brand
   environment (:mod:`axiom.infra.web_brand`): its name, accent and support contact.
3. **The tenant's site**, its ``[tenant.brand]`` table in the tenant registry
   (:mod:`axiom.infra.tenants`), plus the tenant's own name.

The resolved fields are the message template's own names (appkit's email ``Brand``):
:meth:`MessageBrand.template` returns exactly that shape.

Per tenant, because one node may serve several and each is addressed as itself. The
same resolver feeds every message surface; nothing else keeps a brand for messages.

The accent goes on a button with white text, so it must read there first (NT-SN-6). An
accent that does not passes to the next layer down, and the reason is kept in
:attr:`MessageBrand.notes` for ``notifications check`` to show. The contrast measure is
the one the chart renderer already uses (scidisplay palettes), not a second copy.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field

from axiom.infra import web_brand

#: The shape the message template consumes (appkit's email ``Brand``), in its order. A
#: layer may set any of these; the names are the template's and must not be renamed.
TEMPLATE_FIELDS: tuple[str, ...] = (
    "name",
    "accent",
    "accent_dark",
    "wordmark_url",
    "wordmark_alt",
    "sender_display",
    "sender_address",
    "footer_text",
    "support_contact",
)
#: Every field a brand layer may set: the template's, plus the reply-to address.
BRAND_FIELDS: tuple[str, ...] = (*TEMPLATE_FIELDS, "reply_to")

#: The ink ON the accent, as appkit's tokens.css names it ``--accent-ink``: white in the
#: light theme, near-black in the dark one. WCAG AA for text asks 4.5:1 against it.
BUTTON_TEXT = "#ffffff"
BUTTON_TEXT_DARK = "#0e1424"
MIN_BUTTON_CONTRAST = 4.5
#: Used for the dark theme when no layer's accent can be made to read there.
FALLBACK_ACCENT_DARK = "#98c1ff"

_BASE_FOOTER = (
    "Sent by Axiom on behalf of the people who run this system. "
    "A notice never asks for your password."
)

#: The base layer: complete, so a node with no configuration still renders every field.
AXIOM_BASE: dict[str, str] = {
    "name": web_brand.DEFAULT_PRODUCT_NAME,
    "accent": web_brand.DEFAULT_ACCENT,
    "accent_dark": "",  # derived from the winning accent unless a layer sets it
    "wordmark_url": "",  # an https image; without one the template sets the name as text
    "wordmark_alt": "",  # derived from the resolved name unless a layer sets it
    "sender_display": "",  # derived from the top layer's name unless a layer sets it
    "sender_address": "",  # comes from the tenant's layer; there is no node default sender
    "footer_text": _BASE_FOOTER,
    "support_contact": "",
    "reply_to": "",
}

_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
_ADDRESS = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")
_MAX_TEXT = 200
_MAX_FOOTER = 400


def button_contrast(accent: str, *, dark: bool = False) -> float:
    """The contrast of the accent ink (``--accent-ink``) on *accent*, light or dark (1 to 21)."""
    from axiom.extensions.builtins.scidisplay.palettes import contrast

    return contrast(accent, BUTTON_TEXT_DARK if dark else BUTTON_TEXT)


def dark_accent_for(accent: str) -> str:
    """The same hue lightened until the dark accent ink reads on it, else the fallback."""
    from axiom.extensions.builtins.scidisplay.palettes import legible

    try:
        candidate = legible(accent, "dark", MIN_BUTTON_CONTRAST)
    except Exception:  # noqa: BLE001 - an unreadable colour takes the fallback
        return FALLBACK_ACCENT_DARK
    return (
        candidate
        if button_contrast(candidate, dark=True) >= MIN_BUTTON_CONTRAST
        else FALLBACK_ACCENT_DARK
    )


def _problem(key: str, value: str) -> str:
    """Why *value* cannot be used for *key*, or ``""`` when it can."""
    if key in ("accent", "accent_dark"):
        if not _HEX.match(value):
            return f"{key} {value!r} is not a #rrggbb colour"
        dark = key == "accent_dark"
        ratio = button_contrast(value, dark=dark)
        if ratio < MIN_BUTTON_CONTRAST:
            return (
                f"{key} {value} has contrast {ratio:.2f}:1 under its button text "
                f"({'dark' if dark else 'light'} theme), below {MIN_BUTTON_CONTRAST}:1"
            )
        return ""
    if key == "wordmark_url" and not value.startswith("https://"):
        return "wordmark_url must be an https URL"
    if key in ("sender_address", "reply_to") and not _ADDRESS.match(value):
        return f"{key} {value!r} is not an email address"
    if key == "support_contact" and not web_brand.support_href(value):
        return f"support_contact {value!r} is neither an email address nor an http(s) URL"
    if len(value) > (_MAX_FOOTER if key == "footer_text" else _MAX_TEXT):
        return f"{key} is longer than allowed"
    return ""


@dataclass(frozen=True)
class MessageBrand:
    """A tenant's resolved message brand: what every message template reads."""

    name: str
    accent: str
    accent_dark: str
    wordmark_url: str
    wordmark_alt: str
    sender_display: str
    sender_address: str
    footer_text: str
    support_contact: str
    reply_to: str
    #: The layers that contributed, bottom first: ``axiom``, then ``domain``, ``site``.
    layers: tuple[str, ...] = ("axiom",)
    #: Which layer each field came from.
    sources: Mapping[str, str] = field(default_factory=dict)
    #: Values a layer declared that could not be used, and why (shown by checks).
    notes: tuple[str, ...] = ()

    def template(self) -> dict:
        """Exactly the message template's ``Brand``: its field names, nothing else."""
        return {k: getattr(self, k) for k in TEMPLATE_FIELDS}

    def payload(self) -> dict:
        """The template's fields plus the reply-to, the support link and where each came from."""
        out = {k: getattr(self, k) for k in BRAND_FIELDS}
        out["support_href"] = web_brand.support_href(self.support_contact)
        out["layers"] = list(self.layers)
        out["sources"] = dict(self.sources)
        return out


def resolve_message_brand(layers: list[tuple[str, Mapping[str, str]]]) -> MessageBrand:
    """Resolve *layers* (``(layer name, fields)``, bottom first) over the Axiom base."""
    values = dict(AXIOM_BASE)
    sources = {k: "axiom" for k in BRAND_FIELDS}
    notes: list[str] = []
    applied = ["axiom"]
    for layer, fields in layers:
        if not fields:
            continue
        applied.append(layer)
        for key in BRAND_FIELDS:
            value = (fields.get(key) or "").strip()
            if not value:
                continue
            problem = _problem(key, value)
            if problem:
                notes.append(f"{layer}: {problem}; kept the {sources[key]} value")
                continue
            values[key] = value
            sources[key] = layer
    if not values["sender_display"]:
        # Derived: the top layer's name followed by "(Axiom)", or just "Axiom" (NT-SN-1).
        top = values["name"]
        values["sender_display"] = (
            top if top == web_brand.DEFAULT_PRODUCT_NAME else f"{top} (Axiom)"
        )
        sources["sender_display"] = sources["name"]
    if not values["wordmark_alt"]:
        values["wordmark_alt"] = values["name"]
        sources["wordmark_alt"] = sources["name"]
    if not values["accent_dark"]:
        # The winning accent's own hue, lightened until the dark accent ink reads on it.
        values["accent_dark"] = dark_accent_for(values["accent"])
        sources["accent_dark"] = sources["accent"]
    return MessageBrand(**values, layers=tuple(applied), sources=sources, notes=tuple(notes))


def _domain_layer(env: Mapping[str, str]) -> dict[str, str]:
    """What the installed product supplied, read the way every web surface reads it."""
    out: dict[str, str] = {}
    name = web_brand.supplied_product_name(env)
    if name:
        out["name"] = name
    accent = (env.get(web_brand.ACCENT_VAR) or "").strip()
    if accent:
        out["accent"] = accent
    support = (env.get(web_brand.SUPPORT_VAR) or "").strip()
    if support:
        out["support_contact"] = support
    return out


def _site_layer(tenant_id: str, env: Mapping[str, str]) -> dict[str, str]:
    from axiom.infra import tenants

    for tenant in tenants.load(env):
        if tenant.id == tenant_id:
            out = dict(tenant.brand)
            if tenant.name and "name" not in out:
                out["name"] = tenant.name
            return out
    return {}


def message_brand_for(
    tenant_id: str,
    env: Mapping[str, str] | None = None,
    *,
    overlay: Mapping[str, str] | None = None,
) -> MessageBrand:
    """The message brand for *tenant_id*: Axiom, then the domain product, then the site.

    *overlay* is more of the site's own layer, from the site's notices file (prd-notices
    NT-CF-3): it wins over the registry's ``[tenant.brand]`` field by field, and is still
    the site layer, validated like any other."""
    import os

    source = os.environ if env is None else env
    site = _site_layer(tenant_id, source)
    site.update({k: v for k, v in (overlay or {}).items() if v})
    return resolve_message_brand(
        [
            ("domain", _domain_layer(source)),
            ("site", site),
        ]
    )


__all__ = [
    "AXIOM_BASE",
    "BRAND_FIELDS",
    "BUTTON_TEXT",
    "BUTTON_TEXT_DARK",
    "FALLBACK_ACCENT_DARK",
    "MIN_BUTTON_CONTRAST",
    "TEMPLATE_FIELDS",
    "MessageBrand",
    "button_contrast",
    "dark_accent_for",
    "message_brand_for",
    "resolve_message_brand",
]
