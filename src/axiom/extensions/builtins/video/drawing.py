# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Drawing a clip's frame: its time, a trigger's marks, the border of an event in progress.

spec-video §Design, Clips, *Drawing*. numpy only (prd-video: no OpenCV): outlines,
half-transparent cells, crosses, and text in a built-in 5x7 bitmap font, scaled to the
clip. Each role of :mod:`.proof` has one color here, for every trigger.

Every function draws in place on an ``H×W×3`` ``uint8`` RGB array and clips what falls
outside it.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from .frame import require_numpy
from .proof import Box, Cells, Mark, Point

Color = tuple[int, int, int]

#: One color per role (``proof.ROLES``).
COLORS: dict[str, Color] = {
    "watched": (220, 220, 220),
    "zone": (0, 200, 255),
    "masked": (110, 110, 110),
    "found": (60, 230, 60),
    "missed": (255, 170, 0),
}
#: The border of a frame while its clip's event is in progress.
BORDER: Color = (235, 40, 40)
TEXT: Color = (255, 255, 255)
#: How much of the room shows through the text panel and through a filled cell.
PANEL_SHOW = 0.4
CELL_ALPHA = 0.5
BORDER_PX = 3

# The 5x7 font: printable ASCII from 32, five columns a glyph, bit 0 the top row.
_FONT = bytes.fromhex(
    "0000000000"  # ' '
    "00005f0000"  # '!'
    "0007000700"  # '"'
    "147f147f14"  # '#'
    "242a7f2a12"  # '$'
    "2313086462"  # '%'
    "3649552250"  # '&'
    "0005030000"  # "'"
    "001c224100"  # '('
    "0041221c00"  # ')'
    "14083e0814"  # '*'
    "08083e0808"  # '+'
    "0050300000"  # ','
    "0808080808"  # '-'
    "0060600000"  # '.'
    "2010080402"  # '/'
    "3e5149453e"  # '0'
    "00427f4000"  # '1'
    "4261514946"  # '2'
    "2141454b31"  # '3'
    "1814127f10"  # '4'
    "2745454539"  # '5'
    "3c4a494930"  # '6'
    "0171090503"  # '7'
    "3649494936"  # '8'
    "064949291e"  # '9'
    "0036360000"  # ':'
    "0056360000"  # ';'
    "0814224100"  # '<'
    "1414141414"  # '='
    "0041221408"  # '>'
    "0201510906"  # '?'
    "324979413e"  # '@'
    "7e1111117e"  # 'A'
    "7f49494936"  # 'B'
    "3e41414122"  # 'C'
    "7f4141221c"  # 'D'
    "7f49494941"  # 'E'
    "7f09090101"  # 'F'
    "3e41415132"  # 'G'
    "7f0808087f"  # 'H'
    "00417f4100"  # 'I'
    "2040413f01"  # 'J'
    "7f08142241"  # 'K'
    "7f40404040"  # 'L'
    "7f0204027f"  # 'M'
    "7f0408107f"  # 'N'
    "3e4141413e"  # 'O'
    "7f09090906"  # 'P'
    "3e4151215e"  # 'Q'
    "7f09192946"  # 'R'
    "4649494931"  # 'S'
    "01017f0101"  # 'T'
    "3f4040403f"  # 'U'
    "1f2040201f"  # 'V'
    "7f2018207f"  # 'W'
    "6314081463"  # 'X'
    "0304780403"  # 'Y'
    "6151494543"  # 'Z'
    "007f414100"  # '['
    "0204081020"  # '\\'
    "0041417f00"  # ']'
    "0402010204"  # '^'
    "4040404040"  # '_'
    "0001020400"  # '`'
    "2054545478"  # 'a'
    "7f48444438"  # 'b'
    "3844444420"  # 'c'
    "384444487f"  # 'd'
    "3854545418"  # 'e'
    "087e090102"  # 'f'
    "0c5252523e"  # 'g'
    "7f08040478"  # 'h'
    "00447d4000"  # 'i'
    "2040443d00"  # 'j'
    "7f10284400"  # 'k'
    "00417f4000"  # 'l'
    "7c04180478"  # 'm'
    "7c08040478"  # 'n'
    "3844444438"  # 'o'
    "7c14141408"  # 'p'
    "081414187c"  # 'q'
    "7c08040408"  # 'r'
    "4854545420"  # 's'
    "043f444020"  # 't'
    "3c4040207c"  # 'u'
    "1c2040201c"  # 'v'
    "3c4030403c"  # 'w'
    "4428102844"  # 'x'
    "0c5050503c"  # 'y'
    "4464544c44"  # 'z'
    "0008364100"  # '{'
    "00007f0000"  # '|'
    "0041360800"  # '}'
    "0804081008"  # '~'
)
GLYPH_W, GLYPH_H = 5, 7


