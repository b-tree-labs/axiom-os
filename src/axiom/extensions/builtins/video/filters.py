# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Frame filters: conditioning between the decoder and the bus (spec-video §Filters).

A filter is a registered frame transformer. The capture service applies a source's
chain to each decoded frame before it reaches the bus, so every trigger and the
clip recorder see the conditioned frames — a clip is the result of the whole
pipeline, not of the raw decode. A filter sees a :class:`~.frame.Frame` and returns
a :class:`~.frame.Frame`; it never sees the source kind, exactly like a trigger
(ADR-240 D3). A conditioned frame keeps its identity ``(stream, session_id, seq)``,
so a subscriber's drop-repeats still works.

Filters are declared per source, inline in the connector file::

    [[connector.params.filters]]
    name = "dewarp"
    roi = "960,540,640,360"   # x,y,w,h in source pixels; "full" by default
    tau_s = 0.5               # the low-pass time constant, seconds

A filter that raises is counted and the frame passes through it unchanged: one bad
filter never stops capture, the way one bad trigger never does.

``dewarp`` is the first filter and the only built-in for now. It is a temporal
low-pass — an exponential moving average over a region — that calms a fast
oscillation in view (the shimmer of a refracting, moving surface) while a slow
change in the same region passes. It is a heuristic and says so: it smooths, it
does not undo a geometric warp, and a fast moving object leaves a short trail. The
state is per session and resets when the session changes, the way ``motion``
re-learns its background after a reconnect.

numpy is the optional ``video`` extra and is imported when a frame is conditioned,
not at import; no video library beyond numpy is allowed here (ADR-240 D2,
prd-video §6: no OpenCV).
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

from .frame import Frame, require_numpy
from .motion import parse_roi
from .triggers import TriggerConfigError

log = logging.getLogger(__name__)


class FilterConfigError(Exception):
    """A filter setting that cannot work. The message names the setting; ``fix`` says
    what to change. Raised when the filter is built, so a refusal lands at attach."""

    def __init__(self, message: str, *, fix: str | None = None) -> None:
        super().__init__(message)
        self.fix = fix


@runtime_checkable
class FrameFilter(Protocol):
    """What a filter is: one frame in, one frame out, and a health line."""

    name: str
    version: str

    def process(self, frame: Frame) -> Frame:
        """The conditioned frame. Same identity; a new array when anything changed."""
        ...

    def health(self) -> dict[str, Any]:
        """The filter's own counters; merged into the source's status."""
        ...


