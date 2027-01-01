# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""How many digits to show is a scientific question, not a formatting one.

The table renderer formatted every float with ``:g`` — six significant
figures. That is wrong in both directions at once, and both are the kind of
wrong that looks fine.

**It invents precision.** Padding ``51.2`` to ``51.200`` asserts the
instrument resolved thousandths. A reader cannot tell a measured digit from
an added zero, so the display makes a claim the data does not support.

**It destroys precision.** ``f"{1234.5678:g}"`` is ``'1234.57'``. Two digits
the source carried are gone. Somebody who copies that number into a
calculation has been handed a value wrong by more than the instrument's own
error, and every step after compounds it. Display rounding is a
contribution to aggregate uncertainty that nobody budgeted for and nobody
can see.

The rules, in order:

1. **Never show a digit the value does not have.** Python's ``repr`` of a
   float is the shortest string that round-trips — exactly the digits the
   value carries, no more. That is the default, and it is not a
   coincidence that it is also the honest one.
2. **Never drop a digit the value does have**, unless something says the
   digit is not meaningful.
3. **Uncertainty is what says so.** ``51.2456 ± 0.01`` is significant to
   the hundredths: more is noise, less is loss. Where a row carries an
   uncertainty, it governs, by the ordinary convention of rounding the
   value to the uncertainty's own decimal place.
4. **A column is read down.** Aligning on the decimal point lets every
   value keep its own precision while the digits still line up — the way a
   scientific table has always been set, and the reason it does not need
   to pad each cell to a common number of decimals.

