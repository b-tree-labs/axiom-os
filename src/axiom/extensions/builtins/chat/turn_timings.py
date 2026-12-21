# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""How long each step of a chat turn took: recorded on the turn, logged once, never in the way.

A turn that took 17 seconds, of which the model call was 2, left nothing saying where the other
15 went. Each step of a turn is now timed by wall clock and the times are kept on the turn's own
record (``session.context["turn_data"]["timings"]``, milliseconds), and one INFO line per turn
summarizes them::

    chat turn timings: setup=40ms route=3ms retrieval=612ms prompt=21ms model=2140ms \
persist=6ms other=12ms model_calls=1 effort=low total=2834ms session=<id>

``effort`` is the reasoning effort decided for the turn (``turn_data["effort"]``), present when one was.

Steps are exclusive: a step inside another (retrieval inside prompt building) is counted once, in
the inner step, so the steps and ``other`` add up to ``total``. The surface that opens the turn
first owns it (the web route, so setup and persistence are inside it); a turn opened inside it
(the agent's own) joins it rather than starting a second, so there is one line per turn.

Timing never raises into a turn: every failure of its own is swallowed. Errors raised by the
turn's own code pass through unchanged.
"""

from __future__ import annotations

import contextvars
import functools
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

_log = logging.getLogger(__name__)

#: The order steps are listed in. A step not listed here is written after these.
STEP_ORDER = (
    "gateway",
    "setup",
    "route",
    "self_answer",
    "chart",
    "retrieval",
    "prompt",
    "tool_select",
    "model",
    "tools",
    "persist",
)

_CURRENT: contextvars.ContextVar[TurnTimings | None] = contextvars.ContextVar(
    "axiom_chat_turn_timings", default=None
)


def _now() -> float:
    return time.perf_counter()


class TurnTimings:
    """The steps of one turn, in milliseconds, exclusive of the steps inside them."""

    def __init__(self) -> None:
        self.started = _now()
        self.steps: dict[str, float] = {}
        self.counts: dict[str, int] = {}
        self._stack: list[list[Any]] = []  # [name, started, child_ms]
        self._owner = threading.get_ident()
        self._lock = threading.Lock()

    def _enter(self, name: str) -> list[Any] | None:
        frame = [name, _now(), 0.0]
        if threading.get_ident() == self._owner:
            self._stack.append(frame)
        return frame

    def _exit(self, frame: list[Any]) -> None:
        elapsed = (_now() - frame[1]) * 1000.0
        name = frame[0]
        with self._lock:
            if threading.get_ident() == self._owner and self._stack and self._stack[-1] is frame:
                self._stack.pop()
                if self._stack:
                    self._stack[-1][2] += elapsed
                own = max(0.0, elapsed - frame[2])
            else:  # a step in a worker thread: counted whole, without the owner's nesting
                own = elapsed
            self.steps[name] = self.steps.get(name, 0.0) + own
            self.counts[name] = self.counts.get(name, 0) + 1

    def snapshot(self) -> dict[str, int]:
        """The steps so far, whole milliseconds, in :data:`STEP_ORDER`, with ``model_calls``."""
        names = [n for n in STEP_ORDER if n in self.steps] + sorted(
            n for n in self.steps if n not in STEP_ORDER
        )
        out = {n: int(round(self.steps[n])) for n in names}
        if self.counts.get("model"):
            out["model_calls"] = self.counts["model"]
        return out

    def finished(self) -> dict[str, int]:
        """The whole turn: every step, ``other`` (time in no step) and ``total``."""
        out = self.snapshot()
        total = (_now() - self.started) * 1000.0
        other = total - sum(self.steps.values())
        if other >= 0.5:
            out["other"] = int(round(other))
        out["total"] = int(round(total))
        return out


def current() -> TurnTimings | None:
    """The turn being timed in this context, or None."""
    return _CURRENT.get()


def summary_line(timings: dict[str, int], session_id: str, effort: str = "") -> str:
    """The one INFO line for a turn (see the module docstring). ``effort`` is the turn's decided level, when one was."""
    parts = []
    for name, value in timings.items():
        if name == "total":
            continue
        parts.append(f"{name}={value}" if name == "model_calls" else f"{name}={value}ms")
    # model_calls sits right before total, so the line reads steps, count, total.
    steps = [p for p in parts if not p.startswith("model_calls=")]
    calls = [p for p in parts if p.startswith("model_calls=")]
    return " ".join(
        [
            "chat turn timings:",
            *steps,
            *calls,
            *([f"effort={effort}"] if effort else []),
            f"total={timings.get('total', 0)}ms",
            f"session={session_id}",
        ]
    )


def note(session: Any, timings: TurnTimings | None = None) -> None:
    """Write the steps so far onto ``session``'s ``turn_data``. Never raises."""
    try:
        rec = timings or current()
        if rec is not None:
            _write(session, rec.snapshot())
    except Exception:  # noqa: BLE001 - a record of the time never stops the turn
        pass


def _write(session: Any, values: dict[str, int]) -> None:
    ctx = getattr(session, "context", None)
    if ctx is None and session is not None:
        try:
            session.context = ctx = {}
        except Exception:  # noqa: BLE001
            return
    if isinstance(ctx, dict):
        turn_data = ctx.setdefault("turn_data", {})
        if isinstance(turn_data, dict):
            turn_data["timings"] = dict(values)


def _effort_of(session: Any) -> str:
    """The effort level decided for the turn (``turn_data["effort"]``), or "". Never raises."""
    try:
        return str(((getattr(session, "context", None) or {}).get("turn_data") or {}).get("effort", {}).get("level") or "")
    except Exception:  # noqa: BLE001
        return ""


@contextmanager
def turn(session: Any) -> Iterator[TurnTimings | None]:
    """Time one turn of ``session``. Inside a turn already being timed, join it.

    On leaving the outermost turn the timings are written to ``session``'s ``turn_data`` and one
    INFO line is logged, whether the turn succeeded or raised.
    """
    existing = _CURRENT.get()
    if existing is not None:
        yield existing
        return
    rec: TurnTimings | None = None
    token = None
    try:
        rec = TurnTimings()
        token = _CURRENT.set(rec)
    except Exception:  # noqa: BLE001 - an untimed turn is still a turn
        rec = None
    try:
        yield rec
    finally:
        if token is not None:
            try:
                _CURRENT.reset(token)
            except Exception:  # noqa: BLE001
                pass
        if rec is not None:
            try:
                values = rec.finished()
                _write(session, values)
                _log.info(summary_line(values, str(getattr(session, "session_id", "") or ""), _effort_of(session)))
            except Exception:  # noqa: BLE001 - timing never costs a turn
                pass


@contextmanager
def step(name: str) -> Iterator[None]:
    """Time ``name`` as a step of the current turn; a no-op outside one. Never raises its own errors."""
    rec = _CURRENT.get()
    frame = None
    if rec is not None:
        try:
            frame = rec._enter(name)
        except Exception:  # noqa: BLE001
            frame = None
    try:
        yield
    finally:
        if frame is not None:
            try:
                rec._exit(frame)  # type: ignore[union-attr]
            except Exception:  # noqa: BLE001
                pass


def timed(name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorate a function so each call is timed as step ``name``."""

    def wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        def inner(*args: Any, **kwargs: Any) -> Any:
            with step(name):
                return fn(*args, **kwargs)

        return inner

    return wrap


__all__ = ["STEP_ORDER", "TurnTimings", "current", "note", "step", "summary_line", "timed", "turn"]