class DewarpFilter:
    """A temporal low-pass over a region: calms a fast oscillation, passes a slow change.

    An exponential moving average with time constant ``tau_s`` seconds. An
    oscillation faster than the constant is attenuated; a change slower than it is
    tracked (with a lag of about ``tau_s``). The average is kept only inside ``roi``,
    as float32; pixels outside are copied through untouched. The state resets when
    the session changes, so a reconnect starts from the new session's first frame.

    It is a heuristic: it smooths intensity over time, it does not estimate or undo
    a geometric warp, and an object moving faster than the constant leaves a trail.
    """

    name = "dewarp"
    version = "0.1.0"
    description = (
        "A temporal low-pass over a region: calms a fast oscillation in view (the shimmer of a "
        "refracting, moving surface) while a slow change passes. A heuristic: it smooths, it does "
        "not undo a geometric warp, and a fast moving object leaves a short trail."
    )

    #: Every key a dewarp filter may carry.
    KEYS = frozenset({"roi", "tau_s"})
    DEFAULT_TAU_S = 0.5

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        config = dict(config or {})
        unknown = sorted(set(config) - self.KEYS)
        if unknown:
            raise FilterConfigError(
                f"dewarp has no setting {', '.join(unknown)} "
                f"(its settings: {', '.join(sorted(self.KEYS))})",
                fix=f"remove or correct {', '.join(unknown)}",
            )
        self.roi_text = str(config.get("roi", "full") or "full")
        try:
            self.roi = parse_roi(self.roi_text)  # (x, y, w, h) or None for "full"
        except TriggerConfigError as exc:
            raise FilterConfigError(exc.args[0], fix=exc.fix) from None
        tau = config.get("tau_s", self.DEFAULT_TAU_S)
        if isinstance(tau, bool) or not isinstance(tau, (int, float)) or tau <= 0:
            raise FilterConfigError(
                f"tau_s is a number of seconds above 0, got {tau!r}",
                fix=f"set tau_s = {self.DEFAULT_TAU_S}",
            )
        self.tau_s = float(tau)
        self._state: Any = None
        self._session_id: str | None = None
        self._last_pts: float | None = None
        self._frames = 0
        self._resets = 0

    # ---- the moving average -----------------------------------------------------

    def _slices(self, array: Any) -> tuple[slice, slice]:
        if self.roi is None:
            return slice(None), slice(None)
        x, y, w, h = self.roi
        return slice(y, y + h), slice(x, x + w)

    def process(self, frame: Frame) -> Frame:
        np = require_numpy()
        rows, cols = self._slices(frame.array)
        region = frame.array[rows, cols]
        if frame.session_id != self._session_id:
            # A new session: the old session's average is not this session's history.
            self._state = None
            self._last_pts = None
            self._session_id = frame.session_id
            self._resets += 1
        if self._state is None:
            self._state = region.astype(np.float32)
            self._last_pts = frame.pts
            self._frames += 1
            conditioned = self._state
        else:
            dt = None if self._last_pts is None else frame.pts - self._last_pts
            if dt is None or dt <= 0 or not np.isfinite(dt):
                alpha = 1.0  # no usable interval: take the new frame as it is
            else:
                alpha = float(1.0 - np.exp(-dt / self.tau_s))
            self._state = (1.0 - alpha) * self._state + alpha * region.astype(np.float32)
            self._last_pts = frame.pts
            self._frames += 1
            conditioned = self._state
        out = frame.array.copy()
        out[rows, cols] = np.clip(np.rint(conditioned), 0, 255).astype(np.uint8)
        return dataclasses.replace(frame, array=out)

    def health(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "method": "ema",
            "roi": self.roi_text,
            "tau_s": self.tau_s,
            "heuristic": True,
            "frames": self._frames,
            "resets": self._resets,
        }


class FilterChain:
    """A source's filters, in order. One frame in, the conditioned frame out.

    A filter that raises is counted and the frame passes through it unchanged, so a
    broken filter degrades the view, never the capture. Single-threaded: only the
    copy holding the source calls :meth:`process`.
    """

    def __init__(self, filters: Sequence[FrameFilter]) -> None:
        self._filters: tuple[FrameFilter, ...] = tuple(filters)
        self._errors = 0
        self._last_error: str | None = None

    def process(self, frame: Frame) -> Frame:
        for f in self._filters:
            try:
                frame = f.process(frame)
            except Exception as exc:  # noqa: BLE001 - one bad filter never stops capture
                self._errors += 1
                self._last_error = f"{f.name}: {type(exc).__name__}: {exc}"
                log.warning("video: filter %s raised, frame passes through it: %s", f.name, exc)
        return frame

    def health(self) -> dict[str, Any]:
        return {
            "filters": [dict(f.health()) for f in self._filters],
            "errors": self._errors,
            "last_error": self._last_error,
        }


#: The built-in filters, by the name a connector file attaches them under.
BUILTINS: dict[str, type] = {"dewarp": DewarpFilter}


def build_filter(name: str, config: Mapping[str, Any]) -> FrameFilter:
    """One filter by name and config. An unknown name is refused, naming what exists."""
    cls = BUILTINS.get(name)
    if cls is None:
        known = ", ".join(sorted(BUILTINS)) or "none registered"
        raise FilterConfigError(
            f"unknown filter {name!r} (registered filters: {known})",
            fix=f"use one of: {known}",
        )
    return cls(config)


def build_chain(tables: Iterable[Mapping[str, Any]]) -> FilterChain:
    """A source's ``[[connector.params.filters]]`` tables, in order, as one chain.

    Each table's ``name`` selects the filter and everything else is its config. A
    table with no name is refused; a setting a filter does not have is refused by
    the filter, with its fix.
    """
    filters: list[FrameFilter] = []
    for table in tables:
        table = dict(table)
        name = table.pop("name", None)
        if not name:
            raise FilterConfigError(
                "a filter table needs a name",
                fix='set name = "dewarp", or one of the registered filters',
            )
        filters.append(build_filter(str(name), table))
    return FilterChain(filters)


__all__ = [
    "BUILTINS",
    "DewarpFilter",
    "FilterChain",
    "FilterConfigError",
    "FrameFilter",
    "build_chain",
    "build_filter",
]
