# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The zero tick of a value axis reads ``0``.

An axis that runs through zero in steps such as 0.2 reaches it as a float a hair below
(``-0.4 + 2 * 0.2``); rounded, that is negative zero, and the axis read ``-0``.
"""

from __future__ import annotations

from axiom.extensions.builtins.scidisplay.chart_svg import _tick_text


def test_a_tick_a_hair_below_zero_reads_zero() -> None:
    assert _tick_text(-5.551115123125783e-17, 1.0, "degC") == "0"
    assert _tick_text(-0.0, 1.0, "") == "0"


def test_a_real_negative_tick_keeps_its_sign() -> None:
    assert _tick_text(-0.2, 1.0, "degC") == "-0.2"
