# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Role groups: a product's chart template, filled by one site's map from roles to its channels.

A **template** names roles, never channels: "draw every channel that plays role X on a log
axis", "the total of role Y over the day". A product ships its templates in an extension's
``charts/templates/*.toml``; nothing here knows what any role means. A **site config** says
which of its channels play each role, where its gold is, its time zone, who sees the group
(``kind``, ``visibility``), and how old a day must be before it is shown. Registering the
config makes the pair a prebuilt group of the node (``prebuilt.PROVIDERS``).

**A day picker.** The group carries ``day_picker``, the day it opens on and the days that have
readings (``days``). Every chart's spec names the day in ``data.verb.params.day``; choosing
another day changes that one parameter in every chart, and each is read again from gold. A day
is the site's own calendar day, in its time zone, never the server's.

**The day it opens on.** A template (``[template.active_day]``) or a site
(``[role_group.active_day]``, which wins) may say what an active day is: ``role``, ``above`` (in
the unit the role is drawn in) and an optional ``for_at_least`` (``"30m"``, ``"2h"``, or seconds).
A day is active when a channel of that role reads above the threshold, for that long without a
break when a duration is given. Each of ``days`` then says ``active``, and the group opens on
``default_day``: the latest active day, or the latest day with readings when none is active or
no rule is stated. It is judged on the day list's own read of gold (ten-minute means), kept with
the list, so a peak shorter than a bucket may not count.

**A day the source holds only part of.** A day is the site's calendar day, as instants; a
source holds whatever stretches it was given (a gold export's windows are often UTC days, so a
site's evening is in the next window). Every read takes all of them. When the source can say
which stretches it holds (``coverage``) and they do not reach both ends of a day, that day's
entry says ``partial: true`` and ``covered: {from, to}`` (instants in the site's offset), and
each of its charts says so in a note: the readings stop there because the source does, which
is not the same as nothing having happened.

**The window a day opens on.** An active day also says its ``span``: from the first to the last
ten-minute bucket in which the rule holds (every stretch of the day, so two separate runs are
one span), widened by ``margin`` each side (a duration, by default one bucket, ``"0"`` for
none), rounded outward to five minutes and kept inside the day. The group says the shown day's
span as ``window`` (``{from, to}``, instants in the site's offset; ``None`` on an idle day, with
no rule, or for a range) and the whole day as ``extent``. A site that states only ``margin``
(``[role_group.active_day] margin = "30m"``) widens it and keeps the template's rule. It comes
from the same kept read as the day list: no other read is made.

**The divergence.** A chart with ``estimates`` that says ``divergence = true`` shades the area
between each estimate and its measurement (the spec's ``encoding.compare``), named in the
readout. Off unless said: on an idle day the fill is a solid block that reads as data.

**Short names.** A channel in the role map may state ``short`` (``{ref = "feed:channel",
label = "Inlet temperature 1", short = "Inlet 1"}``): what a narrow chart draws at the end of
its line. Absent, the renderer derives one no other series of the chart shares
(``chart_svg.short_names``), and on a chart too narrow even for that, a shorter form that is
still its own (``chart_svg.squeeze_names``): two labels are never cut to the same text. The
label is always the series' name in the readout, the tooltip and ``data-full``.

**Colours.** Every series of a chart takes its own colour, in the palette's series order
across the whole chart, an estimate included: it is dashed, and no longer the hue of what it
estimates. A chart that says ``pair_colour = true`` gives an estimate its measurement's colour
instead (the spec's ``encoding.pair_colour``). A channel keeps one colour on every chart of
the group where it can (:func:`colour_slots`), and keeps it when another series is hidden.

**A window's value range.** A chart asked with ``from`` and ``to`` inside a day (a zoomed or
played stretch, such as the group's ``window``) answers ``x_range`` and ``y_range`` for that
stretch, not the whole day's: idle hours do not flatten the axis.

**A placeholder.** A template that says ``unmapped = "placeholder"`` keeps the place of a chart
whose roles the site does not map (the default, ``"omit"``, leaves it out and names it in
``omitted``). The chart is in the group at its position with ``placeholder: true``, and is drawn
as an empty frame of its kind that says the chart's ``needs`` sentence, or which roles have no
source. A chart whose ``recipe`` is ``placeholder`` is one no recipe can draw yet: any kind, and
always a placeholder (or left out). A ``series`` chart whose ``estimates`` role is not mapped
draws the measurement and says "<the role>: no source mapped" under it.

**A chart's size.** A chart may state ``span`` (columns: an integer from 1, or ``"full"``) and
``rows`` (1 or 2); the group's entry carries them as written, for the page's grid.

**How a chart is asked for.** A chart may state ``asks`` (questions it answers, as a person says
them: ``asks = ["when was the loop running"]``) and ``keywords`` (words that name it and are in
none of its title, roles or labels: ``keywords = ["valves"]``). Neither is drawn. A chat answer
that a prebuilt chart already holds is found from them, with the chart's title, subtitle, roles
and channel labels, by :mod:`.prebuilt_match`, with no model asked. A product or a site teaches
its own phrasing here; nothing in the matcher knows any.

**A replay.** A chart with a time axis (``series``, ``state``) declares the same playback
control the every-kind group declares (:func:`.kinds_group.playback_control`): the page's play,
pause, speed, loop and slider move one parameter, and the chart is drawn up to that moment of
the chosen day on the whole day's axis. It opens on the last step, the whole day.

**A range of days.** The same verb takes ``from`` and ``to`` (ISO dates, or date-times, on the
site's clock) in place of ``day``: a date ``to`` includes that day. A time chart draws the whole
range in buckets wide enough to keep the point count bounded, a summary is computed over it and
its title says so, the delay is asked of the range's end, and the replay spans it. A range that
is exactly one of the site's days is that day, answered the same.

**Series on and off.** A ``series`` chart's verb takes ``hide`` and ``only``: lists of series
ids. A series' id is its channel's ``feed:channel`` (:func:`series_of`), and each says the role
it plays as ``set``, so a page can turn one series or a whole role's set off. A hidden series
is not read and not drawn, takes no label room and no share of ``y_range`` (the range is the
shown series', within the stretch asked for), and is still listed (``hidden_series``, and in
the drawn chart's readout with ``visible: false``). An id the chart does not have is said in a
note, never refused.

**Another series laid over a chart.** A ``series`` chart's verb takes ``add``: up to
:data:`MAX_ADDED` channels, each ``{ref = "feed:channel"}`` with an optional ``label``,
``unit``, ``scale`` and ``axis`` (``left``, ``right`` or ``auto``). Each is a channel of the
group's own site, read for the same stretch through the group's own source, so it is read
with exactly the authority the group's channels are: what that source will not serve is
refused. A channel in a unit the chart already draws joins that axis; in another unit it
takes a second axis on the right when the chart has exactly one unit so far, and is refused
otherwise (a third axis would be read as one of the other two). An added series says
``added: true`` and its id is ``add:feed:channel``; what was refused is answered in
``refused`` (``[{ref, reason}]``), each reason a sentence, and said in a note. A chart with
no time axis to lay a series over (a total, a peak, a median, bars read at one moment, a
state strip) refuses every one, with the sentence that says why.

**Means of the chart's own width, drawn against a reference.** A ``series`` chart may state
``step_s`` (the width of its means in seconds; a minute when unsaid) and ``relative``:
``"first"`` draws each series from its own first mean of the stretch, ``"previous"`` draws each
mean's change from the one before it, and ``{role = "..."}`` draws each series minus the same
moment's mean of the first channel playing that role. The differences are worked out here, so
the page, an answer and an export read the same numbers; the chart says which it drew in a
note, the value range is of what is drawn, and an uncertainty band is left off (a difference
of two readings does not have either one's band). A reference role the site does not map is
said, and the series are drawn as read.

**A run drawn as a study of it draws it.** A chart may state ``starts = "first_reading"``: its
windows are counted from the day's first reading, not from the clock, and its stretch is the
run's (a six-hour run in half hours is twelve windows, where the clock makes thirteen); a
zoomed stretch keeps those windows. ``time_as = "hours"`` labels its time axis in hours from
there (``elapsed_from`` in the answer); the instants are unchanged, so a zoom, a replay and an
event layer work as on any time axis. A ``series`` chart may state ``panels`` (each ``{id,
title}`` with its own ``roles``, ``estimates`` and ``relative``): several readings of the same
channels, one above another on one time axis (the document's ``layout``), each series saying
its ``panel``. ``repeat = {role = "..."}`` draws one chart for each channel the site maps to
that role, titled with the channel's label (:func:`charts_of`). ``follows = {role = "..."}``
draws, beside each series, what it would read had it only followed that role's channel: its
own first mean plus that channel's change since.

**What a chart's author wrote about its windows is where it opens, not all it can be.** A chart
that states its windows carries them as settings (:mod:`.settings`, as controls of its
document): how long a window is (``window_s``), where they are counted from
(``windows_from``: ``first_reading`` or ``clock``), what its time axis reads (``time_as``:
``hours`` or ``clock``) and the channel it is read against (``reference``, one of the group's
own). The chart's data verb takes each as a parameter; a value a setting cannot take is not
applied, and the chart says so beside what it does take.

**Only gold.** Every read goes through :mod:`.kinds_sources` (a gold export, a gold snapshot, a
data kit's snapshots, or a node's data door), none of which can be pointed at silver.

Recipes a template chart may name (``recipe``, default ``series``):

``series``        every channel of ``roles`` over the day (``estimates`` adds a modelled
                  counterpart, dashed and labelled); ``y`` names the value axis type.
``total``         the time integral of the first channel of ``roles`` over the day, in
                  unit-hours, gaps longer than ``max_gap_s`` left out; ``scale`` and ``unit``
                  state the drawn unit.
``peak``          the day's largest reading of that channel, and when.
``state``         that channel bucketed into named ``states`` (``below`` thresholds, lowest first).
``at_peak``       each channel of ``roles`` at the moment the first channel of role ``of`` peaked.
``summary``       a table, one row for each channel of ``roles``: the mean of its first window
                  and of its last (``window_s`` wide, half an hour unsaid), the change between
                  them, and with ``minus = {role = "..."}`` its mean over the stretch minus that
                  role's first channel's; ``columns`` names which, from ``first``, ``last``,
                  ``change``, ``minus``. Counted from the first reading (``starts``), the last
                  window is the last ``window_s`` up to the last reading.
``median_where``  the median over the day of the mean across ``roles``' channels, kept only
                  while role ``where.role`` is ``between`` two values, within ``hours`` of the
                  site's day, with an optional ``spread_below`` across the channels and
                  ``all_above`` floor; fewer than ``min_points`` such moments is "not on this day".
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
import threading
import tomllib
from collections import Counter
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .kinds_group import PLAY_ID, PLAY_PARAM, Chan, _chan, _hatches, playback_control, replay_cursor
from .kinds_sources import DoorSource, GoldSource, Reading, SourceError, bucket_extreme, open_source

#: The verb every chart of a role group names; :func:`resolve_data` answers it.
VERB = "charts.role_data"
#: Where a registered site config is kept, under the state directory.
CONFIG_DIR = ("charts", "roles")
#: Where a product extension keeps its templates, under the extension's own folder.
TEMPLATE_DIR = ("charts", "templates")
RECIPES = ("series", "total", "peak", "state", "at_peak", "median_where", "summary", "placeholder")
#: The recipe of a chart nothing can draw yet: it only ever keeps its place.
PLACEHOLDER = "placeholder"
#: What a template does with a chart whose roles the site does not map.
UNMAPPED = ("omit", "placeholder")
KINDS_OF = {"series": ("line", "step", "area"), "total": ("kpi",), "peak": ("kpi",), "state": ("state",),
            "at_peak": ("bar",), "median_where": ("kpi",), "summary": ("table",)}
#: Recipes drawn against the day's clock, whose charts carry the replay control: the chart is
#: redrawn up to the replay moment. The others are one figure for the whole day (a total, a peak,
#: a median, a reading at the peak) and have no value "at a moment", so they declare none.
REPLAYED = frozenset({"series", "state"})
#: How many equal steps a replay cuts the day into (every half hour of a 24 h day).
FRAMES = 48
#: The most points a series is read in; a wider span is read in wider buckets.
MAX_POINTS = 1440
#: The longest range one chart draws.
MAX_RANGE_DAYS = 92
#: The resolution the day list is counted at.
DAY_SCAN_STEP = 600
#: An active span is rounded outward to this many seconds.
SPAN_ROUND = 300
#: The most series a reader may lay over one chart.
MAX_ADDED = 6
_ONE_FIGURE = "This chart is one figure for the whole stretch: it has no time axis to lay another series over."
#: Why a chart that is not lines over time takes no added series, by recipe.
NO_OVERLAY = {
    "total": _ONE_FIGURE, "peak": _ONE_FIGURE, "median_where": _ONE_FIGURE,
    "at_peak": "This chart is bars read at one moment: it has no time axis to lay another series over.",
    "state": "This chart shows one channel's states as a strip: another series cannot be laid over it.",
    "summary": "This chart is a table of each channel's windows: it has no time axis to lay another series over.",
}
#: Where a chart's windows are counted from, when it says: the day's first reading.
STARTS = ("first_reading",)
#: What a chart's time axis is labelled in, when not the clock: hours from where it counts.
TIME_AS = ("hours",)
#: The columns of a ``summary``, in the order drawn when the chart names none.
SUMMARY_COLUMNS = ("first", "last", "change", "minus")
#: What a panel of a stacked chart may say of its own, over the chart's.
PANEL_KEYS = frozenset({"id", "title", "roles", "estimates", "relative"})
#: Where a chart as a reader set it carries the channel they chose to read it against.
REFERENCE_CHAN = "_reference"
#: Set on a chart its author counted from the first reading and a reader counts from the clock:
#: its stretch is still the run's, from the clock window that holds the first reading.
RUN_STRETCH = "_run_stretch"
#: What a chart as a reader set it says of itself, in place of its author's subtitle.
SAID = "_said"


class RoleGroupError(ValueError):
    """A template, a site config or a request the group cannot be built from, and why."""


_DURATION = re.compile(r"\s*(\d+(?:\.\d+)?)\s*(s|sec|m|min|h|d)?\s*", re.IGNORECASE)
_SECONDS = {"s": 1, "sec": 1, "m": 60, "min": 60, "h": 3600, "d": 86400}


def _active_rule(raw: Any, where: str, *, margin_only: bool = False) -> dict[str, Any] | None:
    """An ``active_day`` table checked: ``{role, above[, for_at_least][, margin]}``, or None when
    absent. With *margin_only* (a site's table) it may state ``margin`` alone."""
    if raw is None:
        return None
    out: dict[str, Any] = {}
    if isinstance(raw, Mapping) and raw.get("margin") is not None:
        text = raw["margin"]
        got = None if isinstance(text, bool) else _DURATION.fullmatch(str(text))
        if got is None:
            raise RoleGroupError(f"{where}: margin is a duration such as \"10m\" or \"1h\", or \"0\"")
        out["margin"] = text if isinstance(text, int | float) else str(text).strip()
        out["margin_s"] = float(got.group(1)) * _SECONDS[(got.group(2) or "s").lower()]
        if margin_only and set(raw) == {"margin"}:
            return out
    if not isinstance(raw, Mapping) or not raw.get("role"):
        raise RoleGroupError(f"{where}: role, the role whose reading says a day is active")
    above = raw.get("above")
    if isinstance(above, bool) or not isinstance(above, int | float):
        raise RoleGroupError(f"{where}: above, the number the role's reading passes on an active day")
    out = {"role": str(raw["role"]), "above": float(above), **out}
    if raw.get("for_at_least") is not None:
        text = raw["for_at_least"]
        got = None if isinstance(text, bool) else _DURATION.fullmatch(str(text))
        if got is None:
            raise RoleGroupError(f"{where}: for_at_least is a duration such as \"30m\" or \"2h\", or seconds")
        out["for_at_least"] = text if isinstance(text, int | float) else str(text).strip()
        out["for_at_least_s"] = float(got.group(1)) * _SECONDS[(got.group(2) or "s").lower()]
    return out


#: What a ``series`` chart may draw each series against (``relative``), besides a role.
RELATIVE = ("first", "previous")


def _relative(raw: Any, where: str, recipe: str = "series") -> str | dict[str, str]:
    """A chart's ``relative`` as stated: ``"first"``, ``"previous"`` or ``{role = "..."}``."""
    what = (f"{where}: relative is \"first\" (each series from its own first mean), \"previous\" (each "
            "mean from the one before it) or {role = \"...\"} (each series minus the channel playing that role)")
    if recipe != "series":
        raise RoleGroupError(f"{where}: relative is for a series chart; a {recipe} chart draws one figure")
    if isinstance(raw, str) and raw in RELATIVE:
        return raw
    if isinstance(raw, Mapping) and set(raw) == {"role"} and isinstance(raw["role"], str) and raw["role"].strip():
        return {"role": raw["role"].strip()}
    raise RoleGroupError(what)


def _role_named(raw: Any) -> str:
    """The role in ``{role = "..."}``, or nothing when that is not what was written."""
    if isinstance(raw, Mapping) and set(raw) == {"role"} and isinstance(raw["role"], str) and raw["role"].strip():
        return raw["role"].strip()
    return ""


def _stated(c: Mapping[str, Any], where: str, recipe: str) -> None:
    """What a chart says of a run it draws as a study of it does; each misstatement is refused in words."""
    if "starts" in c and c["starts"] not in STARTS:
        raise RoleGroupError(f"{where}: starts is \"first_reading\" (the chart's windows are counted from the "
                             "day's first reading, not from the clock)")
    if "time_as" in c and c["time_as"] not in TIME_AS:
        raise RoleGroupError(f"{where}: time_as is \"hours\" (the time axis is labelled in hours from where "
                             "the chart's windows count)")
    for key, what in (("repeat", "one chart is drawn for each channel playing that role"),
                      ("follows", "each series is drawn beside what it would read had it only followed that role"),
                      ("minus", "the mean of each channel minus that role's")):
        if key in c and not _role_named(c[key]):
            raise RoleGroupError(f"{where}: {key} is {{role = \"...\"}} ({what})")
    if "panels" in c:
        panels = c["panels"]
        ids = [str(p.get("id") or "") for p in panels if isinstance(p, Mapping)] if isinstance(panels, list) else []
        if recipe != "series" or not ids or len(ids) != len(panels) or not all(ids) or len(set(ids)) != len(ids):
            raise RoleGroupError(f"{where}: panels are for a series chart, each with its own id")
        for p in panels:
            if set(p) - PANEL_KEYS:
                raise RoleGroupError(f"{where}: panels: a panel states {', '.join(sorted(PANEL_KEYS))}; "
                                     f"not {', '.join(sorted(set(p) - PANEL_KEYS))}")
            if "relative" in p:
                _relative(p["relative"], f"{where}, panel {p['id']}", recipe)
    if "columns" in c:
        cols = c["columns"]
        if recipe != "summary" or not isinstance(cols, list) or not cols or set(cols) - set(SUMMARY_COLUMNS):
            raise RoleGroupError(f"{where}: columns are for a summary chart, from {', '.join(SUMMARY_COLUMNS)}")
    if "window_s" in c and (isinstance(c["window_s"], bool) or not isinstance(c["window_s"], int)
                            or c["window_s"] < 1):
        raise RoleGroupError(f"{where}: window_s is the width of a summary's windows, in whole seconds")


def _against(got: list[Reading], how: str | dict[str, str], ref: Mapping[int, float | None] | None) -> list[Reading]:
    """Readings drawn against their reference: a withheld or missing one stays a gap."""
    out: list[Reading] = []
    if how == "first":
        base = next((v for _, v, _ in got if v is not None), None)
        return [(t, None if v is None or base is None else v - base, q) for t, v, q in got]
    if how == "previous":
        before: float | None = None
        for t, v, q in got:
            out.append((t, None if v is None or before is None else v - before, q))
            before = v
        return out
    for t, v, q in got:
        r = (ref or {}).get(round(t))
        out.append((t, None if v is None or r is None else v - r, q))
    return out


def _now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# Templates: what a product ships.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Template:
    id: str
    name: str
    charts: tuple[dict[str, Any], ...]
    roles: dict[str, str] = field(default_factory=dict)
    day_picker: bool = True
    layout: str = "2"
    #: What becomes of a chart the site cannot fill: left out, or its place kept.
    unmapped: str = "omit"
    #: The role whose first channel decides which days have readings.
    day_role: str = ""
    #: What an active day is (``{role, above[, for_at_least]}``), when the template says.
    active_day: dict[str, Any] | None = None
    path: str = ""

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any], *, path: str = "") -> Template:
        head = raw.get("template") or {}
        tid = str(head.get("id") or "")
        if not tid:
            raise RoleGroupError(f"{path or 'template'}: [template] id is required")
        charts = [dict(c) for c in raw.get("chart") or []]
        if not charts:
            raise RoleGroupError(f"template {tid}: no [[chart]]")
        from axiom.extensions.builtins.scidisplay.unified_spec import registered_kinds

        seen: set[str] = set()
        for c in charts:
            cid, recipe = str(c.get("id") or ""), str(c.get("recipe") or "series")
            where = f"template {tid}, chart {cid or '?'}"
            if not cid or cid in seen:
                raise RoleGroupError(f"{where}: each chart has its own id")
            seen.add(cid)
            if recipe not in RECIPES:
                raise RoleGroupError(f"{where}: recipe is one of {', '.join(RECIPES)}")
            if recipe == PLACEHOLDER:
                if str(c.get("kind") or "") not in registered_kinds():
                    raise RoleGroupError(f"{where}: kind, the kind of chart whose place it keeps")
            else:
                kind = str(c.get("kind") or KINDS_OF[recipe][0])
                if kind not in registered_kinds() or kind not in KINDS_OF[recipe]:
                    raise RoleGroupError(f"{where}: a {recipe} chart is drawn as {' or '.join(KINDS_OF[recipe])}")
                if not c.get("roles"):
                    raise RoleGroupError(f"{where}: roles, the roles it draws")
            if "needs" in c and not (isinstance(c["needs"], str) and c["needs"].strip()):
                raise RoleGroupError(f"{where}: needs is a sentence saying what the chart waits for")
            span = c.get("span")
            if "span" in c and span != "full" and (isinstance(span, bool) or not isinstance(span, int) or span < 1):
                raise RoleGroupError(f"{where}: span is a whole number of columns from 1, or \"full\"")
            if "rows" in c and (isinstance(c["rows"], bool) or c["rows"] not in (1, 2)
                                or not isinstance(c["rows"], int)):
                raise RoleGroupError(f"{where}: rows is 1 or 2")
            if "pair_colour" in c and not isinstance(c["pair_colour"], bool):
                raise RoleGroupError(f"{where}: pair_colour is true or false (an estimate drawn in the "
                                     "colour of what it estimates, told apart by its dash)")
            if "divergence" in c and not isinstance(c["divergence"], bool):
                raise RoleGroupError(f"{where}: divergence is true or false (shade the area between an "
                                     "estimate and its measurement)")
            if "relative" in c:
                _relative(c["relative"], where, recipe)
            _stated(c, where, recipe)
            for key in ("asks", "keywords"):
                said = c.get(key, [])
                if not isinstance(said, list) or not all(isinstance(x, str) and x.strip() for x in said):
                    what = "questions this chart answers" if key == "asks" else "words that name this chart"
                    raise RoleGroupError(f"{where}: {key} is a list of {what}, each in words")
        unmapped = str(head.get("unmapped") or "omit")
        if unmapped not in UNMAPPED:
            raise RoleGroupError(f"template {tid}: unmapped is one of {', '.join(UNMAPPED)}")
        if all(str(c.get("recipe") or "") == PLACEHOLDER for c in charts):
            raise RoleGroupError(f"template {tid}: every chart is a placeholder; one must draw")
        day_role = str(head.get("day_role") or next(c for c in charts if c.get("roles"))["roles"][0])
        return cls(id=tid, name=str(head.get("name") or tid), charts=tuple(charts),
                   roles={str(k): str(v) for k, v in (head.get("roles") or {}).items()},
                   day_picker=bool(head.get("day_picker", True)), layout=str(head.get("layout") or "2"),
                   unmapped=unmapped,
                   day_role=day_role, active_day=_active_rule(head.get("active_day"),
                                                              f"template {tid}, active_day"), path=path)

    @classmethod
    def load(cls, path: str | Path) -> Template:
        p = Path(path).expanduser()
        try:
            raw = tomllib.loads(p.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise RoleGroupError(f"{p}: {exc}") from exc
        return cls.from_mapping(raw, path=str(p))


def template_dirs() -> list[Path]:
    """Every extension directory, in discovery order: where a product's templates are found."""
    from axiom.extensions.discovery import get_extension_dirs

    return list(get_extension_dirs())


def templates() -> dict[str, Path]:
    """Every template a product ships, by id (the first found wins, as for extensions)."""
    out: dict[str, Path] = {}
    for root in template_dirs():
        for path in sorted(Path(root).glob("*/" + "/".join(TEMPLATE_DIR) + "/*.toml")):
            try:
                tid = str((tomllib.loads(path.read_text(encoding="utf-8")).get("template") or {}).get("id") or "")
            except (OSError, tomllib.TOMLDecodeError):
                continue
            if tid and tid not in out:
                out[tid] = path
    return out


def find_template(ref: str, *, base: Path | None = None) -> Template:
    """A template by id (from the installed products) or by path."""
    p = Path(ref).expanduser()
    if not p.is_absolute() and base is not None:
        p = base / p
    if ref.endswith(".toml") and p.is_file():
        return Template.load(p)
    found = templates().get(ref)
    if found is None:
        raise RoleGroupError(f"no installed product ships a chart template {ref!r}")
    return Template.load(found)


# ---------------------------------------------------------------------------
# The site's config: roles to channels.
# ---------------------------------------------------------------------------


def site_event_layers(site: str, state_dir: Path | None, *, principal: Any = "", feeds: Sequence[str] = (),
                      channels: Sequence[str] = ()) -> dict[str, Any] | None:
    """The ``event_layers`` of a chart of ``site`` that belongs to no group (a chart in a chat
    answer), or None when no family applies to it.

    The group payload's shape, from the same function (``event_families.layers_payload``): the
    shown, active families of the node's registry whose scope matches the site and the chart's
    feeds and channels. On by default are the layers the site's own groups declare. A family
    whose events ``principal`` may not read is not offered (``timeline_events.readable``).
    """
    from . import event_families as ef
    from . import timeline_events as te

    if state_dir is None or not site:
        return None
    cfgs = [c for c in registered_all(Path(state_dir)) if c.site == site]
    declared = list({f.id: f for c in cfgs for f in c.event_families()}.values())
    try:
        registry = ef.load(Path(state_dir), declared=declared)
    except (ef.FamilyError, OSError, ValueError):
        return None
    out = ef.layers_payload(
        registry, site=site, group=None, cap=te.MAX_LAYERS, feeds=feeds, channels=channels,
        default=list(dict.fromkeys(fid for c in cfgs for fid in c.event_layers)),
        can_read=lambda family: te.readable(family, site, principal))
    return out if out["available"] else None


def _event_layers(raw: Mapping[str, Any], head: Mapping[str, Any],
                  site: str) -> tuple[tuple[str, ...], tuple[dict[str, Any], ...]]:
    """``[role_group] event_layers`` and the site's ``[[timeline_events.families]]``, checked."""
    from .event_families import FamilyError, parse_site_families
    from .timeline_events import CAP_REASON, MAX_LAYERS

    layers = head.get("event_layers") or []
    if not isinstance(layers, list) or not all(isinstance(x, str) and x.strip() for x in layers):
        raise RoleGroupError("role_group.event_layers: a list of event family ids, at most "
                             f"{MAX_LAYERS}")
    layers = list(dict.fromkeys(layers))
    if len(layers) > MAX_LAYERS:
        raise RoleGroupError(f"role_group.event_layers names {len(layers)}: {CAP_REASON}")
    try:
        declared = parse_site_families(raw, site=site)
    except FamilyError as exc:
        raise RoleGroupError(str(exc)) from None
    return tuple(layers), tuple(f.as_mapping() for f in declared)


@dataclass
class RoleGroupConfig:
    template: str
    site: str
    label: str
    roles: dict[str, list[Chan]]
    sources: dict[str, dict[str, Any]]
    timezone: str = "UTC"
    kind: str = "site"
    visibility: str = "shown"
    day: date | None = None
    delay_hours: float = 24.0
    days_back: int = 60
    #: The site's own rule for an active day; it wins over the template's.
    active_day: dict[str, Any] | None = None
    base: Path = field(default_factory=Path.cwd)
    #: The event families the group lays over its time charts by default, in order (at most
    #: :data:`.timeline_events.MAX_LAYERS`); ``[role_group] event_layers``.
    event_layers: tuple[str, ...] = ()
    #: The site's own event families, as declared beside the group (``[[timeline_events.families]]``).
    families: tuple[dict[str, Any], ...] = ()

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any], *, base: Path | None = None) -> RoleGroupConfig:
        head = raw.get("role_group") or {}
        site, template = str(head.get("site") or ""), str(head.get("template") or "")
        if not (site and template):
            raise RoleGroupError("role_group.site and role_group.template are required")
        sources = {str(k): dict(v) for k, v in (raw.get("sources") or {}).items()}
        if "day" not in sources:
            raise RoleGroupError("sources.day: where the site's gold is read from")
        tz = str(head.get("timezone") or "UTC")
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError):
            raise RoleGroupError(f"role_group.timezone: {tz!r} is not a time zone") from None
        roles = {str(r): [_chan(c, f"roles.{r}") for c in (chans if isinstance(chans, list) else [chans])]
                 for r, chans in (raw.get("roles") or {}).items()}
        try:
            day = date.fromisoformat(str(head["day"])) if head.get("day") else None
        except ValueError:
            raise RoleGroupError("role_group.day: YYYY-MM-DD") from None
        layers, families = _event_layers(raw, head, site)
        return cls(template=template, site=site, label=str(head.get("label") or site), roles=roles,
                   sources=sources, timezone=tz, kind=str(head.get("kind") or "site"),
                   visibility=str(head.get("visibility") or "shown"), day=day,
                   delay_hours=float(head.get("delay_hours", 24)), days_back=int(head.get("days_back", 60)),
                   active_day=_active_rule(head.get("active_day"), "role_group.active_day", margin_only=True),
                   base=base or Path.cwd(), event_layers=layers, families=families)

    @classmethod
    def load(cls, path: str | Path) -> RoleGroupConfig:
        p = Path(path).expanduser().resolve()
        try:
            raw = tomllib.loads(p.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise RoleGroupError(f"{p}: {exc}") from exc
        return cls.from_mapping(raw, base=p.parent)

    def as_mapping(self) -> dict[str, Any]:
        """The config with relative paths made absolute: what is registered."""

        def _abs(spec: Mapping[str, Any]) -> dict[str, Any]:
            out = dict(spec)
            for key in ("export", "snapshot", "kit"):
                if out.get(key):
                    p = Path(str(out[key])).expanduser()
                    out[key] = str(p if p.is_absolute() else (self.base / p).resolve())
            return out

        template = self.template
        if template.endswith(".toml") and not Path(template).is_absolute():
            template = str((self.base / template).resolve())
        head: dict[str, Any] = {"template": template, "site": self.site, "label": self.label,
                                "timezone": self.timezone, "kind": self.kind, "visibility": self.visibility,
                                "delay_hours": self.delay_hours, "days_back": self.days_back}
        if self.day:
            head["day"] = self.day.isoformat()
        if self.active_day:
            head["active_day"] = {k: v for k, v in self.active_day.items() if not k.endswith("_s")}
        if self.event_layers:
            head["event_layers"] = list(self.event_layers)
        roles = {r: [{k: v for k, v in c.__dict__.items() if v not in ("", None, 1.0) or k in ("ref", "label")}
                     for c in chans] for r, chans in self.roles.items()}
        out = {"role_group": head, "sources": {k: _abs(v) for k, v in self.sources.items()}, "roles": roles}
        if self.families:
            out["timeline_events"] = {"families": [dict(f) for f in self.families]}
        return out

    def event_families(self) -> list[Any]:
        """The site's own event families, as :class:`.event_families.EventFamily` records."""
        from .event_families import parse_site_families

        return parse_site_families({"timeline_events": {"families": list(self.families)}}, site=self.site)

    def digest(self) -> str:
        return hashlib.sha256(json.dumps(self.as_mapping(), sort_keys=True).encode()).hexdigest()[:12]

    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


def _config_path(state_dir: Path, site: str, template: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in f"{site}--{Path(template).stem}")
    return Path(state_dir).joinpath(*CONFIG_DIR, f"{safe}.json")


def register(cfg: RoleGroupConfig, state_dir: Path) -> Path:
    path = _config_path(state_dir, cfg.site, cfg.template)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg.as_mapping(), indent=2, sort_keys=True), encoding="utf-8")
    return path


def registered_all(state_dir: Path) -> list[RoleGroupConfig]:
    """Every role group registered here that the caller may read (:mod:`.site_bound`)."""
    from .site_bound import reads

    return [cfg for cfg in registered_on_node(state_dir) if reads(cfg.site)]


def registered_on_node(state_dir: Path) -> list[RoleGroupConfig]:
    """Every role group registered here, whoever asks: for a caller that keeps the answer.

    Something kept across requests (:func:`.prebuilt_match.index`) is built from this and asks
    :mod:`.site_bound` each time it is read, so one caller's scope is never the next caller's.
    Everything that answers a caller reads :func:`registered_all`.
    """
    root = Path(state_dir).joinpath(*CONFIG_DIR)
    out: list[RoleGroupConfig] = []
    for path in sorted(root.glob("*.json")) if root.is_dir() else []:
        try:
            out.append(RoleGroupConfig.from_mapping(json.loads(path.read_text(encoding="utf-8")), base=path.parent))
        except (OSError, ValueError):
            continue  # one unreadable registration does not hide the others
    return out


def registered(site: str, template: str, state_dir: Path) -> RoleGroupConfig | None:
    for cfg in registered_all(state_dir):
        if cfg.site == site and (cfg.template == template or Path(cfg.template).stem == template
                                 or _template_of(cfg).id == template):
            return cfg
    return None


# ---------------------------------------------------------------------------
# Days.
# ---------------------------------------------------------------------------


def day_window(day: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """The site's calendar day as an instant range (a short or long day across a clock change)."""
    return (datetime.combine(day, time(), tzinfo=tz).astimezone(UTC),
            datetime.combine(day + timedelta(days=1), time(), tzinfo=tz).astimezone(UTC))


def _old_enough(cfg: RoleGroupConfig, day: date, now: datetime) -> bool:
    return day_window(day, cfg.zone())[1] + timedelta(hours=cfg.delay_hours) <= now


def check_delay(cfg: RoleGroupConfig, day: date) -> None:
    if not _old_enough(cfg, day, _now()):
        raise RoleGroupError(f"{day.isoformat()} is not {cfg.delay_hours:g} h old yet; the group waits that long")


def _local(value: Any, tz: ZoneInfo, name: str, *, closes: bool = False) -> datetime:
    """``from`` or ``to`` as an instant: a date is the site's midnight (the next one, for a ``to``)."""
    text = str(value or "").strip()
    try:
        if len(text) == 10:
            d = date.fromisoformat(text)
            return datetime.combine(d + timedelta(days=1 if closes else 0), time(), tzinfo=tz).astimezone(UTC)
        m = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise RoleGroupError(f"{name}: a date (YYYY-MM-DD) or a date and time on the site's clock") from None
    return (m if m.tzinfo else m.replace(tzinfo=tz)).astimezone(UTC)


def range_words(start: datetime, end: datetime, tz: ZoneInfo) -> str:
    """A range as a reader says it: "23 to 30 Oct", "28 Oct to 3 Nov", with years when they differ."""
    a, b = start.astimezone(tz), end.astimezone(tz)

    def _day(d: date, *, month: bool = True, year: bool = False) -> str:
        return f"{d.day}" + (f" {d:%b}" if month else "") + (f" {d.year}" if year else "")

    if (a.hour, a.minute, a.second, b.hour, b.minute, b.second) != (0,) * 6:
        years = a.year != b.year
        return f"{_day(a.date(), year=years)} {a:%H:%M} to {_day(b.date(), year=years)} {b:%H:%M}"
    first, last = a.date(), b.date() - timedelta(days=1)
    if first == last:
        return _day(first)
    if first.year != last.year:
        return f"{_day(first, year=True)} to {_day(last, year=True)}"
    return f"{_day(first, month=first.month != last.month)} to {_day(last)}"


def window_of(cfg: RoleGroupConfig, params: Mapping[str, Any]) -> tuple[datetime, datetime, date | None]:
    """The stretch a chart's params ask for, and the day it is when it is exactly one of the site's.

    ``from`` and ``to`` together win over ``day``. The delay is asked of the stretch's end.
    """
    tz = cfg.zone()
    if params.get("from") or params.get("to"):
        if not (params.get("from") and params.get("to")):
            raise RoleGroupError("from and to are given together (or day alone)")
        start = _local(params["from"], tz, "from")
        end = _local(params["to"], tz, "to", closes=True)
        if end <= start:
            raise RoleGroupError("the range ends before it begins: from is earlier than to")
        if end - start > timedelta(days=MAX_RANGE_DAYS, hours=1):
            raise RoleGroupError(f"the range is longer than {MAX_RANGE_DAYS} days; choose a shorter one")
        day = start.astimezone(tz).date()
        if (start, end) == day_window(day, tz):
            check_delay(cfg, day)
            return start, end, day
        if end + timedelta(hours=cfg.delay_hours) > _now():
            raise RoleGroupError(f"the range's end ({end.astimezone(tz):%Y-%m-%d %H:%M}) is not "
                                 f"{cfg.delay_hours:g} h old yet; the group waits that long")
        return start, end, None
    try:
        day = date.fromisoformat(str(params.get("day") or ""))
    except ValueError:
        raise RoleGroupError("day: YYYY-MM-DD") from None
    check_delay(cfg, day)
    return (*day_window(day, tz), day)


def _step(chart: Mapping[str, Any], start: datetime, end: datetime) -> int:
    """The bucket a chart is read in: its own for a day, wider when the span would pass ``MAX_POINTS``."""
    from axiom.extensions.builtins.scidisplay.node_figure_source import choose_bucket

    base = int(chart.get("step_s") or 60)
    span = (end - start).total_seconds()
    # A day an hour long or short across a clock change is still read at the chart's own step.
    return base if span / base <= MAX_POINTS * 1.05 else max(base, choose_bucket(span, MAX_POINTS))


def _when(t: float, cfg: RoleGroupConfig, start: datetime, end: datetime) -> str:
    """A moment as the chart's stretch needs it said: the clock within a day, with its day past one."""
    local = datetime.fromtimestamp(t, UTC).astimezone(cfg.zone())
    return local.strftime("%H:%M" if end - start <= timedelta(hours=25) else "%d %b %H:%M")


_lock = threading.Lock()
_sources: dict[tuple[str, str], GoldSource] = {}
_days: dict[tuple[str, str], list[dict[str, Any]]] = {}
_templates: dict[str, Template] = {}
_runs: dict[tuple[str, str, str], tuple[float, float] | None] = {}


def clear_cache() -> None:
    with _lock:
        _sources.clear()
        _days.clear()
        _templates.clear()
        _slots.clear()
        _runs.clear()


def _template_of(cfg: RoleGroupConfig) -> Template:
    with _lock:
        got = _templates.get(cfg.template)
    if got is None:
        got = find_template(cfg.template, base=cfg.base)
        with _lock:
            _templates[cfg.template] = got
    return got


def _source(cfg: RoleGroupConfig) -> GoldSource:
    key = (cfg.digest(), "day")
    with _lock:
        got = _sources.get(key)
    if got is None:
        try:
            got = open_source(cfg.sources["day"], cfg.site, base=cfg.base)
        except SourceError as exc:
            raise RoleGroupError(str(exc)) from exc
        with _lock:
            _sources[key] = got
    return got


def active_rule(cfg: RoleGroupConfig, template: Template) -> dict[str, Any] | None:
    """The rule in force: the site's, or the template's (widened by a site that states only a margin)."""
    site, stated = cfg.active_day, template.active_day
    if site and "role" in site:
        return site
    return {**stated, **(site or {})} if stated else None


def _span(first: float, last: float, margin: float, day: date, tz: ZoneInfo) -> tuple[float, float]:
    """The first active bucket's start to the last one's end, widened, rounded outward, in the day."""
    lo, hi = (m.timestamp() for m in day_window(day, tz))
    a = math.floor((first - margin) / SPAN_ROUND) * SPAN_ROUND
    b = math.ceil((last + DAY_SCAN_STEP + margin) / SPAN_ROUND) * SPAN_ROUND
    return max(lo, a), min(hi, b)


def covered(cfg: RoleGroupConfig, start: datetime, end: datetime) -> dict[str, Any] | None:
    """What the source holds of ``[start, end)``, when it can say and it is not all of it.

    ``{"from", "to"}`` (instants in the site's offset, to the second) of the part it holds;
    ``{}`` when it holds none of it; None when it holds the whole stretch, or cannot say
    (a source with no ``coverage``).
    """
    from .kinds_sources import SEAM_S

    held = getattr(_source(cfg), "coverage", None)
    if held is None:
        return None
    lo, hi = start.timestamp(), end.timestamp()
    try:
        inside = [(max(a, lo), min(b, hi)) for a, b in held() if b > lo and a < hi]
    except (SourceError, OSError, ValueError):
        return None
    if not inside:
        return {}
    if len(inside) == 1 and inside[0][0] - lo <= SEAM_S and hi - inside[0][1] <= SEAM_S:
        return None
    return {"from": _iso(math.floor(inside[0][0]), cfg), "to": _iso(math.floor(inside[-1][1]), cfg)}


def available_days(cfg: RoleGroupConfig, template: Template) -> list[dict[str, Any]]:
    """The site's days with readings on the template's day role, oldest first, old enough to show.

    When the template or the site states an active day and the site maps that role, each day
    also says ``active``, and an active day its ``span``. One read of gold per channel answers
    all of it, and is kept for the hour. A day is the SITE's day whatever stretches the source
    is kept in; one the source holds only part of says ``partial`` and ``covered``
    (:func:`covered`).
    """
    now = _now()
    key = (cfg.digest(), now.strftime("%Y-%m-%dT%H"))
    with _lock:
        if key in _days:
            return _days[key]
    chans = cfg.roles.get(template.day_role) or []
    out: list[dict[str, Any]] = []
    if chans:
        tz = cfg.zone()
        today = now.astimezone(tz).date()
        start = day_window(today - timedelta(days=cfg.days_back), tz)[0]
        end = day_window(today, tz)[1]
        scans: dict[str, list[Reading]] = {}

        def _scan(ch: Chan) -> list[Reading]:
            if ch.ref not in scans:
                scans[ch.ref] = _source(cfg).read(ch.feed, ch.channel, start, end, DAY_SCAN_STEP)
            return scans[ch.ref]

        def _day(t: float) -> date:
            return datetime.fromtimestamp(t, UTC).astimezone(tz).date()

        rule = active_rule(cfg, template)
        judged = cfg.roles.get(rule["role"]) or [] if rule else []
        try:
            counts = Counter(_day(t) for t, v, _ in _scan(chans[0]) if v is not None)
            # The longest unbroken stretch above the threshold, per day, over the role's channels.
            longest: dict[date, float] = {}
            held: dict[date, tuple[float, float]] = {}  # the first and the last bucket it holds in
            for ch in judged:
                run, last, on = 0.0, None, None
                for t, v, _ in _scan(ch):
                    # As a chart draws it: a no-reading value is withheld, and the scale applied.
                    if v is not None and ch.valid_above is not None and v <= ch.valid_above:
                        v = None
                    d = _day(t)
                    joined = last is not None and d == on and t - last <= DAY_SCAN_STEP * 1.5
                    if v is not None and v * ch.scale > rule["above"]:
                        run = run + DAY_SCAN_STEP if joined and run else DAY_SCAN_STEP
                        longest[d] = max(longest.get(d, 0.0), run)
                        held[d] = (min(held[d][0], t), max(held[d][1], t)) if d in held else (t, t)
                    else:
                        run = 0.0
                    last, on = t, d
        except (SourceError, OSError, ValueError) as exc:
            raise RoleGroupError(f"the days with readings cannot be listed: {exc}") from exc
        need = max(float(rule.get("for_at_least_s") or 0.0), DAY_SCAN_STEP) if rule else 0.0
        margin = float(rule.get("margin_s", DAY_SCAN_STEP)) if rule else 0.0
        for d, n in sorted(counts.items()):
            if not _old_enough(cfg, d, now):
                continue
            row: dict[str, Any] = {"date": d.isoformat(), "rows": n}
            if judged:
                row["active"] = longest.get(d, 0.0) >= need
                if row["active"]:
                    a, b = _span(*held[d], margin, d, tz)
                    row["span"] = {"from": _iso(a, cfg), "to": _iso(b, cfg)}
            part = covered(cfg, *day_window(d, tz))
            if part:
                row["partial"], row["covered"] = True, part
            out.append(row)
    with _lock:
        _days[key] = out
    return out


def default_day(days: list[dict[str, Any]]) -> date | None:
    """The day a group opens on: the latest whole active one.

    A day the source holds only part of (``partial``) is taken only when no whole day
    qualifies: the latest whole active day, else the latest active day held from its start,
    else the latest whole day with readings, else the latest held from its start. A day held
    only from part-way through (its evening, when the source's stretches begin there) is
    never the choice while any other day is listed.
    """
    if not days:
        return None

    def from_its_start(d: Mapping[str, Any]) -> bool:
        return not d.get("partial") or str((d.get("covered") or {}).get("from") or "")[11:19] == "00:00:00"

    for wanted in (lambda d: d.get("active") and not d.get("partial"),
                   lambda d: d.get("active") and from_its_start(d),
                   lambda d: not d.get("partial"),
                   from_its_start):
        found = next((d for d in reversed(days) if wanted(d)), None)
        if found is not None:
            return date.fromisoformat(found["date"])
    return date.fromisoformat(days[-1]["date"])


# ---------------------------------------------------------------------------
# The group.
# ---------------------------------------------------------------------------


def _mapped(cfg: RoleGroupConfig, chart: Mapping[str, Any]) -> bool:
    needed = list(chart.get("roles") or []) + ([chart["of"]] if chart.get("of") else [])
    if isinstance(chart.get("where"), Mapping):
        needed.append(chart["where"].get("role"))
    return all(cfg.roles.get(str(r)) for r in needed)


def _fills(cfg: RoleGroupConfig, chart: Mapping[str, Any]) -> bool:
    """Whether the chart is drawn from the site's readings (and is not only a place kept)."""
    return str(chart.get("recipe") or "series") != PLACEHOLDER and _mapped(cfg, chart)


def _waits_for(cfg: RoleGroupConfig, template: Template, chart: Mapping[str, Any]) -> str:
    """What a placeholder says: the chart's own sentence, or the roles that have no source."""
    if chart.get("needs"):
        return str(chart["needs"]).strip()
    needed = [*(chart.get("roles") or []), *([chart["of"]] if chart.get("of") else []),
              *([chart["where"].get("role")] if isinstance(chart.get("where"), Mapping) else [])]
    lacking = list(dict.fromkeys(str(r) for r in needed if r and not cfg.roles.get(str(r))))
    if not lacking:
        return "Nothing draws this chart yet"
    return "No source is mapped for: " + ", ".join(template.roles.get(r) or r for r in lacking)


def charts_of(cfg: RoleGroupConfig) -> list[dict[str, Any]]:
    """The template's charts as this site draws them: a chart that says ``repeat`` is one chart
    for each channel the site maps to that role, titled with the channel's label."""
    out: list[dict[str, Any]] = []
    for chart in _template_of(cfg).charts:
        role = _role_named(chart.get("repeat"))
        chans = cfg.roles.get(role) or [] if role else []
        if not chans:
            out.append(chart)  # not repeated, or nothing mapped to repeat over: omitted or a placeholder
            continue
        for ch in chans:
            ref = f"{ch.feed}:{ch.channel}"
            one = {k: v for k, v in chart.items() if k != "repeat"}
            one.update(id=f"{chart['id']}-{re.sub(r'[^a-z0-9]+', '-', ref.lower()).strip('-')}", title=ch.label,
                       only={role: ref})
            out.append(one)
    return out


def _run(cfg: RoleGroupConfig, chart: Mapping[str, Any], start: datetime) -> tuple[float, float] | None:
    """The first and last reading of the site's day that holds ``start``: the chart's first
    channel's, or the next one's when that channel has no readings that day."""
    run = None
    for one in series_of(cfg, chart):
        run = _run_of(cfg, one["chan"], start)
        if run is not None:
            break
    return run


def _run_of(cfg: RoleGroupConfig, ch: Chan, start: datetime) -> tuple[float, float] | None:
    """One channel's first and last reading of the site's day that holds ``start``."""
    day = start.astimezone(cfg.zone()).date()
    key = (cfg.digest(), f"{ch.feed}:{ch.channel}", day.isoformat())
    with _lock:
        if key in _runs:
            return _runs[key]
    a, b = day_window(day, cfg.zone())
    src = _source(cfg)
    # Each reading where the source hands them back; a source of means only is asked second by second.
    fine = 1 if isinstance(src, DoorSource) else 0

    def held(lo: datetime, hi: datetime, step: int) -> list[float]:
        try:
            return [t for t, v, _ in src.read(ch.feed, ch.channel, lo, hi, step) if v is not None]
        except (SourceError, OSError) as exc:
            raise RoleGroupError(str(exc)) from exc

    # The day by the minute says which minutes hold the first and the last reading; only those
    # two are then read finely, so a day of readings is never asked for one by one.
    rough = held(a, b, 60)
    run = None
    if rough:
        lo, hi = datetime.fromtimestamp(min(rough), UTC), datetime.fromtimestamp(max(rough), UTC)
        minute = timedelta(seconds=60)
        first, last = held(lo, lo + minute, fine), held(hi, hi + minute, fine)
        run = (min(first or rough), max(last or rough))
    with _lock:
        _runs[key] = run
    return run


def _stretch(cfg: RoleGroupConfig, chart: Mapping[str, Any], start: datetime, end: datetime,
             step: int) -> tuple[datetime, datetime, float | None]:
    """The stretch a chart's windows are read over, and where they count from.

    As asked, by the clock, unless the chart says ``starts = "first_reading"``: then windows are
    counted from the day's first reading, the stretch begins on the window that holds its start,
    and it ends with the day's last reading.
    """
    run = _run(cfg, chart, start) if chart.get("starts") or chart.get(RUN_STRETCH) else None
    if run is None:
        return start, end, None
    first, last = run
    if not chart.get("starts"):
        # Counted from the clock by the reader's choice: the same run, from the clock window
        # that holds its first reading, so the picture does not open out to the whole day.
        a = max(start.timestamp(), first - first % step)
        b = min(end.timestamp(), last + 0.001)
        return (datetime.fromtimestamp(a, UTC), datetime.fromtimestamp(b, UTC), None) if b > a else (start, end, None)
    a = first + max(0.0, (start.timestamp() - first) // step) * step
    b = min(end.timestamp(), last + 0.001)
    if b <= a:
        return start, end, None
    return datetime.fromtimestamp(a, UTC), datetime.fromtimestamp(b, UTC), first


def _counted_from(cfg: RoleGroupConfig, first: float) -> str:
    # On the clock the chart's axis is on, so the note and the axis name one moment the same way.
    utc = _clock.get() == "utc"
    at = datetime.fromtimestamp(first, UTC) if utc else datetime.fromtimestamp(first, UTC).astimezone(cfg.zone())
    return f"Windows are counted from the day's first reading, {at.strftime('%H:%M:%S')}{' UTC' if utc else ''}"


def _reference_roles(chart: Mapping[str, Any]) -> list[str]:
    """The roles a chart, or a panel of it, is read against, as its author wrote them."""
    parts = [chart, *(chart.get("panels") or [])]
    named = [str(p["relative"]["role"]) for p in parts if isinstance(p.get("relative"), Mapping)]
    return [r for r in (*named, _role_named(chart.get("follows")), _role_named(chart.get("minus"))) if r]


def _against_chan(cfg: RoleGroupConfig, chart: Mapping[str, Any], role: str) -> Chan | None:
    """The channel a chart is read against: the one a reader chose, else the role's first."""
    chosen = chart.get(REFERENCE_CHAN)
    if chosen is not None:
        return chosen
    return (cfg.roles.get(role) or [None])[0]


def _channels(cfg: RoleGroupConfig) -> list[Chan]:
    """Every channel the site maps to a role of the group, once, in the order written."""
    seen: dict[str, Chan] = {}
    for chans in cfg.roles.values():
        for ch in chans:
            seen.setdefault(f"{ch.feed}:{ch.channel}", ch)
    return list(seen.values())


def _settings_defined() -> list[dict[str, Any]]:
    from . import settings as st

    return st.defined()


def settings_of(cfg: RoleGroupConfig, chart: Mapping[str, Any]) -> list[dict[str, Any]]:
    """A chart's settings as controls of its document (:mod:`.settings`), opening on its author's values."""
    from . import settings as st

    written = next((ch for ch in (_against_chan(cfg, {}, r) for r in _reference_roles(chart)) if ch is not None), None)
    return st.controls_for(
        chart, [{"ref": f"{ch.feed}:{ch.channel}", "label": ch.label} for ch in _channels(cfg)],
        f"{written.feed}:{written.channel}" if written is not None else "")


def _as_set(cfg: RoleGroupConfig, chart: Mapping[str, Any], params: Mapping[str, Any],
            start: datetime, end: datetime) -> tuple[Mapping[str, Any], list[str]]:
    """The chart as a reader set it, and what to say: each setting applied over its author's value.

    A value a setting cannot take is not applied; the note names the setting, the value, and
    what it takes, and the chart is drawn as its author wrote it.
    """
    from . import settings as st

    has = {d.id: d for d in st.applying(chart)}
    out, notes = dict(chart), []
    recipe = str(chart.get("recipe") or "series")

    asked = params.get(st.START_PARAM)
    if asked is not None and "windows-from" in has:
        wrote = st.FROM_FIRST if chart.get("starts") else st.FROM_CLOCK
        if asked not in (st.FROM_FIRST, st.FROM_CLOCK):
            notes.append(f"Windows start from not applied: {asked!r} is not one of {st.FROM_FIRST}, {st.FROM_CLOCK}")
        elif asked != wrote:
            if asked == st.FROM_FIRST:
                out["starts"] = STARTS[0]
            else:
                out.pop("starts", None)
                out[RUN_STRETCH] = True
                notes.append("Windows are counted from the clock (this chart opens counted from the day's first reading)")

    asked = params.get(st.TIME_PARAM)
    if asked is not None and "time-shown-as" in has:
        if asked not in (st.AS_HOURS, st.AS_CLOCK):
            notes.append(f"Time shown as not applied: {asked!r} is not one of {st.AS_HOURS}, {st.AS_CLOCK}")
        elif asked == st.AS_HOURS:
            out["time_as"] = TIME_AS[0]
        else:
            out.pop("time_as", None)

    asked = params.get(st.REFERENCE_PARAM)
    if asked is not None and "reference" in has:
        every = _channels(cfg)
        chosen = next((ch for ch in every if str(asked) in (f"{ch.feed}:{ch.channel}", ch.label)), None) or next(
            (ch for ch in every if str(asked).strip().lower() == ch.label.lower()), None)
        if chosen is None:
            notes.append(f"Reference not applied: {asked!r} is not a channel of this group "
                         f"({', '.join(ch.label for ch in every[:12])})")
        else:
            out[REFERENCE_CHAN] = chosen

    asked = params.get(st.WINDOW_PARAM)
    key, name = ("window_s", "Summary window") if recipe == "summary" else ("step_s", "Window length")
    if asked is not None and (set(has) & {"window-length", "summary-window"}):
        wrote = int(chart.get(key) or (1800 if recipe == "summary" else 60))
        run = _run(cfg, out, start) if out.get("starts") else None
        a, b = (max(start.timestamp(), run[0]), min(end.timestamp(), run[1])) if run else (start.timestamp(), end.timestamp())
        why = st.window_refusal(asked, max(1.0, b - a))
        if why:
            notes.append(f"{name} not applied: {why}. Drawn at {st.said(wrote)}")
        else:
            got = st.seconds_of(asked)
            out[key] = got
            if got != wrote:
                kind = "Windows" if recipe == "summary" else "Means"
                notes.append(f"{kind} of {st.said(got)} (this chart opens on {st.said(wrote)})")
                # Its author's subtitle spoke of its author's window.
                out[SAID] = f"{kind} of {st.said(got)} (opens on {st.said(wrote)})"
    return out, notes


def _spec(cfg: RoleGroupConfig, template: Template, chart: Mapping[str, Any], order: int, day: date,
          group_name: str) -> dict[str, Any]:
    from axiom.extensions.builtins.scidisplay.unified_spec import SCHEMA_VERSION

    recipe = str(chart.get("recipe") or "series")
    kind = str(chart.get("kind") or KINDS_OF[recipe][0])
    doc: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "id": f"role-{template.id}-{cfg.site}-{chart['id']}".lower(),
        "kind": kind,
        "title": str(chart.get("title") or chart["id"]),
        "data": {"verb": {"name": VERB, "params": {"site": cfg.site, "template": template.id,
                                                    "chart": str(chart["id"]), "day": day.isoformat()}}},
    }
    sub = str(chart.get("subtitle") or "")
    if recipe == "state":
        # The band names each state with its word and glyph (scidisplay's state kind).
        doc["encoding"] = {"states": [str(s["name"]) for s in chart.get("states") or []]}
    if chart.get("divergence"):
        # The area between an estimate and its measurement, shaded: only where the template asks.
        doc["encoding"] = {**(doc.get("encoding") or {}), "compare": True}
    if chart.get("pair_colour"):
        doc["encoding"] = {**(doc.get("encoding") or {}), "pair_colour": True}
    if sub:
        doc["subtitle"] = sub
    if chart.get("y"):
        doc["axes"] = {"y": {"type": str(chart["y"])}}
    if chart.get("panels"):
        # Several readings of the same channels, one above another on one time axis.
        doc["layout"] = {"panels": [{"id": str(p["id"]), "title": str(p.get("title") or p["id"])}
                                    for p in chart["panels"]], "columns": 1, "share_x": True}
    if recipe in REPLAYED and _fills(cfg, chart):
        # The day picker names the day, so the control does not: choosing another day changes one
        # parameter and leaves this label true. Its readout is the site's clock, as the axis is.
        doc["controls"] = [playback_control("Replay the day", FRAMES)]
    if _fills(cfg, chart):
        # What a reader may set on this chart, each opening on what its author wrote.
        doc["controls"] = [*(doc.get("controls") or []), *settings_of(cfg, chart)] or None
        if doc["controls"] is None:
            del doc["controls"]
    estimates = bool(chart.get("estimates"))
    try:
        origin = _source(cfg).lineage()
    except RoleGroupError as exc:
        origin = f"unavailable: {exc}"
    doc["catalog"] = {"group": group_name, "order": order, "origin": origin, "verb": VERB,
                      "provenance": "hybrid" if estimates else "measured",
                      "roles": [str(r) for r in [*(chart.get("roles") or []), *(chart.get("estimates") or [])]]}
    return doc


def outline(cfg: RoleGroupConfig) -> dict[str, Any]:
    """What registering ``cfg`` offers, from the template and the role map alone.

    Nothing is read from the site's gold and no secret store is asked: the template is found and
    checked, each chart is kept or left out by the roles the site maps, and the source is checked
    only for being one the node knows how to open. The days with readings are read when the page
    asks (:func:`build_group`), by the node that serves it.
    """
    template = _template_of(cfg)
    _source(cfg)
    charts = [str(c["id"]) for c in charts_of(cfg) if _fills(cfg, c)]
    if not charts:
        raise RoleGroupError(f"{cfg.site} maps none of the roles template {template.id} draws")
    rest = [str(c["id"]) for c in charts_of(cfg) if not _fills(cfg, c)]
    kept = template.unmapped == PLACEHOLDER
    return {"site": cfg.site, "group": f"{template.name} · {cfg.label}", "id": f"{template.id}-{cfg.site}",
            "charts": charts, "omitted": [] if kept else rest, **({"placeholders": rest} if kept and rest else {}),
            "kind": cfg.kind, "visibility": cfg.visibility}


def configs_in(folder: str | Path) -> tuple[list[Path], list[Path]]:
    """The role-group configs in a folder, and the TOML files there that are something else."""
    root = Path(folder).expanduser()
    if not root.is_dir():
        raise RoleGroupError(f"{root} is not a directory")
    ours, others = [], []
    for path in sorted(root.glob("*.toml")):
        try:
            is_ours = "role_group" in tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            is_ours = True  # unreadable is said as a failure of that file, not passed over
        (ours if is_ours else others).append(path)
    return ours, others


def event_layers(cfg: RoleGroupConfig, state_dir: Path | None = None) -> dict[str, Any]:
    """The group's ``event_layers``: at most two families by default, and the ones a person may add.

    Lists the shown, active families whose scope matches the group's site, from the node's registry
    (extension families, and the site families kept in ``state_dir``) and the families the config
    itself declares. A default that is retired, hidden or unknown is no longer a default. A registry
    that cannot be read leaves the layers empty and the group as it was.
    """
    from . import event_families as ef
    from .timeline_events import MAX_LAYERS

    gid = f"{_template_of(cfg).id}-{cfg.site}"
    try:
        registry = ef.load(state_dir, declared=cfg.event_families())
        return ef.layers_payload(registry, site=cfg.site, group=gid, default=cfg.event_layers, cap=MAX_LAYERS)
    except (ef.FamilyError, OSError, ValueError) as exc:
        import logging

        logging.getLogger("axi.charts.roles").warning("event layers for %s not offered: %s", gid, exc)
        return {"max": MAX_LAYERS, "default": [], "available": []}


def build_group(cfg: RoleGroupConfig, *, day: date | None = None, start: str | None = None,
                end: str | None = None, state_dir: Path | None = None) -> dict[str, Any]:
    """The prebuilt group: one graph per template chart the site maps, a day picker, and the days.

    ``start`` and ``end`` build it for a range instead: every chart's params carry them as
    ``from`` and ``to``, as a page writes them when a reader chooses a range.
    """
    template = _template_of(cfg)
    if start or end:
        window_of(cfg, {"from": start, "to": end})
    days = available_days(cfg, template) if template.day_picker else []
    opens = cfg.day or default_day(days)
    if opens is None:
        tz = cfg.zone()
        opens = _now().astimezone(tz).date() - timedelta(days=1 + int(cfg.delay_hours // 24))
    if day is None:
        day = opens
    name = f"{template.name} · {cfg.label}"
    graphs, omitted = [], []
    for order, chart in enumerate(charts_of(cfg)):
        fills = _fills(cfg, chart)
        if not fills and template.unmapped != PLACEHOLDER:
            omitted.append({"chart": str(chart["id"]), "roles": [str(r) for r in chart.get("roles") or []]})
            continue
        spec = _spec(cfg, template, chart, order, day, name)
        if start or end:
            spec["data"]["verb"]["params"].update({"from": start, "to": end})
        graphs.append({"id": f"g{len(graphs) + 1}", "site": cfg.site, "feeds": [], "series": [spec["id"]],
                       "name": spec["title"], "kind": spec["kind"], "spec": spec, "drawer": False,
                       **({} if fills else {"placeholder": True}),
                       **{k: chart[k] for k in ("span", "rows") if k in chart}})
    if not any("placeholder" not in g for g in graphs):
        raise RoleGroupError(f"{cfg.site} maps none of the roles template {template.id} draws")
    # The window the day opens on: its active span, from the day list. A range has none.
    ranged = bool(start or end)
    window = None if ranged else next((d.get("span") for d in days if d["date"] == day.isoformat()), None)
    lo, hi = window_of(cfg, {"from": start, "to": end})[:2] if ranged else day_window(day, cfg.zone())
    return {"id": f"{template.id}-{cfg.site}", "name": name, "graphs": graphs, "layout": template.layout,
            "syncDates": False, "syncRun": False, "last": "", "window": window, "expanded": None,
            "extent": {"from": _iso(lo.timestamp(), cfg), "to": _iso(hi.timestamp(), cfg)},
            "day_picker": template.day_picker, "day": day.isoformat(), "default_day": opens.isoformat(),
            "days": days,
            # The newest day this group holds readings for, so a page can say how fresh it is
            # before anybody looks for today and finds nothing.
            **({"latest_day": days[-1]["date"]} if days else {}),
            **({"from": start, "to": end} if start or end else {}),
            "kind": cfg.kind, "visibility": cfg.visibility, "omitted": omitted,
            "event_layers": event_layers(cfg, state_dir),
            # Every setting a chart may carry, defined once: what a settings surface lists and searches.
            "settings": _settings_defined()}


def provider(state_dir: Path) -> list[dict[str, Any]]:
    """Every registered role group: a provider of prebuilt groups (``prebuilt.PROVIDERS``)."""
    import logging

    out = []
    for cfg in registered_all(state_dir):
        try:
            out.append(build_group(cfg, state_dir=state_dir))
        except RoleGroupError as exc:
            logging.getLogger("axi.charts.roles").warning("role group %s for %s not offered: %s",
                                                          cfg.template, cfg.site, exc)
    return out


# ---------------------------------------------------------------------------
# Answering a chart's data at draw time.
# ---------------------------------------------------------------------------


#: The clocks a time axis can read: the site's own (the default), or UTC.
CLOCKS = ("site", "utc")
_clock: ContextVar[str] = ContextVar("role_group_clock", default=CLOCKS[0])


def clock_of(raw: Any) -> str:
    """``raw`` as a clock; absent is the site's."""
    if raw in (None, ""):
        return CLOCKS[0]
    said = str(raw).strip().lower()
    if said not in CLOCKS:
        raise RoleGroupError(f"clock: one of {', '.join(CLOCKS)}; not {raw!r}")
    return said


def _iso(t: float, cfg: RoleGroupConfig) -> str:
    """An instant in the site's own offset, so a time axis reads the site's clock; in UTC when
    the reader asked for that clock (``clock = "utc"``)."""
    at = datetime.fromtimestamp(t, UTC)
    return (at if _clock.get() == "utc" else at.astimezone(cfg.zone())).isoformat()


def _read(cfg: RoleGroupConfig, ch: Chan, start: datetime, end: datetime, step: int) -> list[Reading]:
    try:
        got = _source(cfg).read(ch.feed, ch.channel, start, end, step)
    except (SourceError, OSError) as exc:
        raise RoleGroupError(str(exc)) from exc
    if ch.valid_above is not None:
        got = [(t, None, "bad") if v is not None and v <= ch.valid_above else (t, v, q) for t, v, q in got]
    if ch.scale != 1.0:
        got = [(t, None if v is None else v * ch.scale, q) for t, v, q in got]
    return got


def _read_every(cfg: RoleGroupConfig, ch: Chan, start: datetime, end: datetime, step: int) -> dict[float, float] | None:
    """Per point, the mean of every reading in it, whatever its verdict: what Raw draws where the
    source withheld a reading marked bad. None from a source that answers means only (a node's
    door), or that cannot hand its readings back."""
    src = _source(cfg)
    if isinstance(src, DoorSource) or step <= 0:
        return None
    try:
        raw = src.read(ch.feed, ch.channel, start, end, 0)
    except (SourceError, OSError):
        return None
    a = start.timestamp()
    sums: dict[float, list[float]] = {}
    for t, v, _ in raw:
        if v is None or (isinstance(v, float) and math.isnan(v)):
            continue
        s = sums.setdefault(a + int((t - a) // step) * step, [0.0, 0.0])
        s[0] += float(v)
        s[1] += 1
    return {t: total / n * ch.scale for t, (total, n) in sums.items()}


def _read_extreme(cfg: RoleGroupConfig, ch: Chan, start: datetime, end: datetime, step: int,
                  fn: str) -> tuple[list[Reading], int]:
    """Each ``step``'s ``max`` or ``min`` over the readings, and how many marked bad were left out.

    A chart is drawn from bucket means, and the highest mean is not the highest reading: a
    short excursion is flattened and its time is the bucket's. Through a node's door a mean
    also averages a ``bad`` reading in. So a peak, a lowest value and "at the peak" are read
    here: the door's own extremum (which leaves bad readings out), or, from a source that
    holds every reading, the readings themselves.
    """
    src = _source(cfg)
    try:
        if isinstance(src, DoorSource):
            got = src.read(ch.feed, ch.channel, start, end, step, fn=fn)
            left = sum(1 for _, _, q in got if q == "bad")
            got = [(t, None if q == "bad" else v, q) for t, v, q in got]
        else:
            raw = src.read(ch.feed, ch.channel, start, end, 0)
            if ch.valid_above is not None:
                raw = [(t, v, "bad") if v is not None and v <= ch.valid_above else (t, v, q)
                       for t, v, q in raw]
            got, left = bucket_extreme(raw, start.timestamp(), end.timestamp(), step, fn)
    except (SourceError, OSError) as exc:
        raise RoleGroupError(str(exc)) from exc
    if isinstance(src, DoorSource) and ch.valid_above is not None:
        got = [(t, None, "bad") if v is not None and v <= ch.valid_above else (t, v, q) for t, v, q in got]
    if ch.scale != 1.0:
        got = [(t, None if v is None else v * ch.scale, q) for t, v, q in got]
    return got, left


def extremes(params: Mapping[str, Any], *, state_dir: Path,
             config: RoleGroupConfig | None = None) -> dict[str, dict[str, Any]]:
    """Each drawn series' highest and lowest reading and when, read from the readings.

    ``{label: {"max", "max_at", "min", "min_at", "left_out"}}`` for a ``series`` chart (the
    instants in the site's offset); empty for any other recipe. ``left_out`` counts readings
    marked bad that were not let win.
    """
    site, template_id, chart_id = (str(params.get(k) or "") for k in ("site", "template", "chart"))
    cfg = config or registered(site, template_id, state_dir)
    if cfg is None:
        return {}
    chart = next((c for c in charts_of(cfg) if str(c["id"]) == chart_id), None)
    if chart is None or str(chart.get("recipe") or "series") != "series" or not _fills(cfg, chart):
        return {}
    start, end, _ = window_of(cfg, params)
    from axiom.extensions.builtins.scidisplay.chart_kinds import SeriesView

    view = SeriesView.of(params.get("hide"), params.get("only"))
    step = _step(chart, start, end)
    out: dict[str, dict[str, Any]] = {}
    for one in series_of(cfg, chart):
        if not view.shows(one["id"]):
            continue
        ch = one["chan"]
        hi, left = _read_extreme(cfg, ch, start, end, step, "max")
        lo, _ = _read_extreme(cfg, ch, start, end, step, "min")
        his = [(t, v) for t, v, _ in hi if v is not None]
        los = [(t, v) for t, v, _ in lo if v is not None]
        if not his or not los:
            continue
        top = max(his, key=lambda p: (p[1], -p[0]))
        low = min(los, key=lambda p: (p[1], p[0]))
        out.setdefault(ch.label, {"max": round(top[1], 4), "max_at": _iso(top[0], cfg),
                                  "min": round(low[1], 4), "min_at": _iso(low[0], cfg),
                                  "left_out": left})
    return out


def _unit(cfg: RoleGroupConfig, ch: Chan) -> str:
    return ch.unit or _source(cfg).unit(ch.feed, ch.channel)


def _first(cfg: RoleGroupConfig, role: str) -> Chan:
    chans = cfg.roles.get(role) or []
    if not chans:
        raise RoleGroupError(f"{cfg.site} maps no channel to the role {role!r}")
    return chans[0]


def _upto(got: list[Reading], until: datetime | None) -> list[Reading]:
    """The readings before the replay moment; every one when no moment was asked."""
    return got if until is None else [r for r in got if r[0] < until.timestamp()]


def series_of(cfg: RoleGroupConfig, chart: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Every series a ``series`` chart can draw, in drawing order, before anything is read.

    Each says its ``id`` (the channel's ``feed:channel``, which stays when its label changes;
    numbered when one channel is drawn twice), the role it plays (``set``, with the template's
    words for it as ``set_label``), whether it is an estimate, and its channel. A page lists
    these to turn a series, or a whole set, on and off.
    """
    described = _template_of(cfg).roles
    out: list[dict[str, Any]] = []
    seen: Counter[str] = Counter()
    only = chart.get("only") or {}
    # A stacked chart lists what any of its panels draws, once.
    parts = [chart, *(chart.get("panels") or [])]
    roles = list(dict.fromkeys(str(r) for p in parts for r in p.get("roles") or []))
    estimates = list(dict.fromkeys(str(r) for p in parts for r in p.get("estimates") or []))
    for role, simulated in [*((r, False) for r in roles), *((r, True) for r in estimates)]:
        for ch in cfg.roles.get(str(role)) or []:
            base = f"{ch.feed}:{ch.channel}"
            if role in only and base != only[role]:
                continue  # one chart of a repeated one: this channel has its own
            seen[base] += 1
            out.append({"id": base if seen[base] == 1 else f"{base}#{seen[base]}", "set": str(role),
                        "set_label": described.get(str(role)) or str(role), "simulated": simulated,
                        "chan": ch, "order": len(out)})
    return out


_slots: dict[str, dict[str, dict[str, int]]] = {}


def colour_slots(cfg: RoleGroupConfig) -> dict[str, dict[str, int]]:
    """Each ``series`` chart's series ids and their place in the colour order, for the group.

    A channel takes one place on every chart of the group where it can: charts are taken in
    the template's order, a channel seen before keeps the place it has, and a new one takes
    the lowest place no series of that chart holds. Two channels that met on different
    charts with the same place and then share a chart cannot both keep it: the later one
    takes the lowest free place on that chart only. So two series of one chart never share
    a place, and a chart of two series new to the group takes the first two colours.
    """
    key = cfg.digest()
    with _lock:
        if key in _slots:
            return _slots[key]
    home: dict[str, int] = {}
    out: dict[str, dict[str, int]] = {}
    for chart in charts_of(cfg):
        if str(chart.get("recipe") or "series") != "series" or not _fills(cfg, chart):
            continue
        ids = [one["id"] for one in series_of(cfg, chart)]
        mine: dict[str, int] = {}
        for sid in ids:  # those with a place keep it, first come first
            if sid in home and home[sid] not in mine.values():
                mine[sid] = home[sid]
        for sid in ids:
            if sid not in mine:
                mine[sid] = next(n for n in range(len(ids) + len(mine) + 1) if n not in mine.values())
                home.setdefault(sid, mine[sid])
        out[str(chart["id"])] = mine
    with _lock:
        _slots[key] = out
    return out


def overlays(raw: Any) -> list[dict[str, Any]]:
    """What a reader asked to lay over a chart (``add``), as a list of ``{ref, ...}``.

    Taken from any transport: a list, JSON text, or one reference. An entry may be a bare
    ``feed:channel``. Nothing is checked here; :func:`_added` refuses what cannot be drawn.
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = [part for part in raw.split(",") if part.strip()]
    if isinstance(raw, Mapping):
        raw = [raw]
    out: list[dict[str, Any]] = []
    for one in raw or []:
        if isinstance(one, str) and one.strip():
            out.append({"ref": one.strip()})
        elif isinstance(one, Mapping) and str(one.get("ref") or "").strip():
            out.append({**one, "ref": str(one["ref"]).strip()})
    return out


def _added(cfg: RoleGroupConfig, asked: list[dict[str, Any]], start: datetime, end: datetime, step: int,
           view: Any, taken: dict[str, str], ids: set[str], names: set[str], first: int,
           ) -> tuple[list[tuple[dict[str, Any], list[Reading]]], list[dict[str, Any]], list[dict[str, Any]]]:
    """The series a reader laid over a chart: (each with its readings, turned off, refused).

    *taken* is the chart's own units so far, each with its axis (``{unit: "y" | "y2"}``); it
    gains a unit as an overlay is accepted, so of two new units the second is the one refused.
    *first* is the place the first of them takes after the chart's own series.
    """
    from .kinds_sources import split_ref

    drawn: list[tuple[dict[str, Any], list[Reading]]] = []
    off: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    seen: set[str] = set()

    def refuse(ref: str, reason: str) -> None:
        refused.append({"ref": ref, "reason": reason})

    served = None
    lister = getattr(_source(cfg), "channels", None)
    if lister is not None:
        try:
            served = {(c["feed"], c["channel"]) for c in lister()}
        except (SourceError, OSError, ValueError):
            served = None  # a source that cannot list is asked for the readings themselves
    for at, one in enumerate(asked):
        ref = str(one["ref"])
        if at >= MAX_ADDED:
            refuse(ref, f"At most {MAX_ADDED} series can be added to one chart; remove one to add {ref}.")
            continue
        try:
            feed, channel = split_ref(ref)
        except SourceError:
            refuse(ref, f"{ref} names no feed: a channel is written feed:channel.")
            continue
        sid = f"add:{feed}:{channel}"
        if sid in seen:
            continue
        seen.add(sid)
        if f"{feed}:{channel}" in ids:
            refuse(ref, f"{feed}:{channel} is already one of this chart's series.")
            continue
        if served is not None and (feed, channel) not in served:
            refuse(ref, f"{cfg.label}'s source has no channel {feed}:{channel} that can be read here.")
            continue
        try:
            scale = float(one.get("scale") or 1.0)
        except (TypeError, ValueError):
            refuse(ref, f"{ref}: scale is a number the readings are multiplied by.")
            continue
        ch = Chan(ref=f"{feed}:{channel}", label=str(one.get("label") or channel), unit=str(one.get("unit") or ""),
                  scale=scale)
        label = ch.label if ch.label not in names else f"{ch.label} (added)"
        place = first + len(drawn) + len(off)
        said = {"id": sid, "name": label, "added": True, "order": place, "slot": place, "set": "added",
                "set_label": "added to this chart"}
        try:
            unit = _unit(cfg, ch)
            if view is not None and not view.shows(sid):
                off.append({**said, "unit": unit})
                continue
            got = _read(cfg, ch, start, end, step)
        except RoleGroupError as exc:
            # What the source will not serve to this node is refused in the source's own words.
            refuse(ref, f"{feed}:{channel} cannot be read: {exc}")
            continue
        want = str(one.get("axis") or "auto").lower()
        words = unit or "no stated unit"
        if unit in taken:
            axis = taken[unit]
        elif not taken:
            axis = "y"
        elif len(taken) == 1 and want != "left":
            axis = "y2"
        elif len(taken) == 1:
            (other,) = taken
            refuse(ref, f"{label} is in {words} and the left axis is in {other or 'no stated unit'}: one axis "
                        "cannot say both. Ask for the right axis.")
            continue
        else:
            refuse(ref, f"{label} is in {words}, and this chart already has an axis in each of "
                        f"{' and '.join(u or 'no stated unit' for u in taken)}: a third axis would be read as "
                        "one of those two.")
            continue
        taken[unit] = axis
        names.add(label)
        drawn.append(({**said, "unit": unit, **({"axis": "y2"} if axis == "y2" else {})}, got))
    return drawn, off, refused


def _series(cfg: RoleGroupConfig, chart: Mapping[str, Any], start: datetime, end: datetime,
            until: datetime | None = None, view: Any = None, add: Any = None,
            account: Any = None) -> dict[str, Any]:
    step = _step(chart, start, end)
    start, end, counted = _stretch(cfg, chart, start, end, step)
    if account is not None:
        account.bucket_seconds = step
    series, marks = [], []
    measured: list[str] = []
    any_reading = False
    spans: dict[str, tuple[float, float, float | None]] = {}
    hidden: list[dict[str, Any]] = []
    stored: list[Chan] = []  # the measured channels drawn: what a stored reading of each is, is said

    def _ranged(unit: str, got: list[Reading]) -> None:
        whole = [round(v, 4) for _, v, _ in got if v is not None]
        if whole:
            above = [v for v in whole if v > 0]
            lo, hi, least = spans.get(unit, (min(whole), max(whole), None))
            least = min([v for v in (least, *above) if v is not None], default=None)
            spans[unit] = (min(lo, *whole), max(hi, *whole), least)

    every = series_of(cfg, chart)
    places = colour_slots(cfg).get(str(chart["id"])) or {}
    how = _relative(chart["relative"], f"chart {chart.get('id')}") if "relative" in chart else None
    ref: dict[int, float | None] | None = None
    drawn_as = ""
    if isinstance(how, dict):
        against = [ch for ch in [_against_chan(cfg, chart, how["role"])] if ch is not None]
        if against:
            ref = {round(t): v for t, v, _ in _read(cfg, against[0], start, end, step)}
            drawn_as = f"Each series minus {against[0].label}, mean by mean"
        else:
            how = None
            lacking_ref = _template_of(cfg).roles.get(str(chart["relative"]["role"])) or str(chart["relative"]["role"])
            drawn_as = f"{lacking_ref}: no source mapped, so the series are drawn as read"
    elif how == "first":
        drawn_as = "Each series is drawn from its own first mean of this stretch"
    elif how == "previous":
        drawn_as = "Each point is the change from the mean before it"
    # What each series would read had it only followed another role's channel, drawn beside it.
    led_by = _against_chan(cfg, chart, _role_named(chart.get("follows"))) if how is None and chart.get("follows") else None
    lead = {round(t): v for t, v, _ in _read(cfg, led_by, start, end, step)} if led_by else {}
    lead0 = next((v for v in lead.values() if v is not None), None)
    wanted = set(str(r) for r in [*(chart.get("roles") or []), *(chart.get("estimates") or [])])
    followers: list[dict[str, Any]] = []
    for one in every:
        if one["set"] not in wanted:
            continue  # another panel's of a stacked chart
        ch, simulated = one["chan"], one["simulated"]
        said = {k: one[k] for k in ("id", "set", "set_label", "order")}
        if ch.short:
            said["short"] = ch.short
        if one["id"] in places:
            said["slot"] = places[one["id"]]
        if view is not None and not view.shows(one["id"]):
            # Turned off: not read, not drawn, not in the value range; still listed.
            hidden.append({**said, "name": ch.label, "unit": _unit(cfg, ch),
                           **({"role": "simulated"} if simulated or ch.role == "simulated" else {})})
            if not (simulated or ch.role == "simulated"):
                measured.append(ch.label)
            continue
        got = as_read = _read(cfg, ch, start, end, step)
        # Whether the day has readings is asked of the whole day: an early replay moment
        # with nothing drawn yet is an empty axis, not "no readings on this day".
        any_reading = any_reading or any(v is not None for _, v, _ in got)
        if account is not None:
            # Prepared leaves a reading out and keeps its instant: the gap is drawn as a gap.
            held = account.view == "raw" and any(v is None and q == "bad" for _, v, q in got)
            got = account.take(ch.label, got, every=_read_every(cfg, ch, start, end, step) if held else None)
        if how is not None:
            got = _against(got, how, ref)
        # The value range is the whole stretch's too, so the axis is the same at every
        # replay step and in the picture of the whole: a page can draw once and slide.
        _ranged(_unit(cfg, ch), got)
        got = _upto(got, until)
        s: dict[str, Any] = {**said, "name": ch.label, "unit": _unit(cfg, ch),
                             "x": [_iso(t, cfg) for t, _, _ in got],
                             "y": [None if v is None else round(v, 4) for _, v, _ in got]}
        if simulated or ch.role == "simulated":
            s["role"] = "simulated"
            twin = ch.counterpart_of or (measured[0] if measured else "")
            if twin:
                s["counterpart_of"] = twin
        else:
            measured.append(ch.label)
            stored.append(ch)
        if ch.sigma and how is None:
            sig = {round(t): v for t, v, _ in _read(cfg, replace(_chan(ch.sigma, "sigma"), scale=ch.scale),
                                                    start, end, step)}
            s["low"] = [None if v is None or sig.get(round(t)) is None else round(v - sig[round(t)], 4)
                        for t, v, _ in got]
            s["high"] = [None if v is None or sig.get(round(t)) is None else round(v + sig[round(t)], 4)
                         for t, v, _ in got]
            s["band_label"] = "±1σ"
        series.append(s)
        marks.extend(_hatches(as_read, ch.label, step))
        own0 = next((v for _, v, _ in got if v is not None), None)
        if led_by is not None and ch is not led_by and lead0 is not None and own0 is not None:
            would = [(t, None if lead.get(round(t)) is None else own0 + lead[round(t)] - lead0, None)
                     for t, _, _ in got]
            _ranged(_unit(cfg, ch), would)
            followers.append({"id": f"follows:{one['id']}", "set": one["set"], "set_label": one["set_label"],
                              "name": f"{ch.label}, had it only followed {led_by.label}", "unit": _unit(cfg, ch),
                              "short": f"with {led_by.short or led_by.label}",
                              # Beside what it is set against, never in its colour.
                              "slot": places.get(one["id"], one["order"]) + 1,
                              "x": [_iso(t, cfg) for t, _, _ in would],
                              "y": [None if v is None else round(v, 4) for _, v, _ in would]})
    for n, f in enumerate(followers):
        series.append({**f, "order": len(every) + n})
    if not any_reading and series:
        raise RoleGroupError("no readings on this day")
    out: dict[str, Any] = {"series": series, "x_range": _day_range(start, end, cfg), "series_view": True}
    if drawn_as:
        out["notes"] = [drawn_as]
    if counted is not None:
        out.setdefault("notes", []).append(_counted_from(cfg, counted))
    if followers:
        out.setdefault("notes", []).append(
            f"The second line of each is its own first mean plus {led_by.label}'s change since then")
    if chart.get("time_as"):
        # Where the hours on the axis count from: the first reading, or the stretch's start.
        out["elapsed_from"] = _iso(counted if counted is not None else start.timestamp(), cfg)
    count = max([len(every) + len(followers), *(n + 1 for n in places.values())])
    asked = overlays(add)
    if asked:
        # What the reader laid over the chart: read for the same stretch from the same source.
        taken = {u: "y" for u in dict.fromkeys(s["unit"] for s in series)}
        drawn, off, refused = _added(cfg, asked, start, end, step, view, taken, {one["id"] for one in every},
                                     {one["chan"].label for one in every}, count)
        for said, got in drawn:
            marks.extend(_hatches(got, said["name"], step))
            if account is not None:
                got = account.take(said["name"], got)
            _ranged(said["unit"], got)
            shown = _upto(got, until)
            series.append({**said, "x": [_iso(t, cfg) for t, _, _ in shown],
                           "y": [None if v is None else round(v, 4) for _, v, _ in shown]})
            if not any(v is not None for _, v, _ in got):
                out.setdefault("notes", []).append(f"{said['name']}: no readings in this stretch")
        hidden.extend(off)
        count += len(drawn) + len(off)
        if refused:
            out["refused"] = refused
            out.setdefault("notes", []).extend(f"Not added: {r['reason']}" for r in refused)
    if count:
        out["series_count"] = count
    if hidden:
        out["hidden_series"] = hidden
    if view is not None:
        unknown = view.unknown([one["id"] for one in every] + [s["id"] for s in (*series, *hidden)])
        if unknown:
            out.setdefault("notes", []).append(
                f"No series {', '.join(unknown)} on this chart; "
                f"{'it is' if len(unknown) == 1 else 'they are'} ignored")
    # A counterpart the site has no source for is said, quietly, under what was drawn.
    described = _template_of(cfg).roles
    lacking = [str(r) for r in chart.get("estimates") or [] if not cfg.roles.get(str(r))]
    if lacking:
        out.setdefault("notes", []).extend(f"{described.get(r) or r}: no source mapped" for r in lacking)
    if spans:
        # Low, high and the least reading above zero (what a log axis starts at).
        out["y_range"] = {unit: [lo, hi] if least is None else [lo, hi, least]
                          for unit, (lo, hi, least) in spans.items()}
    if marks:
        out["marks"] = marks
    reading = _reading(cfg, stored, start, end, step)
    if reading:
        out["reading"] = reading
    return out


def _reading(cfg: RoleGroupConfig, chans: Sequence[Chan], start: datetime, end: datetime,
             step: int) -> dict[str, Any] | None:
    """What a stored reading of the drawn channels is, when the source says (``reading_of``).

    A source that knows what its readings are answers, per channel, any of a declared interval,
    the feed's derivation label, and what the interval can be measured from in this stretch. The
    wording and the measuring are :func:`~axiom.extensions.builtins.scidisplay.figure_facts.reading_facts`,
    the one place every chart's reading is made. A source that says nothing leaves the chart as it was.
    """
    from axiom.extensions.builtins.scidisplay import figure_facts as fx

    say = getattr(_source(cfg), "reading_of", None)
    if not callable(say) or not chans:
        return None
    known = []
    for ch in chans:
        try:
            got = say(ch.feed, ch.channel, start, end, step)
        except Exception:  # noqa: BLE001 - what a reading is is said when known; the chart stands without it
            got = None
        known.append({"name": ch.label, **(got if isinstance(got, Mapping) else {})})
    return fx.reading_facts(known)


def _day_range(start: datetime, end: datetime, cfg: RoleGroupConfig) -> list[str]:
    """The stretch's two edges (a day's, or a range's), which the time axis spans however late
    the readings begin (as the legacy day figure does): the renderer's ``x_range``."""
    return [_iso(start.timestamp(), cfg), _iso(end.timestamp(), cfg)]


def _total(cfg: RoleGroupConfig, chart: Mapping[str, Any], start: datetime, end: datetime) -> dict[str, Any]:
    ch = _first(cfg, str(chart["roles"][0]))
    step = _step(chart, start, end)
    # Read in wider buckets over a range, a gap is told no finer than a bucket and a half.
    gap = max(float(chart.get("max_gap_s") or 3600), step * 1.5)
    pts = [(t, v) for t, v, _ in _read(cfg, ch, start, end, step) if v is not None]
    total = sum((a[1] + b[1]) / 2.0 * (b[0] - a[0]) / 3600.0 for a, b in zip(pts, pts[1:], strict=False)
                if 0 < b[0] - a[0] <= gap)
    unit = str(chart.get("unit") or f"{_unit(cfg, ch)} h")
    value = round(total * float(chart.get("scale") or 1.0), 4) if pts else None
    return {"series": [{"name": str(chart.get("label") or chart.get("title") or ch.label), "unit": unit, "y": [value]}]}


def _peak(cfg: RoleGroupConfig, chart: Mapping[str, Any], start: datetime, end: datetime) -> dict[str, Any]:
    ch = _first(cfg, str(chart["roles"][0]))
    # The highest reading, not the highest bucket mean, and never one marked bad.
    got = [(t, v) for t, v, _ in _read_extreme(cfg, ch, start, end, _step(chart, start, end), "max")[0]
           if v is not None]
    if not got:
        raise RoleGroupError("no readings on this day")
    t, v = max(got, key=lambda p: (p[1], -p[0]))
    scale = float(chart.get("scale") or 1.0)
    when = _when(t, cfg, start, end)
    return {"series": [{"name": f"{chart.get('label') or ch.label} at {when}",
                        "unit": str(chart.get("unit") or _unit(cfg, ch)), "y": [round(v * scale, 4)]}]}


def _state(cfg: RoleGroupConfig, chart: Mapping[str, Any], start: datetime, end: datetime,
           until: datetime | None = None) -> dict[str, Any]:
    ch = _first(cfg, str(chart["roles"][0]))
    states = [(str(s["name"]), float(s["below"]) if s.get("below") is not None else None)
              for s in chart.get("states") or []]
    if not states:
        raise RoleGroupError("states: [{name, below}, ..., {name}] from lowest to highest")

    def _of(v: float | None) -> int | None:
        if v is None:
            return None
        return next((i for i, (_, below) in enumerate(states) if below is None or v < below), len(states) - 1)

    got = _upto(_read(cfg, ch, start, end, _step(chart, start, end)), until)
    return {"series": [{"name": "State", "unit": "", "levels": [name for name, _ in states],
                        "x": [_iso(t, cfg) for t, _, _ in got],
                        "y": [_of(v) for _, v, _ in got]}], "x_range": _day_range(start, end, cfg)}


def _at_peak(cfg: RoleGroupConfig, chart: Mapping[str, Any], start: datetime, end: datetime) -> dict[str, Any]:
    step = _step(chart, start, end)
    # The peak's minute is the highest good reading's, so a corrupt row never decides it.
    lead = [(t, v) for t, v, _ in _read_extreme(cfg, _first(cfg, str(chart["of"])), start, end, step, "max")[0]
            if v is not None]
    if not lead:
        raise RoleGroupError("no readings on this day")
    at = round(max(lead, key=lambda p: (p[1], -p[0]))[0])
    names, values, unit = [], [], ""
    for role in chart.get("roles") or []:
        for ch in cfg.roles.get(str(role)) or []:
            row = {round(t): v for t, v, _ in _read(cfg, ch, start, end, step)}
            names.append(ch.label)
            values.append(None if row.get(at) is None else round(row[at], 4))
            unit = unit or _unit(cfg, ch)
    when = _when(at, cfg, start, end)
    return {"series": [{"name": str(chart.get("label") or chart.get("title") or "At peak"), "unit": unit,
                        "x": names, "y": values}], "notes": [f"read at {when}, the peak"]}


def _median_where(cfg: RoleGroupConfig, chart: Mapping[str, Any], start: datetime, end: datetime) -> dict[str, Any]:
    step = _step(chart, start, end)
    where = chart.get("where") or {}
    lo, hi = (float(x) for x in where.get("between") or (float("-inf"), float("inf")))
    cond = {round(t) for t, v, _ in _read(cfg, _first(cfg, str(where.get("role"))), start, end, step)
            if v is not None and lo <= v <= hi}
    h0, h1 = (float(x) for x in chart.get("hours") or (0, 24))
    tz = cfg.zone()
    cols, unit = [], ""
    for role in chart.get("roles") or []:
        for ch in cfg.roles.get(str(role)) or []:
            cols.append({round(t): v for t, v, _ in _read(cfg, ch, start, end, step) if v is not None})
            unit = unit or _unit(cfg, ch)
    spread_below, floor = chart.get("spread_below"), chart.get("all_above")
    kept: list[float] = []
    for t in sorted(cond):
        local = datetime.fromtimestamp(t, UTC).astimezone(tz)
        if not (h0 <= local.hour + local.minute / 60.0 < h1):
            continue
        vals = [c[t] for c in cols if t in c]
        if len(vals) != len(cols) or not vals:
            continue
        if spread_below is not None and max(vals) - min(vals) >= float(spread_below):
            continue
        if floor is not None and min(vals) <= float(floor):
            continue
        kept.append(statistics.fmean(vals))
    name = str(chart.get("label") or chart.get("title") or "Median")
    if len(kept) < int(chart.get("min_points") or 1):
        # Said as a sentence, drawn as nothing else: an empty tile or axis reads as a value.
        raise RoleGroupError("not measured on this day: the condition never held long enough")
    return {"series": [{"name": name, "unit": unit, "y": [round(statistics.median(kept), 2)]}],
            "notes": [f"median of {len(kept)} moments"]}


def _stacked(cfg: RoleGroupConfig, chart: Mapping[str, Any], start: datetime, end: datetime,
             until: datetime | None = None, view: Any = None, add: Any = None,
             account: Any = None) -> dict[str, Any]:
    """A series chart, or each of its panels read as one and laid on one time axis."""
    panels = chart.get("panels") or []
    if not panels:
        return _series(cfg, chart, start, end, until, view, add, account)
    import copy

    out: dict[str, Any] = {"series": [], "series_view": True}
    hidden: dict[str, dict[str, Any]] = {}
    said: list[str] = []
    for n, p in enumerate(panels):
        sub = {k: v for k, v in chart.items() if k not in ("panels", "relative")}
        sub.update({k: p[k] for k in ("roles", "estimates", "relative") if k in p})
        # Each reading is counted once in what Prepared left out: by the first panel that draws it.
        got = _series(cfg, sub, start, end, until, view, add if n == 0 else None,
                      account if n == 0 else copy.deepcopy(account))
        name = str(p.get("title") or p["id"])
        for s in got["series"]:
            out["series"].append({**s, "panel": str(p["id"])})
        for note in got.get("notes") or []:
            if note.startswith("Windows are counted"):
                said.append(note)
            else:
                out.setdefault("notes", []).append(f"{name}: {note}")
        for h in got.get("hidden_series") or []:
            hidden.setdefault(h["id"], h)
        for key in ("x_range", "elapsed_from", "refused"):
            if key in got and key not in out:
                out[key] = got[key]
        out["series_count"] = max(out.get("series_count", 0), got.get("series_count", 0))
        if n == 0 and got.get("marks"):
            out["marks"] = got["marks"]
    out.setdefault("notes", []).extend(dict.fromkeys(said))
    if hidden:
        out["hidden_series"] = list(hidden.values())
    return out


def _summary(cfg: RoleGroupConfig, chart: Mapping[str, Any], start: datetime, end: datetime) -> dict[str, Any]:
    """Each channel's first and last window, the change between them, and its mean minus a reference's."""
    width = int(chart.get("window_s") or 1800)
    asked_end = end
    start, end, counted = _stretch(cfg, chart, start, end, width)
    whole = int((end - start).total_seconds()) + 2
    against = _against_chan(cfg, chart, _role_named(chart.get("minus"))) if chart.get("minus") else None
    shown = [c for c in (chart.get("columns") or SUMMARY_COLUMNS) if c != "minus" or against is not None]

    def mean(ch: Chan, a: datetime, b: datetime, step: int) -> list[float]:
        return [v for _, v, _ in _read(cfg, ch, a, b, step) if v is not None]

    base = mean(against, start, end, whole) if against is not None else []
    rows: list[dict[str, Any]] = []
    units: list[str] = []
    for one in series_of(cfg, chart):
        ch = one["chan"]
        wins = mean(ch, start, end, width)
        if not wins:
            continue
        # Counted from the first reading, the last window is the same width, up to the last reading.
        tail = mean(ch, end - timedelta(seconds=width), end, width) if counted is not None else wins[-1:]
        first, last = wins[0], (tail or wins)[-1]
        over = mean(ch, start, end, whole)
        row: dict[str, Any] = {"channel": ch.label, "first": round(first, 4), "last": round(last, 4),
                               "change": round(last - first, 4)}
        if base and over:
            row["minus"] = round(over[0] - base[0], 4)
        rows.append(row)
        units.append(_unit(cfg, ch))
    if not rows:
        raise RoleGroupError("no readings on this day")
    unit = units[0] if len(set(units)) == 1 else ""
    span = f"{width // 60} min" if width % 60 == 0 else f"{width} s"
    labels = {"first": f"First {span}", "last": f"Last {span}", "change": "Change",
              "minus": f"Mean minus {against.label}" if against is not None else ""}
    cols = [{"name": "channel", "label": "Channel", "type": "str"},
            *({"name": c, "label": labels[c], "type": "float", "unit": unit} for c in shown)]
    notes = [_counted_from(cfg, counted)] if counted is not None else []
    if counted is None and asked_end is end:
        notes.append(f"Windows of {span}, by the clock: the first and the last that hold a reading")
    return {"table": {"columns": cols, "rows": rows, "shown": [c["name"] for c in cols]}, "notes": notes}


_RECIPE = {"series": _stacked, "total": _total, "peak": _peak, "state": _state, "at_peak": _at_peak,
           "median_where": _median_where, "summary": _summary}


def _account(cfg: RoleGroupConfig, params: Mapping[str, Any], start: datetime, end: datetime,
             state_dir: Path, principal: Any) -> Any:
    """What this chart's readings go through (:mod:`.prepared`): the view asked for, the source,
    and the events over the stretch whose kind confers a verdict, read as ``principal``."""
    from . import event_families as ef
    from . import prepared as pp
    from . import timeline_events as te

    try:
        account = pp.Account(view=pp.view_of(params.get("data")), source=_source(cfg).lineage())
    except pp.ViewError as exc:
        raise RoleGroupError(str(exc)) from None
    try:
        registry = ef.load(state_dir, declared=cfg.event_families())
        confers = pp.confers_of(f for f in (registry.get(i) for i in cfg.event_layers) if f is not None)
    except (ef.FamilyError, OSError, ValueError) as exc:
        account.unread.append(f"event families could not be read: {exc}")
        return account
    if confers:
        got = te.read_events({"site": cfg.site, "from": start.isoformat(), "to": end.isoformat(),
                              "families": list(confers)}, registry=registry, principal=principal or "")
        if got.get("refused"):
            account.unread.append(str(got["refused"]["reason"]))
        else:
            account.windows = pp.windows_of(got, confers)
    return account


def resolve_data(params: Mapping[str, Any], *, state_dir: Path, config: RoleGroupConfig | None = None,
                 principal: Any = None) -> dict[str, Any]:
    """The data for one chart of a role group, for the day or the range (``from``, ``to``) its
    params name: what :data:`VERB` answers.

    ``data`` is the view of the readings, ``prepared`` (the default) or ``raw``; ``clock`` is the
    clock its time axis reads, ``site`` (the default) or ``utc``.  ``value_range`` is a range a
    reader chose for a unit's value axis, ``{unit: [low, high]}``: the axis is drawn at exactly
    it (``y_asked``), and a range that cannot be one is said and not applied.
    """
    token = _clock.set(clock_of(params.get("clock")))
    try:
        return _resolve_data(params, state_dir=state_dir, config=config, principal=principal)
    finally:
        _clock.reset(token)


def value_range_of(raw: Any, units: Sequence[str]) -> tuple[dict[str, list[float]], list[str]]:
    """The value range a reader chose for each unit's axis: the one rule every chart is checked by
    (:func:`axiom.extensions.builtins.scidisplay.figure_facts.value_range_of`)."""
    from axiom.extensions.builtins.scidisplay import figure_facts as fx

    return fx.value_range_of(raw, units)


def _resolve_data(params: Mapping[str, Any], *, state_dir: Path, config: RoleGroupConfig | None,
                  principal: Any) -> dict[str, Any]:
    site, template_id, chart_id = (str(params.get(k) or "") for k in ("site", "template", "chart"))
    cfg = config or registered(site, template_id, state_dir)
    if cfg is None:
        raise RoleGroupError(f"no role group {template_id!r} is registered for {site!r}; run role-group with --config")
    template = _template_of(cfg)
    chart = next((c for c in charts_of(cfg) if str(c["id"]) == chart_id), None)
    if chart is None:
        raise RoleGroupError(f"template {template.id} has no chart {chart_id!r}")
    recipe = str(chart.get("recipe") or "series")
    if not _fills(cfg, chart) and (template.unmapped == PLACEHOLDER or recipe == PLACEHOLDER):
        # Its place is kept: the renderer draws an empty frame that says this.
        return {"placeholder": _waits_for(cfg, template, chart)}
    start, end, day = window_of(cfg, params)
    chart, set_notes = _as_set(cfg, chart, params, start, end)
    from axiom.extensions.builtins.scidisplay.chart_kinds import SeriesView

    # Which series the reader turned off (``hide``) or asked for alone (``only``), by id.
    account = _account(cfg, params, start, end, state_dir, principal) if recipe == "series" else None
    more = ({"view": SeriesView.of(params.get("hide"), params.get("only")), "add": params.get("add"),
             "account": account} if recipe == "series" else {})
    if recipe in REPLAYED and params.get(PLAY_PARAM) is not None:
        until = replay_cursor(start, end, FRAMES, params.get(PLAY_PARAM))
        out = _RECIPE[recipe](cfg, chart, start, end, None if until >= end else until, **more)
    else:
        out = _RECIPE[recipe](cfg, chart, start, end, **more)
    if set_notes:
        out.setdefault("notes", []).extend(set_notes)
    if chart.get(SAID):
        out["subtitle"] = chart[SAID]
    if account is not None:
        out["prepared"] = account.as_mapping()
        out.setdefault("notes", []).extend([*account.unread, *filter(None, [account.sentence()])])
    if _clock.get() == "utc":
        out.setdefault("notes", []).append("times on this chart are UTC")
    if recipe == "series" and params.get("value_range") is not None:
        asked, notes = value_range_of(params.get("value_range"), [str(one.get("unit") or "") for one in out.get("series") or []])
        if asked:
            out["y_asked"] = asked
        out.setdefault("notes", []).extend(notes)
    if recipe != "series" and overlays(params.get("add")):
        # Nothing here can take a series laid over it: each is refused with the reason.
        out["refused"] = [{"ref": o["ref"], "reason": NO_OVERLAY[recipe]} for o in overlays(params.get("add"))]
        out.setdefault("notes", []).append(f"Not added: {NO_OVERLAY[recipe]}")
        out["series_view"] = True
    if day is not None:
        part = covered(cfg, start, end)
        if part:
            # Said on the chart: a line that stops at the edge of what the source holds reads,
            # without this, as the thing measured having stopped.
            a, b = (datetime.fromisoformat(part[k]).strftime("%H:%M") for k in ("from", "to"))
            out.setdefault("notes", []).append(
                f"The source holds {a} to {b} of this day: readings outside that were not exported")
        out.setdefault("notes", []).append(f"{day.isoformat()}, {cfg.label}'s day ({cfg.timezone})")
        return out
    # A range. What the document says of one day is said again of the stretch that was read.
    words = range_words(start, end, cfg.zone())
    out.setdefault("notes", []).append(f"{words}, {cfg.label}'s days ({cfg.timezone})")
    if recipe in REPLAYED:
        # The replay spans the range, so each step's readout names its day as well as its time.
        tz = cfg.zone()
        out["controls"] = {PLAY_ID: {"label": f"Replay {words}", "options": [
            (start + (end - start) * (k + 1) / FRAMES).astimezone(tz).strftime("%d %b %H:%M") for k in range(FRAMES)]}}
    else:
        out["title"] = f"{chart.get('title') or chart['id']}, {words}"
        if recipe in ("total", "median_where"):
            out["series"][0]["name"] = f"{out['series'][0]['name']}, {words}"
    return out


def resolver(state_dir: Path, *, principal: Any = None):
    """A figure-source resolver for :data:`VERB`; events are read as ``principal``."""

    def _resolve(doc: Mapping[str, Any], data: Mapping[str, Any], state: Any) -> Mapping[str, Any]:
        verb = data.get("verb") or {}
        if verb.get("name") != VERB:
            raise RoleGroupError(f"no figure source answers the verb {verb.get('name')!r} here")
        return resolve_data({**(verb.get("params") or {}), **(getattr(state, "params", {}) or {})},
                            state_dir=state_dir, principal=principal)

    return _resolve


__all__ = [
    "MAX_ADDED",
    "RECIPES",
    "VERB",
    "RoleGroupConfig",
    "RoleGroupError",
    "Template",
    "available_days",
    "build_group",
    "check_delay",
    "configs_in",
    "clear_cache",
    "colour_slots",
    "covered",
    "day_window",
    "default_day",
    "find_template",
    "outline",
    "overlays",
    "provider",
    "range_words",
    "register",
    "registered",
    "registered_all",
    "resolve_data",
    "resolver",
    "series_of",
    "templates",
    "window_of",
]
