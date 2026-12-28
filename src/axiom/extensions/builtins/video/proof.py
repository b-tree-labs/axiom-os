# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""What a trigger read, as marks a clip draws (VID-041, spec-video §Proof).

A trigger may implement ``proof() -> Proof | None``: what the frame it last read showed
it. Every mark is in fractions of the frame, so it does not depend on the size the
trigger read at or the size the clip is drawn at, and carries a role from
:data:`ROLES`; the clip draws each role in one color (``drawing.COLORS``), so a trigger
never draws and never picks a color.

:func:`checked` keeps the marks that fit and counts the rest: a mark out of the frame
or inside out, a role that is not one, or a grid that is not a 2-D boolean array.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

#: ``watched``: where a trigger looks; ``zone``: a named place a result is put in;
#: ``masked``: what it ignores; ``found``: what it read; ``missed``: what it looked for
#: and did not find, or a guard that failed.
ROLES = ("watched", "zone", "masked", "found", "missed")
#: The most lines a proof's text keeps, and the longest a line is.
MAX_LINES = 8
MAX_LINE = 96
#: The most cells a grid has on a side.
MAX_CELLS = 1024

Bounds = tuple[float, float, float, float]


@dataclass(frozen=True)
class Box:
    """An outline over ``bounds`` (``[x0, y0, x1, y1]``), its ``label`` above it."""

    bounds: Bounds
    role: str
    label: str | None = None


@dataclass(frozen=True, eq=False)
class Cells:
    """A 2-D boolean ``grid`` laid evenly over ``bounds``; each true cell is filled."""

    bounds: Bounds
    grid: Any
    role: str


@dataclass(frozen=True)
class Point:
    """A cross at ``at`` (``[x, y]``), its ``label`` beside it."""

    at: tuple[float, float]
    role: str
    label: str | None = None


Mark = Box | Cells | Point


@dataclass(frozen=True, eq=False)
class Proof:
    """A trigger's marks and its lines of text."""

    marks: tuple[Mark, ...] = ()
    lines: tuple[str, ...] = field(default_factory=tuple)


def _fraction(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and 0.0 <= value <= 1.0
    )


def _bounds_fit(bounds: Any) -> bool:
    try:
        x0, y0, x1, y1 = bounds
    except (TypeError, ValueError):
        return False
    return all(_fraction(v) for v in (x0, y0, x1, y1)) and x0 < x1 and y0 < y1


def _grid_fits(grid: Any) -> bool:
    shape = getattr(grid, "shape", None)
    dtype = getattr(grid, "dtype", None)
    return (
        shape is not None
        and len(shape) == 2
        and 0 < shape[0] <= MAX_CELLS
        and 0 < shape[1] <= MAX_CELLS
        and str(dtype) == "bool"
    )


def fits(mark: Any) -> bool:
    """Can ``mark`` be drawn as it is?"""
    if getattr(mark, "role", None) not in ROLES:
        return False
    if isinstance(mark, Box):
        return _bounds_fit(mark.bounds)
    if isinstance(mark, Cells):
        return _bounds_fit(mark.bounds) and _grid_fits(mark.grid)
    if isinstance(mark, Point):
        try:
            x, y = mark.at
        except (TypeError, ValueError):
            return False
        return _fraction(x) and _fraction(y)
    return False


def checked(proof: Any) -> tuple[Proof | None, int]:
    """``(the proof with only the marks that fit, how many were dropped)``.

    Something that is not a :class:`Proof` is ``(None, 1)``. Lines past :data:`MAX_LINES`
    are dropped and each is cut to :data:`MAX_LINE` characters; neither is counted.
    """
    if not isinstance(proof, Proof):
        return None, 1
    marks = tuple(proof.marks or ())
    kept = tuple(m for m in marks if fits(m))
    lines = tuple(str(line)[:MAX_LINE] for line in tuple(proof.lines or ())[:MAX_LINES])
    if len(kept) == len(marks) and lines == tuple(proof.lines or ()):
        return proof, 0
    return Proof(marks=kept, lines=lines), len(marks) - len(kept)


def boxes(bounds: Iterable[Bounds], role: str, labels: Iterable[str | None] = ()) -> list[Box]:
    """One :class:`Box` per bounds, with the labels in order (``None`` past them)."""
    names = list(labels)
    return [
        Box(tuple(b), role, names[i] if i < len(names) else None)  # type: ignore[arg-type]
        for i, b in enumerate(bounds)
    ]


__all__ = [
    "Box",
    "Bounds",
    "Cells",
    "MAX_CELLS",
    "MAX_LINE",
    "MAX_LINES",
    "Mark",
    "Point",
    "Proof",
    "ROLES",
    "boxes",
    "checked",
    "fits",
]