What this module will not do: choose a "nice" number of digits. There is no
such thing independent of the measurement, and inventing one is how a
display becomes an unreviewed claim about instrument resolution.
"""

from __future__ import annotations

import math
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

#: Shown where there is no value. Not an empty cell — empty reads as
#: "nothing here", a dash reads as "we looked and there is none".
ABSENT = "—"

#: Beyond these, a plain decimal expansion is more digits than a reader can
#: hold and tells them less than the exponent does. The thresholds are about
#: legibility only; inside them nothing is abbreviated.
_SCI_LARGE = 1e16
_SCI_SMALL = 1e-5


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _shortest(value: float) -> str:
    """The shortest decimal string that reads back as this exact float.

    ``repr`` already guarantees this. Using it rather than a fixed
    precision is the whole of rule 1 and rule 2: it cannot add a digit the
    value does not have, and it cannot drop one it does.
    """
    text = repr(float(value))
    if text.endswith(".0"):
        return text[:-2]
    return text


def _decimals_for(uncertainty: float) -> int | None:
    """Which decimal place an uncertainty makes meaningful.

    The ordinary convention: the value is rounded to the same place as the
    uncertainty's leading significant digit. ``±0.01`` gives two decimals.
    """
    if not math.isfinite(uncertainty) or uncertainty <= 0:
        # Zero means unstated, not exact — an instrument with no error is
        # not a thing, and treating it as one would print every digit a
        # float has as though each were measured.
        return None
    return max(0, -math.floor(math.log10(abs(uncertainty))))


def format_number(value: Any, *, uncertainty: float | None = None) -> str:
    """One value, at the precision it actually has.

    ``uncertainty`` overrides, because it is the only thing that can say a
    digit is not meaningful.
    """
    if value is None:
        return ABSENT
    if isinstance(value, bool):
        # An int in Python and a state everywhere else. Rendering it as 1
        # would throw away which was meant.
        return str(value)
    if not _is_number(value):
        return str(value)
    if isinstance(value, int):
        return str(value)

    number = float(value)
    if math.isnan(number):
        return "NaN"
    if math.isinf(number):
        return "Infinity" if number > 0 else "-Infinity"

    if uncertainty is not None:
        decimals = _decimals_for(float(uncertainty))
        if decimals is not None:
            # Decimal, not round(), so the rounding is the decimal one a
            # reader expects rather than binary-float's nearest-even.
            quantized = Decimal(repr(number)).quantize(Decimal(1).scaleb(-decimals))
            text = format(quantized, "f")
            return text.rstrip("0").rstrip(".") if "." in text else text

    magnitude = abs(number)
    if magnitude != 0 and (magnitude >= _SCI_LARGE or magnitude < _SCI_SMALL):
        # repr already switches to exponent form at these magnitudes and
        # still round-trips, so this is a legibility branch, not a
        # precision one.
        return _shortest(number)
    return _shortest(number)


#: A float written with more significant digits than this is a computed value, not a
#: reading: no instrument resolves 17 digits, and ``311.72689844370075`` claims it did.
NOISE_DIGITS = 9
#: What such a value is shown at when nothing (no uncertainty) says how many digits mean something.
DISPLAY_SIGNIFICANT = 6


def _significant_digits(number: float) -> int:
    """How many significant digits the shortest round-trip form of *number* carries."""
    digits = Decimal(repr(number)).as_tuple().digits
    text = "".join(str(d) for d in digits).strip("0")
    return len(text) or 1


def display_number(value: Any) -> str:
    """One value as a table cell shows it when no uncertainty governs it.

    Rules 1 and 2 stand: a value keeps every digit it has. But a float carrying more than
    :data:`NOISE_DIGITS` significant digits is the residue of arithmetic, and printing all of
    them asserts a resolution nobody measured, so it is shown at :data:`DISPLAY_SIGNIFICANT`.
    Anything shorter, and any whole number (the browser cannot tell 3.0 from 3), is
    :func:`format_number`'s, untouched. The browser's ``displayNumberText``
    gives the same strings (shared vectors, ``table_cell_parity.json``).
    """
    if isinstance(value, bool) or not isinstance(value, float):
        return format_number(value)
    if not math.isfinite(value) or value.is_integer() or _significant_digits(value) <= NOISE_DIGITS:
        return format_number(value)
    return format_number(float(f"{value:.{DISPLAY_SIGNIFICANT - 1}e}"))


def align_column(
    values: list[Any], *, uncertainties: list[float | None] | None = None
) -> list[str]:
    """A column of numbers, aligned on the decimal point.

    Every value keeps its own precision. Nothing is padded with invented
    digits; the padding is spaces, which claim nothing.
    """
    if not values:
        return []
    uncertainties = uncertainties or [None] * len(values)
    rendered = [
        format_number(v, uncertainty=u)
        for v, u in zip(values, uncertainties, strict=False)
    ]

    heads: list[str] = []
    tails: list[str] = []
    for text in rendered:
        if "." in text and "e" not in text.lower():
            head, tail = text.split(".", 1)
            heads.append(head)
            tails.append("." + tail)
        else:
            heads.append(text)
            tails.append("")

    head_width = max(len(h) for h in heads)
    tail_width = max(len(t) for t in tails)
    return [h.rjust(head_width) + t.ljust(tail_width) for h, t in zip(heads, tails, strict=False)]


#: Significant figures a column's largest value keeps when the column is read at one precision.
COLUMN_SIGNIFICANT = 4
#: A value under this share of its column's largest magnitude is below the column's resolution.
COLUMN_RESOLUTION = 1e-3


def column_decimals(values: list[Any]) -> int | None:
    """The decimals a numeric column is read at, or None when each value keeps its own.

    A column of averages can hold 916.045 beside 1.33333e-07: the second is arithmetic residue
    from a near-zero mean, and printed in e-notation it reads as a measured figure a thousand
    million times finer than the column beside it. When a non-zero value sits under
    :data:`COLUMN_RESOLUTION` of the column's largest magnitude, the whole column is read at the
    precision that keeps :data:`COLUMN_SIGNIFICANT` figures of its largest value, so the tiny
    value reads as 0.0 at that precision and no cell is written in e-notation.
    """
    nums = [abs(float(v)) for v in values
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))]
    top = max(nums, default=0.0)
    if top == 0.0 or not any(0.0 < v < top * COLUMN_RESOLUTION for v in nums):
        return None
    return max(0, COLUMN_SIGNIFICANT - 1 - math.floor(math.log10(top)))


def column_number(value: Any, decimals: int) -> str:
    """One value at its column's precision (:func:`column_decimals`); never minus zero."""
    out = f"{float(value):.{decimals}f}"
    return out[1:] if out.startswith("-") and not out.strip("-0.") else out


# ---------------------------------------------------------------------------
# A value with its unit, as a reader writes it in a sentence.
# ---------------------------------------------------------------------------