def glyph(ch: str) -> Any:
    """The ``7×5`` boolean glyph of ``ch``; a character the font lacks is ``?``."""
    np = require_numpy()
    code = ord(ch) if len(ch) == 1 else 63
    if not 32 <= code <= 126:
        code = 63
    columns = _FONT[(code - 32) * GLYPH_W : (code - 31) * GLYPH_W]
    return np.array(
        [[bool(columns[c] >> r & 1) for c in range(GLYPH_W)] for r in range(GLYPH_H)], dtype=bool
    )


_GLYPHS: dict[str, Any] = {}


def _glyph(ch: str) -> Any:
    found = _GLYPHS.get(ch)
    if found is None:
        found = _GLYPHS[ch] = glyph(ch)
    return found


def scale_for(width: int) -> int:
    """The font's scale for a clip ``width`` pixels wide: 1 up to 959, then one more a 640."""
    return max(1, round(width / 640))


def line_height(scale: int) -> int:
    return (GLYPH_H + 3) * scale


def text_width(text: str, scale: int) -> int:
    return len(text) * (GLYPH_W + 1) * scale


def text(image: Any, x: int, y: int, s: str, color: Color, scale: int = 1) -> None:
    """``s`` with its top left at ``(x, y)``."""
    np = require_numpy()
    h, w = image.shape[:2]
    step = (GLYPH_W + 1) * scale
    for i, ch in enumerate(s):
        if ch == " ":
            continue
        gx = x + i * step
        if gx >= w:
            break
        g = _glyph(ch)
        if scale > 1:
            g = np.repeat(np.repeat(g, scale, axis=0), scale, axis=1)
        gh, gw = g.shape
        y0, x0 = max(0, y), max(0, gx)
        y1, x1 = min(h, y + gh), min(w, gx + gw)
        if y0 >= y1 or x0 >= x1:
            continue
        sub = g[y0 - y : y1 - y, x0 - gx : x1 - gx]
        image[y0:y1, x0:x1][sub] = color


def shade(image: Any, x0: int, y0: int, x1: int, y1: int, show: float = PANEL_SHOW) -> None:
    """Darken ``[x0, x1) × [y0, y1)``, leaving ``show`` of it."""
    h, w = image.shape[:2]
    x0, y0, x1, y1 = max(0, x0), max(0, y0), min(w, x1), min(h, y1)
    if x0 < x1 and y0 < y1:
        region = image[y0:y1, x0:x1]
        region[:] = (region * show).astype(image.dtype)


def _px(bounds: Sequence[float], w: int, h: int) -> tuple[int, int, int, int]:
    x0, y0, x1, y1 = bounds
    return round(x0 * w), round(y0 * h), round(x1 * w), round(y1 * h)


