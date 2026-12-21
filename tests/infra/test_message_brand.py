# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A message's brand resolves in three layers, per tenant (ADR-20261208-1913 D14, prd-notices 8).

Axiom is the base and renders completely with no configuration. A domain product may
overlay it (what the installed product supplies), and the tenant's site may overlay that
(its ``[tenant.brand]`` table in the tenant registry). Each is optional; the later layer
wins field by field. The accent must read under its button text in each theme before it
is used. The resolved brand is exactly the message template's ``Brand`` shape.
"""

from __future__ import annotations

import pytest

from axiom.infra import message_brand as mb
from axiom.infra import tenants
from axiom.infra.web_brand import DEFAULT_ACCENT

#: appkit's email template ``Brand`` (axiom-appkit #345): these names, in this set.
TEMPLATE_BRAND = {
    "name",
    "accent",
    "accent_dark",
    "wordmark_url",
    "wordmark_alt",
    "sender_display",
    "sender_address",
    "footer_text",
    "support_contact",
}


@pytest.fixture
def registry(tmp_path):
    def write(text: str) -> dict:
        path = tmp_path / "tenants.toml"
        path.write_text(text)
        tenants._reset_for_tests()
        return {tenants.TENANTS_FILE_ENV: str(path)}

    yield write
    tenants._reset_for_tests()


def test_the_resolved_brand_serializes_to_the_templates_brand_shape(registry):
    env = registry('[[tenant]]\nid = "site-a"\nname = "Site A"\n')
    for brand in (mb.message_brand_for("site-a", env={}), mb.message_brand_for("site-a", env=env)):
        shape = brand.template()
        assert set(shape) == TEMPLATE_BRAND
        assert all(isinstance(v, str) for v in shape.values())
        assert set(brand.payload()) >= TEMPLATE_BRAND


# NT-SN-3
def test_with_no_configuration_every_field_renders_from_the_axiom_base():
    brand = mb.message_brand_for("site-a", env={})
    shape = brand.template()
    assert shape["name"] == "Axiom" and shape["wordmark_alt"] == "Axiom"
    assert shape["wordmark_url"] == ""  # the template sets the name as text
    assert shape["accent"] == DEFAULT_ACCENT
    assert mb.button_contrast(shape["accent_dark"], dark=True) >= mb.MIN_BUTTON_CONTRAST
    assert shape["sender_display"] == "Axiom"
    assert shape["footer_text"] and "password" in shape["footer_text"].lower()
    assert brand.layers == ("axiom",)
    assert set(brand.sources.values()) == {"axiom"}


# NT-SN-2
def test_later_layers_win_field_by_field_and_each_tenant_has_its_own(registry):
    env = registry(
        '[[tenant]]\nid = "site-a"\nname = "Site A"\n'
        '[tenant.brand]\nwordmark_url = "https://example.org/a.svg"\nfooter_text = "Site A operations"\n'
        '[[tenant]]\nid = "site-b"\nname = "Site B"\n'
    )
    env |= {"AXIOM_BRAND_NAME": "Product", "AXIOM_BRAND_ACCENT": "#1b3fa6"}

    a = mb.message_brand_for("site-a", env=env)
    assert a.layers == ("axiom", "domain", "site")
    assert a.name == "Site A" and a.sources["name"] == "site"
    assert a.wordmark_url == "https://example.org/a.svg" and a.sources["wordmark_url"] == "site"
    assert a.wordmark_alt == "Site A"
    assert a.accent == "#1b3fa6" and a.sources["accent"] == "domain"
    assert a.accent_dark != a.accent and a.sources["accent_dark"] == "domain"
    assert a.footer_text == "Site A operations"
    assert a.sender_display == "Site A (Axiom)"  # derived from the top layer's name

    b = mb.message_brand_for("site-b", env=env)
    assert b.name == "Site B" and b.wordmark_url == "" and b.footer_text != a.footer_text

    other = mb.message_brand_for("not-declared", env=env)
    assert other.layers == ("axiom", "domain") and other.name == "Product"


def test_an_explicit_display_overrides_the_derived_one_and_a_bad_field_falls_through(registry):
    env = registry(
        '[[tenant]]\nid = "site-a"\nname = "Site A"\n'
        '[tenant.brand]\nsender_display = "Site A notices"\naccent = "orange"\n'
        'sender_address = "not-an-address"\nwordmark_url = "http://example.org/a.svg"\n'
    )
    a = mb.message_brand_for("site-a", env=env)
    assert a.sender_display == "Site A notices"
    assert a.accent == DEFAULT_ACCENT and a.sources["accent"] == "axiom"
    assert a.sender_address == "" and a.wordmark_url == ""
    for field in ("sender_address", "accent", "wordmark_url"):
        assert any(field in n for n in a.notes), field


# NT-SN-6
def test_an_accent_that_does_not_read_under_button_text_gives_way_to_the_next_layer(registry):
    env = registry('[[tenant]]\nid = "site-a"\n[tenant.brand]\naccent = "#ffd200"\n')
    a = mb.message_brand_for("site-a", env=env | {"AXIOM_BRAND_ACCENT": "#1b3fa6"})
    assert a.accent == "#1b3fa6" and a.sources["accent"] == "domain"
    assert any("#ffd200" in n and "contrast" in n for n in a.notes)

    b = mb.message_brand_for("site-a", env=env | {"AXIOM_BRAND_ACCENT": "#98c1ff"})
    assert b.accent == DEFAULT_ACCENT and b.sources["accent"] == "axiom"
    assert mb.button_contrast(b.accent) >= mb.MIN_BUTTON_CONTRAST


def test_a_dark_accent_must_read_under_the_dark_accent_ink(registry):
    env = registry('[[tenant]]\nid = "site-a"\n[tenant.brand]\naccent_dark = "#1b3fa6"\n')
    a = mb.message_brand_for("site-a", env=env)
    assert a.accent_dark != "#1b3fa6"  # dark ink does not read on a dark blue
    assert mb.button_contrast(a.accent_dark, dark=True) >= mb.MIN_BUTTON_CONTRAST
    assert any("accent_dark" in n for n in a.notes)

    ok = registry('[[tenant]]\nid = "site-a"\n[tenant.brand]\naccent_dark = "#98c1ff"\n')
    assert mb.message_brand_for("site-a", env=ok).accent_dark == "#98c1ff"


def test_the_registry_reads_a_brand_table_and_refuses_a_malformed_one():
    (t,) = tenants.parse('[[tenant]]\nid = "site-a"\n[tenant.brand]\nfooter_text = "x"\n')
    assert dict(t.brand) == {"footer_text": "x"}
    with pytest.raises(tenants.TenantsFileError, match="brand"):
        tenants.parse('[[tenant]]\nid = "site-a"\nbrand = "loud"\n')
    with pytest.raises(tenants.TenantsFileError, match="unknown"):
        tenants.parse('[[tenant]]\nid = "site-a"\n[tenant.brand]\ncolour = "#000000"\n')
