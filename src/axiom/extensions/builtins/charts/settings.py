# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""What a reader may set on a chart: one list, read by the page and by chat.

A chart's settings used to be written twice: once as rows of the page's settings menu and
once as whatever chat happened to know how to change. The two drifted, so a setting a person
could click was one they could not ask for. Here each setting is defined once
(:data:`DEFINITIONS`): its id, the words for it, what kind of value it takes, where it applies
(one chart, or every chart of a group), which charts it applies to, and the words a person
might search for it by.

**A setting reaches a chart as a declared control.** :func:`controls_for` turns the
definitions that apply to one chart into controls of its document (ChartSpec ``controls``,
bound to a parameter of the chart's data verb). That is the seam the platform already has for
"a thing on a chart that a reader, a link or a chat action sets": the page draws it, a chat
action names it by id (``set_control``), the renderer refuses a value it cannot take and says
so, and the value arrives at the data verb as a parameter. Each such control carries
``setting``: the definition's id, section, scope and search words, and the value the chart's
author wrote. A page seats a control that carries it with the chart's settings instead of in
the row of controls above the picture, and marks one that differs from ``default``.

**The author's value is the default, never a limit.** A template that says half-hour means
opens on half-hour means; a reader who asks for ten minutes gets ten minutes on that chart,
shown as changed, and one step back to what the author wrote.

The list starts with the settings of a windowed chart (a chart whose points are means over
windows of time). The settings a page still keeps for itself (which readings, which clock,
the scale, colours, width) have the same shape and move here without reshaping it.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

#: The parameters of the chart's data verb a setting rides, by setting id.
WINDOW_PARAM = "window_s"
START_PARAM = "windows_from"
TIME_PARAM = "time_as"
REFERENCE_PARAM = "reference"

#: Where a chart's windows are counted from.
FROM_FIRST, FROM_CLOCK = "first_reading", "clock"
#: What a time axis is labelled in.
AS_HOURS, AS_CLOCK = "hours", "clock"

#: Window lengths offered as one press, in seconds; a reader may also type another.
STEPS = (60, 300, 600, 900, 1800, 3600)
#: The most windows one chart is asked to draw, and the fewest that are still a chart.
MOST_WINDOWS, FEWEST_WINDOWS = 1440, 2
#: The span a chart of one day covers, which bounds a window before the day's run is known.
DAY_S = 86400

SCOPES = ("graph", "group")
SECTIONS = ("data", "axes", "compare", "lines", "look")


@dataclass(frozen=True)
class Definition:
    """One setting, as the page and chat both read it."""

    id: str
    label: str
    #: ``duration`` (seconds, bounded), ``choice`` (one of ``options``) or ``channel`` (one of the group's).
    type: str
    #: The parameter of the chart's data verb it sets.
    param: str
    #: The part of a settings surface it sits in.
    section: str
    #: Where it may be set: on one chart, and for every chart of a group that has it.
    scope: tuple[str, ...]
    #: The recipes of chart it applies to.
    recipes: tuple[str, ...]
    #: Words a person might look for it by.
    search: tuple[str, ...]
    #: One sentence saying what it changes.
    help: str
    #: Whether it applies to this chart at all (beyond its recipe).
    applies: Callable[[Mapping[str, Any]], bool]

    def as_mapping(self) -> dict[str, Any]:
        return {"id": self.id, "label": self.label, "type": self.type, "param": self.param,
                "section": self.section, "scope": list(self.scope), "recipes": list(self.recipes),
                "search": list(self.search), "help": self.help}


def windowed(chart: Mapping[str, Any]) -> bool:
    """Whether a chart's author stated its windows: it is then a chart of means over them."""
    return any(k in chart for k in ("step_s", "starts", "window_s"))


def _refers(chart: Mapping[str, Any]) -> bool:
    """Whether a chart, or a panel of it, is read against a reference channel."""
    parts = [chart, *(chart.get("panels") or [])]
    return any(isinstance(p.get("relative"), Mapping) for p in parts) or bool(chart.get("follows") or chart.get("minus"))


DEFINITIONS: tuple[Definition, ...] = (
    Definition(
        id="window-length", label="Window length", type="duration", param=WINDOW_PARAM, section="axes",
        scope=("graph", "group"), recipes=("series",),
        search=("window", "mean", "means", "average", "interval", "bucket", "step", "minutes", "smoothing"),
        help="Each point is the mean of the readings in one window this long.",
        applies=windowed),
    Definition(
        id="summary-window", label="Summary window", type="duration", param=WINDOW_PARAM, section="compare",
        scope=("graph", "group"), recipes=("summary",),
        search=("window", "first", "last", "mean", "half hour", "interval", "minutes"),
        help="The first and the last window of the stretch, each this long, are what the table compares.",
        applies=lambda chart: True),
    Definition(
        id="windows-from", label="Windows start from", type="choice", param=START_PARAM, section="axes",
        scope=("graph", "group"), recipes=("series", "summary"),
        search=("start", "first reading", "clock", "aligned", "count", "origin"),
        help="Windows are counted from the day's first reading, or from the clock.",
        applies=windowed),
    Definition(
        id="time-shown-as", label="Time shown as", type="choice", param=TIME_PARAM, section="axes",
        scope=("graph", "group"), recipes=("series",),
        search=("hours", "elapsed", "clock", "time axis", "from start"),
        help="The time axis reads hours from where the chart counts, or the clock.",
        applies=windowed),
    Definition(
        id="reference", label="Reference", type="channel", param=REFERENCE_PARAM, section="compare",
        scope=("graph",), recipes=("series", "summary"),
        search=("reference", "minus", "against", "baseline", "relative", "compare", "follows"),
        help="The channel the others are read against.",
        applies=_refers),
)


def defined() -> list[dict[str, Any]]:
    """Every setting, as a page or chat lists them."""
    return [d.as_mapping() for d in DEFINITIONS]


def definition(setting_id: str) -> Definition | None:
    return next((d for d in DEFINITIONS if d.id == setting_id), None)


def applying(chart: Mapping[str, Any]) -> list[Definition]:
    """The settings one chart has, in the order a surface lists them."""
    recipe = str(chart.get("recipe") or "series")
    return [d for d in DEFINITIONS if recipe in d.recipes and d.applies(chart)]


def said(seconds: float) -> str:
    """A length of time as a person says it: 90 s, 10 min, 1 h, 1 h 30 min."""
    s = int(round(seconds))
    if s < 120 and s % 60:
        return f"{s} s"
    h, rest = divmod(s, 3600)
    m, r = divmod(rest, 60)
    parts = [f"{h} h" if h else "", f"{m} min" if m else "", f"{r} s" if r else ""]
    return " ".join(x for x in parts if x) or "0 s"


_LENGTH = re.compile(
    r"^\s*(?P<n>\d+(?:\.\d+)?)\s*[- ]?\s*(?P<u>s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours)\s*$", re.I)
_WORDS = {"half an hour": 1800, "half hour": 1800, "half-hour": 1800, "an hour": 3600, "one hour": 3600,
          "a minute": 60, "one minute": 60, "quarter hour": 900, "quarter of an hour": 900}


def seconds_of(raw: Any) -> int | None:
    """A length of time as written (``600``, ``"10 min"``, ``"half an hour"``) in whole seconds."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int | float):
        return int(raw) if raw == int(raw) and raw > 0 else None
    text = str(raw or "").strip().lower()
    if text in _WORDS:
        return _WORDS[text]
    if re.fullmatch(r"\d+", text):
        return int(text) or None
    m = _LENGTH.match(text)
    if not m:
        return None
    per = {"s": 1, "m": 60, "h": 3600}[m.group("u")[0]]
    got = float(m.group("n")) * per
    return int(got) if got == int(got) and got > 0 else None


def bounds(span_s: float) -> tuple[int, int]:
    """The shortest and longest window a stretch this long can be drawn in.

    Short enough that there are at least :data:`FEWEST_WINDOWS`; long enough that there are at
    most :data:`MOST_WINDOWS`, so no request draws a point per reading across a day.
    """
    lo = max(1, math.ceil(span_s / MOST_WINDOWS))
    hi = int(span_s // FEWEST_WINDOWS)
    # Said to the whole minute: "up to 3 h", not "up to 3 h 1 s".
    hi = hi - hi % 60 if hi >= 120 else hi
    return lo, max(lo, hi)


def steps(span_s: float, default: int) -> list[int]:
    """The window lengths offered as one press for a stretch, the author's own among them."""
    lo, hi = bounds(span_s)
    return sorted({s for s in (*STEPS, default) if lo <= s <= hi} | {default})


def window_refusal(asked: Any, span_s: float) -> str:
    """Why a window length was not applied, naming what the stretch takes; empty when it is fine."""
    lo, hi = bounds(span_s)
    got = seconds_of(asked)
    if got is None:
        return f"a window is a length of time, such as 10 min; it takes {said(lo)} to {said(hi)} here"
    if not lo <= got <= hi:
        few = "fewer than two windows" if got > hi else f"more than {MOST_WINDOWS} windows"
        return f"{said(got)} would be {few} of this stretch; it takes {said(lo)} to {said(hi)}"
    return ""


def _control(d: Definition, value: Any, **more: Any) -> dict[str, Any]:
    return {"id": d.id, "label": d.label, "bind": {"to": "param", "key": d.param}, "value": value,
            "setting": {"id": d.id, "section": d.section, "scope": list(d.scope), "default": value,
                        "search": list(d.search), "help": d.help}, **more}


def controls_for(chart: Mapping[str, Any], channels: Sequence[Mapping[str, str]] = (),
                 reference: str = "") -> list[dict[str, Any]]:
    """The settings of one chart as controls of its document, each opening on what its author wrote.

    ``channels`` are the group's own (``{"ref", "label"}``), what a reference may be chosen
    from; ``reference`` is the one the chart is read against as written.
    """
    out: list[dict[str, Any]] = []
    for d in applying(chart):
        if d.type == "duration":
            default = int(chart.get("window_s") or 1800) if d.id == "summary-window" else int(chart.get("step_s") or 60)
            lo, hi = bounds(DAY_S)
            ctl = _control(d, default, type="slider", min=lo, max=hi, step=1, unit="s")
            ctl["setting"]["steps"] = [{"value": s, "label": said(s)} for s in steps(DAY_S, default)]
            out.append(ctl)
        elif d.id == "windows-from":
            out.append(_control(d, FROM_FIRST if chart.get("starts") else FROM_CLOCK, type="segmented", options=[
                {"value": FROM_FIRST, "label": "First reading"}, {"value": FROM_CLOCK, "label": "Clock"}]))
        elif d.id == "time-shown-as":
            out.append(_control(d, AS_HOURS if chart.get("time_as") else AS_CLOCK, type="segmented", options=[
                {"value": AS_HOURS, "label": "Hours from start"}, {"value": AS_CLOCK, "label": "Clock"}]))
        elif d.type == "channel" and reference and channels:
            out.append(_control(d, reference, type="dropdown",
                                options=[{"value": c["ref"], "label": c["label"]} for c in channels]))
    return out


__all__ = [
    "AS_CLOCK", "AS_HOURS", "DEFINITIONS", "FROM_CLOCK", "FROM_FIRST", "REFERENCE_PARAM", "START_PARAM",
    "TIME_PARAM", "WINDOW_PARAM", "Definition", "applying", "bounds", "controls_for", "defined",
    "definition", "said", "seconds_of", "steps", "window_refusal", "windowed",
]
