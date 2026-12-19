# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Synthetic scenes and marker sets for the ``color-marker`` tests (spec-video §Tests, Phase 7).

The view is dim and blue-gray, like one seen through water or tinted glass, with
sensor noise, gray clutter from black to white, and a clock burned into the top-left
corner. Colored markers are placed per :class:`Segment`: each marker's box, or nowhere.
Other colored things (a decoy of another color, a small red speck) can be added the
same way. Frames come two a second from :data:`~.scenes.T0`, so a trigger's timing
is the scene's and not the machine's, and a scene is deterministic: the noise is
seeded.

:func:`write_marker_set` writes a set in the format spec-video §Marker set describes,
with two markers (``red``, a red that wraps through hue 0, and ``neon``, a
yellow-green), two zones (``left`` and ``right``) and room between them that is in
neither. A test overrides any field.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import numpy as np

from axiom.extensions.builtins.video.frame import Frame

from .scenes import T0, Box, pixels

#: The frame size of the scenes and the working size of their sets (a whole factor of 2).
SIZE = (320, 180)
WORKING = (160, 90)
FPS = 2
#: The view: blue-gray, dim.
BACKGROUND = (55.0, 85.0, 105.0)
#: Gray clutter, from black to white: grays have no hue and never match a marker.
CLUTTER: tuple[tuple[Box, float], ...] = (
    ((0.30, 0.25, 0.36, 0.40), 245.0),
    ((0.62, 0.22, 0.70, 0.30), 15.0),
    ((0.12, 0.80, 0.30, 0.88), 160.0),
    ((0.75, 0.82, 0.92, 0.90), 90.0),
)
CLOCK: Box = (0.0, 0.0, 0.20, 0.08)
#: Where markers are looked for, and the zones.
BOUNDS: Box = (0.05, 0.15, 0.95, 0.95)
LEFT: Box = (0.08, 0.20, 0.40, 0.75)
RIGHT: Box = (0.58, 0.20, 0.92, 0.75)
#: Places a marker can be: in a zone, between them (in neither), outside ``BOUNDS``.
AT_LEFT: Box = (0.20, 0.35, 0.24, 0.55)
AT_LEFT_LOW: Box = (0.30, 0.45, 0.34, 0.65)
AT_RIGHT: Box = (0.70, 0.35, 0.74, 0.55)
BETWEEN: Box = (0.47, 0.35, 0.51, 0.55)
OUTSIDE: Box = (0.96, 0.40, 1.00, 0.60)
#: The markers' colors, as RGB: a red at about 346° and one at about 5°, both inside the
#: set's red range, which wraps through 0; a yellow-green at about 80°; and a blue
#: decoy that is neither.
RED = (200.0, 35.0, 75.0)
ORANGE_RED = (215.0, 45.0, 25.0)
NEON = (185.0, 240.0, 90.0)
BLUE = (40.0, 70.0, 230.0)
COLORS: Mapping[str, tuple[float, float, float]] = {"red": RED, "neon": NEON}


@dataclass(frozen=True)
class Segment:
    """``seconds`` of the view with each marker at its box (``None``: not in view).

    ``things`` are other colored boxes, as ``(box, rgb)``; ``gain`` multiplies the
    whole picture (a dark scene below 1, a washed-out one well above); ``session``
    starts a new session here and ``gap_s`` is that many seconds without frames first.
    """

    seconds: float
    places: Mapping[str, Box | None] = field(default_factory=dict)
    things: tuple[tuple[Box, tuple[float, float, float]], ...] = ()
    colors: Mapping[str, tuple[float, float, float]] = field(default_factory=dict)
    gain: float = 1.0
    session: str | None = None
    gap_s: float = 0.0


def _paint(image: np.ndarray, box: Box, rgb: tuple[float, float, float]) -> None:
    height, width = image.shape[:2]
    rows, cols = pixels(box, width, height)
    image[rows, cols] = rgb


