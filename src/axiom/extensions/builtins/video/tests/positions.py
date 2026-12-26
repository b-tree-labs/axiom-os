# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Scenes and sets for the ``reference-position`` tests.

A scene is a plain, slightly noisy room with a *slider*: a textured block that moves
up and down a column, the way a part does in a gauge or on a shaft. The block's
pattern is a smooth function of position, rendered at any fractional row, so where
it is is known to a small fraction of a pixel and a test can check what the trigger
reads against it. A set is built from frames of the same scene, the way a consumer
cuts its pictures from its own camera.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from axiom.extensions.builtins.video.frame import Frame
from axiom.extensions.builtins.video.position_set import write_position_set
from axiom.extensions.builtins.video.reference_position import ReferencePositionTrigger
from axiom.extensions.builtins.video.triggers import TriggerEvent

from .scenes import seconds_after_t0, ts_at

SIZE = (320, 240)  # width, height
SLIDER = (40, 30)  # width, height of the block
COLUMN = 140  # the block's left edge
#: The search box: a band around the slider's column, the full height but for a margin.
BOX = (100 / 320, 10 / 240, 220 / 320, 230 / 240)


def _pattern(u: np.ndarray, v: np.ndarray) -> np.ndarray:
    """The block's luma at (row ``u``, column ``v``) inside it: smooth, with texture both ways."""
    return (
        120.0
        + 60.0 * np.sin(0.55 * u) * np.cos(0.35 * v)
        + 40.0 * np.sin(0.21 * u + 0.43 * v)
        + 25.0 * np.cos(0.9 * u - 0.2 * v)
    )


def render(
    top: float | None,
    *,
    size: tuple[int, int] = SIZE,
    background: float = 90.0,
    noise: float = 2.0,
    seed: int = 0,
    contrast: float = 1.0,
    gradient: float = 10.0,
    column: int = COLUMN,
) -> np.ndarray:
    """An RGB ``uint8`` frame with the slider's top edge at row ``top`` (fractional), or none."""
    width, height = size
    rows = np.arange(height, dtype=np.float64)[:, None]
    cols = np.arange(width, dtype=np.float64)[None, :]
    luma = background + gradient * cols / width + 0.0 * rows
    if top is not None:
        sw, sh = SLIDER
        u = rows - top
        v = cols - column
        inside = (u >= 0) & (u < sh) & (v >= 0) & (v < sw)
        block = background + contrast * (_pattern(u, v) - background)
        luma = np.where(inside, block, luma)
    luma = luma + np.random.default_rng(seed).normal(0.0, noise, luma.shape)
    gray = np.clip(np.rint(luma), 0, 255).astype(np.uint8)
    return np.repeat(gray[:, :, None], 3, axis=2)


def frame(i: int, top: float | None, *, fps: int = 10, session: str = "s1", **kw: Any) -> Frame:
    return Frame("cam-1", ts_at(i, fps=fps), i / fps, i, session, render(top, seed=i, **kw))


def scene(tops: Sequence[float | None], *, fps: int = 10, **kw: Any) -> list[Frame]:
    """One frame per entry of ``tops``, ``fps`` frames a second."""
    return [frame(i, top, fps=fps, **kw) for i, top in enumerate(tops)]


def picture_at(top: int, *, size: tuple[int, int] = SIZE, k: int = 1) -> np.ndarray:
    """The slider's picture, cut from a clean frame with it at ``top``, at the working size."""
    rgb = render(top, size=size, noise=0.0).astype(np.float32)
    luma = rgb @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    if k > 1:
        h, w = luma.shape
        luma = luma[: h // k * k, : w // k * k].reshape(h // k, k, w // k, k).mean(axis=(1, 3))
    sw, sh = SLIDER
    return luma[top // k : (top + sh) // k, COLUMN // k : (COLUMN + sw) // k]


def centre(top: float, *, size: tuple[int, int] = SIZE) -> float:
    """The slider's centre row as a fraction of the frame's height: what a reading says."""
    return (top + SLIDER[1] / 2) / size[1]


@dataclass(frozen=True)
class SliderSet:
    path: Path
    manifest: dict[str, Any]
    images: dict[str, np.ndarray]

    @property
    def manifest_path(self) -> Path:
        return self.path / "position-set.json"


def slider_set(
    directory: Path,
    *,
    tops: Iterable[int] = (60,),
    k: int = 1,
    min_match: float = 0.8,
    min_contrast_: Any = None,
    track_: Any = None,
    **changes: Any,
) -> SliderSet:
    """A set with one item, ``slider``, whose references are its picture at each of ``tops``."""
    width, height = SIZE
    images = {f"slider-{t}.npy": picture_at(t, k=k) for t in tops}
    manifest: dict[str, Any] = {
        "format": "position-set/1",
        "name": "sliders",
        "version": "1",
        "working_size": [width // k, height // k],
        "items": [
            {
                "name": "slider",
                "bounds": list(BOX),
                "min_match": min_match,
                **({} if min_contrast_ is None else {"min_contrast": min_contrast_}),
                **({} if track_ is None else {"track": track_}),
                "references": [{"image": f} for f in images],
            }
        ],
        **changes,
    }
    write_position_set(directory, manifest, images)
    return SliderSet(directory, manifest, images)


TIMING: dict[str, float] = {"sample_s": 0.5, "smooth_s": 0.0, "heartbeat_s": 600.0}


def trigger_for(s: SliderSet, **settings: Any) -> ReferencePositionTrigger:
    trigger = ReferencePositionTrigger({"position_set": str(s.path), **TIMING, **settings})
    trigger.start()
    return trigger


def watch(
    trigger: ReferencePositionTrigger, frames: Iterable[Frame], item: str = "slider"
) -> tuple[list[tuple[float, dict[str, Any]]], list[TriggerEvent]]:
    """``(seconds, the item's health row)`` after every frame, and every event."""
    seen, events = [], []
    for f in frames:
        events.extend(trigger.observe(f))
        seen.append((seconds_after_t0(f.ts), dict(trigger.health()["items"][item])))
    return seen, events


__all__ = [
    "BOX",
    "SIZE",
    "SLIDER",
    "TIMING",
    "SliderSet",
    "centre",
    "frame",
    "picture_at",
    "render",
    "scene",
    "slider_set",
    "trigger_for",
    "watch",
]
