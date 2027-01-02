# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A value with a unit is said the way a reader writes it: an SI prefix, about three
significant figures, and never scientific notation where a prefix fits.

Seen in a chat answer: a power "peaked at 9.079 × 10⁵ W" and its low read "0.0001 W". A reader
writes 908 kW and 100 µW. The model writes the numbers it is given, so the numbers it is given
are written this way (``format_quantity``), and the prompt says so for any it writes itself.
"""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.scidisplay.numeric_format import format_quantity


@pytest.mark.parametrize(("value", "unit", "said"), [
    (907912.4, "W", "908 kW"),
    (0.0001, "W", "100 µW"),
    (922300.4, "W", "922 kW"),
    (1.1e6, "W", "1.1 MW"),
    (999.96, "W", "1 kW"),  # rounding carries into the next prefix, never "1000 W"
    (12.5, "W", "12.5 W"),
    (0.0, "W", "0 W"),
    (-2500.0, "V", "-2.5 kV"),
    (0.000123, "A", "123 µA"),
    (0.9079, "MW", "908 kW"),  # a prefixed unit is said at the prefix its value takes
    (4500.0, "mA", "4.5 A"),
    (1500.0, "g", "1.5 kg"),
    (2.5e9, "Hz", "2.5 GHz"),
])
def test_an_si_unit_takes_the_prefix_its_value_needs(value: float, unit: str, said: str) -> None:
    assert format_quantity(value, unit) == said


@pytest.mark.parametrize(("value", "unit", "said"), [
    (365.12, "degC", "365°C"),
    (14.73, "degC", "14.7°C"),
    (1234.5, "degC", "1,235°C"),  # an integer digit is never rounded away
    (99.87, "percent", "99.9%"),
    (0.2, "L/s", "0.2 L/s"),  # not a unit an SI prefix is glued to here: plain, three figures
    (3600.0, "s", "3,600 s"),  # "3.6 ks" is not how anybody writes an hour
    (1877776.0, "count", "1,877,776 count"),
])
def test_a_unit_no_prefix_attaches_to_keeps_plain_digits(value: float, unit: str, said: str) -> None:
    assert format_quantity(value, unit) == said


def test_no_value_is_ever_said_in_scientific_notation_where_a_prefix_fits() -> None:
    for exp in range(-11, 14):
        for mantissa in (1.0, 2.345, 9.999):
            text = format_quantity(mantissa * 10**exp, "W")
            assert "e" not in text.replace("µ", "") and "×" not in text, text


def test_a_value_with_no_unit_is_said_with_three_figures_and_says_the_unit_is_missing() -> None:
    assert format_quantity(907912.4, "") == "907,912 (no unit)"
    assert format_quantity(None, "W") == "no reading"