#: How many significant figures a value said in words carries. A sentence is read, not
#: computed from: 908 kW is what a reader writes, and the table and the read keep every digit.
SPOKEN_FIGURES = 3

#: SI prefixes a value is said with, largest first. ``u`` is read as ``µ`` in a stated unit.
_SI_PREFIXES = (
    (1e12, "T"), (1e9, "G"), (1e6, "M"), (1e3, "k"), (1.0, ""),
    (1e-3, "m"), (1e-6, "µ"), (1e-9, "n"), (1e-12, "p"),
)
_PREFIX_FACTOR = {p: f for f, p in _SI_PREFIXES if p} | {"u": 1e-6}

#: Units an SI prefix is written on. A unit not listed keeps plain digits: a percentage, a
#: temperature in degrees, a count, an instrument's own scale, a litre or a second ("3.6 ks" is
#: not how anybody writes an hour), and any compound unit.
SI_PREFIXED_UNITS = frozenset({
    "W", "Wh", "V", "A", "VA", "var", "Hz", "Pa", "J", "N", "C", "F", "Ω", "ohm", "S", "T", "Wb",
    "H", "Bq", "Gy", "Sv", "g", "m", "mol", "eV",
})


def _si_base(unit: str) -> tuple[str, float] | None:
    """``(base unit, factor of its prefix)`` for a unit an SI prefix is written on, else None."""
    if unit in SI_PREFIXED_UNITS:
        return unit, 1.0
    head, rest = unit[:1], unit[1:]
    if head in _PREFIX_FACTOR and rest in SI_PREFIXED_UNITS:
        return rest, _PREFIX_FACTOR[head]
    return None


def spoken_number(number: float, figures: int = SPOKEN_FIGURES) -> str:
    """*number* at *figures* significant figures, never fewer than its integer digits, in fixed
    notation with thousands separators and no trailing zeros."""
    if number == 0:
        return "0"
    exponent = math.floor(math.log10(abs(number)))
    decimals = max(0, figures - 1 - exponent)
    # Half away from zero, as a reader rounds (1234.5 is 1,235), on the decimal the float reads as.
    rounded = Decimal(repr(number)).quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
    text = f"{rounded:,.{decimals}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def format_quantity(value: Any, unit: str | None) -> str:
    """A value with its unit as a sentence says it: ``908 kW``, ``100 µW``, ``365°C``.

    One rule for every number an answer is written from. A unit an SI prefix is written on takes
    the prefix that puts the value between 1 and 1000 (a prefixed unit is said at the prefix its
    value takes: 0.9079 MW is 908 kW), at :data:`SPOKEN_FIGURES` significant figures, and is
    never written in scientific notation where a prefix fits. Any other unit keeps plain digits
    at the same figures, never rounding an integer digit away. No unit says so.
    """
    from axiom.extensions.builtins.scidisplay.units import reading

    if value is None:
        return "no reading"
    if not _is_number(value) or not math.isfinite(float(value)):
        return format_number(value) + (f" {unit}" if unit else "")
    number = float(value)
    stated = (unit or "").strip()
    base = _si_base(stated)
    if base is None:
        return reading(spoken_number(number), stated)
    bare, factor = base
    number *= factor
    if number == 0:
        return reading("0", bare)
    # Round first, then choose the prefix, so 999.96 W is said 1 kW rather than 1000 W.
    rounded = float(f"{number:.{SPOKEN_FIGURES}g}")
    for scale, prefix in _SI_PREFIXES:
        if abs(rounded) >= scale * (1 - 1e-12):
            if abs(rounded) / scale >= 1000 and scale == _SI_PREFIXES[0][0]:
                break  # beyond the largest prefix: said below with its power of ten
            return reading(spoken_number(rounded / scale), f"{prefix}{bare}")
    exponent = math.floor(math.log10(abs(rounded)))
    from axiom.extensions.builtins.scidisplay.chart_kinds import _sup  # noqa: PLC2701

    return reading(f"{spoken_number(rounded / 10**exponent)}×10{_sup(exponent)}", bare)


__all__ = [
    "ABSENT", "SI_PREFIXED_UNITS", "SPOKEN_FIGURES", "align_column", "column_decimals", "column_number",
    "display_number", "format_number", "format_quantity", "spoken_number",
]