def outline(image: Any, bounds: Sequence[float], color: Color, thickness: int) -> None:
    h, w = image.shape[:2]
    x0, y0, x1, y1 = _px(bounds, w, h)
    x1, y1 = max(x1, x0 + 1), max(y1, y0 + 1)
    t = max(1, min(thickness, (x1 - x0 + 1) // 2, (y1 - y0 + 1) // 2))
    image[y0 : y0 + t, x0:x1] = color
    image[max(y0, y1 - t) : y1, x0:x1] = color
    image[y0:y1, x0 : x0 + t] = color
    image[y0:y1, max(x0, x1 - t) : x1] = color


def cells(image: Any, bounds: Sequence[float], grid: Any, color: Color) -> None:
    """Fill each true cell of ``grid``, laid evenly over ``bounds``, half transparent."""
    np = require_numpy()
    h, w = image.shape[:2]
    x0, y0, x1, y1 = _px(bounds, w, h)
    x1, y1 = min(w, x1), min(h, y1)
    if x0 >= x1 or y0 >= y1 or not grid.any():
        return
    gh, gw = grid.shape
    rows = (np.arange(y1 - y0) * gh) // (y1 - y0)
    cols = (np.arange(x1 - x0) * gw) // (x1 - x0)
    mask = grid[np.ix_(rows, cols)]
    region = image[y0:y1, x0:x1]
    paint = np.asarray(color, dtype=np.float32) * CELL_ALPHA
    region[mask] = np.rint(region[mask] * (1.0 - CELL_ALPHA) + paint).astype(image.dtype)


def cross(image: Any, at: Sequence[float], color: Color, scale: int) -> None:
    h, w = image.shape[:2]
    x, y = round(at[0] * w), round(at[1] * h)
    arm, t = 3 * scale + 2, max(1, scale)
    lo = t // 2
    image[max(0, y - lo) : y - lo + t, max(0, x - arm) : x + arm + 1] = color
    image[max(0, y - arm) : y + arm + 1, max(0, x - lo) : x - lo + t] = color


def label(image: Any, x: int, y: int, s: str, color: Color, scale: int) -> None:
    """``s`` on a dark panel with its top left at ``(x, y)``, kept inside the image."""
    h, w = image.shape[:2]
    tw, th = text_width(s, scale), GLYPH_H * scale
    x = max(0, min(x, w - tw - 2))
    y = max(0, min(y, h - th - 2))
    shade(image, x - 1, y - 1, x + tw + 1, y + th + 1)
    text(image, x, y, s, color, scale)


def border(image: Any, color: Color = BORDER, thickness: int = BORDER_PX) -> None:
    image[:thickness] = color
    image[-thickness:] = color
    image[:, :thickness] = color
    image[:, -thickness:] = color


def marks(image: Any, drawn: Iterable[Mark], scale: int) -> None:
    """Each mark in its role's color: cells first, then outlines and crosses, then labels."""
    h, w = image.shape[:2]
    drawn = list(drawn)
    for mark in drawn:
        if isinstance(mark, Cells):
            cells(image, mark.bounds, mark.grid, COLORS[mark.role])
    for mark in drawn:
        if isinstance(mark, Box):
            outline(image, mark.bounds, COLORS[mark.role], 2 * scale)
        elif isinstance(mark, Point):
            cross(image, mark.at, COLORS[mark.role], scale)
    for mark in drawn:
        if isinstance(mark, Box) and mark.label:
            x0, y0, _x1, _y1 = _px(mark.bounds, w, h)
            label(image, x0, y0 - GLYPH_H * scale - 3, mark.label, COLORS[mark.role], scale)
        elif isinstance(mark, Point) and mark.label:
            x, y = round(mark.at[0] * w), round(mark.at[1] * h)
            label(image, x + 3 * scale + 5, y - GLYPH_H * scale // 2, mark.label,
                  COLORS[mark.role], scale)  # fmt: skip


def panel(image: Any, lines: Sequence[str], scale: int) -> None:
    """The lines at the top left, white on a dark panel."""
    if not lines:
        return
    pad = 2 * scale
    height = line_height(scale)
    width = max(text_width(s, scale) for s in lines)
    shade(image, 0, 0, width + 2 * pad, len(lines) * height + pad)
    for i, s in enumerate(lines):
        text(image, pad, pad + i * height, s, TEXT, scale)


def frame(image: Any, drawn: Iterable[Mark], lines: Sequence[str], *, in_progress: bool) -> Any:
    """One clip frame: the border, then the marks, then the panel, on ``image`` itself."""
    scale = scale_for(int(image.shape[1]))
    if in_progress:
        border(image)
    marks(image, drawn, scale)
    panel(image, lines, scale)
    return image


__all__ = [
    "BORDER",
    "COLORS",
    "Color",
    "border",
    "cells",
    "cross",
    "frame",
    "glyph",
    "label",
    "line_height",
    "marks",
    "outline",
    "panel",
    "scale_for",
    "shade",
    "text",
    "text_width",
]
