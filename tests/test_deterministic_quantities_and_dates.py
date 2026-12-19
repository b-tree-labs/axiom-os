# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""IMG-A6: the platform's one deterministic entity extractor also finds quantities with units, dates
and tagged equipment, so text read from a picture and text read from a document give the same entities.

Before this, ``extract_from_document`` found document numbers, author lines and section boundaries only:
a figure's axis label ("Power (kW)") or a reading ("42.5 kW on 2026-03-14") produced no entity at all.
"""

from __future__ import annotations

from axiom.graph.extractors import deterministic as det
from axiom.graph.schema import CORE_ENTITY_TYPES


def _by(label, entities):
    return [e for e in entities if e.label == label]


def test_quantities_carry_their_value_and_unit():
    found = det.extract_quantities("Flow rose to 42.5 kW at noon, then 1,200 W; pressure 3 bar; 12 % open; -350 mV.")
    pairs = {(e.properties["value"], e.properties["unit"]) for e in found}
    assert {(42.5, "kW"), (1200.0, "W"), (3.0, "bar"), (12.0, "%"), (-350.0, "mV")} <= pairs
    assert all(e.label == "Quantity" and e.provenance == "extracted" for e in found)


def test_a_bare_number_or_a_word_is_not_a_quantity():
    assert det.extract_quantities("Figure 3 shows 76 points over 5 days in the sample.") == []
    assert det.extract_quantities("a value in the summer") == []


def test_a_unit_named_alone_on_an_axis_is_kept_as_a_unit():
    found = det.extract_quantities("Change in power since the morning (kW)")
    assert [(e.name, e.properties.get("value")) for e in found] == [("kW", None)]


def test_a_consumer_registers_its_own_units():
    try:
        det.register_units(["wib"])
        found = det.extract_quantities("The reading was 7 wib.")
        assert [(e.properties["value"], e.properties["unit"]) for e in found] == [(7.0, "wib")]
    finally:
        det.reset_units()
    assert det.extract_quantities("The reading was 7 wib.") == []


def test_dates_in_the_forms_people_write_are_normalised():
    found = det.extract_dates("Runs on 2026-01-15 (n=2), 14 March 2026 and Sep 29, 2026; not 2026-13-40.")
    assert [e.properties["iso"] for e in found] == ["2026-01-15", "2026-03-14", "2026-09-29"]
    assert all(e.label == "Date" for e in found)


def test_tagged_equipment_is_a_component():
    found = det.extract_tags("Valve FV-101 feeds pump P-7; tag TC-14 reads it. NOT-A-TAG and 2026-01-15 are not tags.")
    assert [e.name for e in found] == ["FV-101", "P-7", "TC-14"]
    assert all(e.label == "Component" for e in found)


def test_the_document_extractor_returns_them_with_its_other_entities():
    result = det.extract_from_document("Pump P-7 ran at 42.5 kW on 2026-03-14.", "figure.png", "image")
    labels = {e.label for e in result.entities}
    assert {"Document", "Quantity", "Date", "Component"} <= labels


def test_quantity_and_date_are_core_entity_types():
    names = {t.label for t in CORE_ENTITY_TYPES}
    assert {"Quantity", "Date"} <= names


def test_a_compound_or_currency_unit_on_an_axis_is_one_unit():
    """Found reading real figures: ``(cents/kW)`` and ``($)`` on an axis gave no entity, ``(degC)`` did."""
    found = det.extract_quantities("Slope (cents/kW); change (cents); rate (L/min); total ($); 3 cents/degC")
    names = [e.name for e in found]
    assert {"cents/kW", "cents", "L/min", "$", "3 cents/degC"} <= set(names)