def render(segment: Segment, size: tuple[int, int] = SIZE) -> np.ndarray:
    """The view as a ``float32`` RGB image, before noise."""
    width, height = size
    image = np.empty((height, width, 3), dtype=np.float32)
    image[:] = BACKGROUND
    for box, level in CLUTTER:
        _paint(image, box, (level, level, level))
    for box, rgb in segment.things:
        _paint(image, box, rgb)
    for name, box in segment.places.items():
        if box is not None:
            _paint(image, box, segment.colors.get(name, COLORS[name]))
    return image * segment.gain


def marker_scene(
    *segments: Segment,
    size: tuple[int, int] = SIZE,
    fps: int = FPS,
    noise: float = 4.0,
    seed: int = 7,
    stream: str = "cam-1",
    session: str = "s1",
) -> list[Frame]:
    """The segments one after another, ``fps`` frames a second from ``T0``, as RGB frames."""
    width, height = size
    rng = np.random.default_rng(seed)
    out: list[Frame] = []
    t, seq = 0.0, 0
    for segment in segments:
        t += segment.gap_s
        if segment.session is not None and segment.session != session:
            session, seq = segment.session, 0
        base = render(segment, size)
        for _ in range(round(segment.seconds * fps)):
            image = base.copy()
            rows, cols = pixels(CLOCK, width, height)
            clock = rng.integers(0, 256, size=(rows.stop - rows.start, cols.stop - cols.start))
            image[rows, cols] = clock[:, :, None]
            if noise:
                image += rng.normal(0.0, noise, size=image.shape).astype(np.float32)
            out.append(
                Frame(
                    stream=stream,
                    ts=(T0 + timedelta(seconds=t)).isoformat(),
                    pts=t,
                    seq=seq,
                    session_id=session,
                    array=np.clip(np.rint(image), 0, 255).astype(np.uint8),
                )
            )
            t += 1.0 / fps
            seq += 1
    return out


def marker_set_manifest(**overrides: Any) -> dict[str, Any]:
    """The set the scenes are read with, as a dict; any top-level field overridden."""
    manifest: dict[str, Any] = {
        "format": "marker-set/1",
        "name": "test-markers",
        "version": "2026-12-03.1",
        "working_size": list(WORKING),
        "bounds": list(BOUNDS),
        "masks": [list(CLOCK)],
        "markers": [
            {
                "name": "red",
                "hue": [330.0, 20.0],
                "saturation": [0.45, 1.0],
                "value": [0.3, 1.0],
                "min_pixels": 30,
            },
            {
                "name": "neon",
                "hue": [60.0, 100.0],
                "saturation": [0.4, 1.0],
                "value": [0.6, 1.0],
                "min_pixels": 30,
            },
        ],
        "zones": [
            {"name": "left", "bounds": list(LEFT)},
            {"name": "right", "bounds": list(RIGHT)},
        ],
        "guards": {"exposure": [20.0, 235.0], "clipped": 0.2},
        "provenance": {"measured_on": "the synthetic scene"},
    }
    manifest.update(overrides)
    return manifest


def write_marker_set(
    path: Path, manifest: Mapping[str, Any] | None = None, **overrides: Any
) -> Path:
    """Write a marker set to ``path`` (a file) and return it."""
    body = dict(manifest) if manifest is not None else marker_set_manifest(**overrides)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body, indent=2), encoding="utf-8")
    return path


__all__ = [
    "AT_LEFT",
    "AT_LEFT_LOW",
    "AT_RIGHT",
    "BETWEEN",
    "BLUE",
    "BOUNDS",
    "CLOCK",
    "LEFT",
    "NEON",
    "ORANGE_RED",
    "OUTSIDE",
    "RED",
    "RIGHT",
    "SIZE",
    "Segment",
    "WORKING",
    "marker_scene",
    "marker_set_manifest",
    "render",
    "write_marker_set",
]
