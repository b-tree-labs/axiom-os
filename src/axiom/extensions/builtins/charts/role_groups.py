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
from collections.abc import Mapping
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
RECIPES = ("series", "total", "peak", "state", "at_peak", "median_where", "placeholder")
#: The recipe of a chart nothing can draw yet: it only ever keeps its place.
PLACEHOLDER = "placeholder"
#: What a template does with a chart whose roles the site does not map.
UNMAPPED = ("omit", "placeholder")
KINDS_OF = {"series": ("line", "step", "area"), "total": ("kpi",), "peak": ("kpi",), "state": ("state",),
            "at_peak": ("bar",), "median_where": ("kpi",)}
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
}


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


def clear_cache() -> None:
    with _lock:
        _sources.clear()
        _days.clear()
        _templates.clear()
        _slots.clear()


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
    if recipe in REPLAYED and _fills(cfg, chart):
        # The day picker names the day, so the control does not: choosing another day changes one
        # parameter and leaves this label true. Its readout is the site's clock, as the axis is.
        doc["controls"] = [playback_control("Replay the day", FRAMES)]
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
    charts = [str(c["id"]) for c in template.charts if _fills(cfg, c)]
    if not charts:
        raise RoleGroupError(f"{cfg.site} maps none of the roles template {template.id} draws")
    rest = [str(c["id"]) for c in template.charts if not _fills(cfg, c)]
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
    for order, chart in enumerate(template.charts):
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
            **({"from": start, "to": end} if start or end else {}),
            "kind": cfg.kind, "visibility": cfg.visibility, "omitted": omitted,
            "event_layers": event_layers(cfg, state_dir)}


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


def _iso(t: float, cfg: RoleGroupConfig) -> str:
    """An instant in the site's own offset, so a time axis reads the site's clock."""
    return datetime.fromtimestamp(t, UTC).astimezone(cfg.zone()).isoformat()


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
    chart = next((c for c in _template_of(cfg).charts if str(c["id"]) == chart_id), None)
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
    for role, simulated in [*((r, False) for r in chart.get("roles") or []),
                            *((r, True) for r in chart.get("estimates") or [])]:
        for ch in cfg.roles.get(str(role)) or []:
            base = f"{ch.feed}:{ch.channel}"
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
    for chart in _template_of(cfg).charts:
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
            until: datetime | None = None, view: Any = None, add: Any = None) -> dict[str, Any]:
    step = _step(chart, start, end)
    series, marks = [], []
    measured: list[str] = []
    any_reading = False
    spans: dict[str, tuple[float, float, float | None]] = {}
    hidden: list[dict[str, Any]] = []

    def _ranged(unit: str, got: list[Reading]) -> None:
        whole = [round(v, 4) for _, v, _ in got if v is not None]
        if whole:
            above = [v for v in whole if v > 0]
            lo, hi, least = spans.get(unit, (min(whole), max(whole), None))
            least = min([v for v in (least, *above) if v is not None], default=None)
            spans[unit] = (min(lo, *whole), max(hi, *whole), least)

    every = series_of(cfg, chart)
    places = colour_slots(cfg).get(str(chart["id"])) or {}
    for one in every:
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
        got = _read(cfg, ch, start, end, step)
        # Whether the day has readings is asked of the whole day: an early replay moment
        # with nothing drawn yet is an empty axis, not "no readings on this day".
        any_reading = any_reading or any(v is not None for _, v, _ in got)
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
        if ch.sigma:
            sig = {round(t): v for t, v, _ in _read(cfg, replace(_chan(ch.sigma, "sigma"), scale=ch.scale),
                                                    start, end, step)}
            s["low"] = [None if v is None or sig.get(round(t)) is None else round(v - sig[round(t)], 4)
                        for t, v, _ in got]
            s["high"] = [None if v is None or sig.get(round(t)) is None else round(v + sig[round(t)], 4)
                         for t, v, _ in got]
            s["band_label"] = "±1σ"
        series.append(s)
        marks.extend(_hatches(got, ch.label, step))
    if not any_reading and series:
        raise RoleGroupError("no readings on this day")
    out: dict[str, Any] = {"series": series, "x_range": _day_range(start, end, cfg), "series_view": True}
    count = max([len(every), *(n + 1 for n in places.values())])
    asked = overlays(add)
    if asked:
        # What the reader laid over the chart: read for the same stretch from the same source.
        taken = {u: "y" for u in dict.fromkeys(s["unit"] for s in series)}
        drawn, off, refused = _added(cfg, asked, start, end, step, view, taken, {one["id"] for one in every},
                                     {one["chan"].label for one in every}, count)
        for said, got in drawn:
            _ranged(said["unit"], got)
            marks.extend(_hatches(got, said["name"], step))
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
    return out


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


_RECIPE = {"series": _series, "total": _total, "peak": _peak, "state": _state, "at_peak": _at_peak,
           "median_where": _median_where}


def resolve_data(params: Mapping[str, Any], *, state_dir: Path, config: RoleGroupConfig | None = None) -> dict[str, Any]:
    """The data for one chart of a role group, for the day or the range (``from``, ``to``) its
    params name: what :data:`VERB` answers."""
    site, template_id, chart_id = (str(params.get(k) or "") for k in ("site", "template", "chart"))
    cfg = config or registered(site, template_id, state_dir)
    if cfg is None:
        raise RoleGroupError(f"no role group {template_id!r} is registered for {site!r}; run role-group with --config")
    template = _template_of(cfg)
    chart = next((c for c in template.charts if str(c["id"]) == chart_id), None)
    if chart is None:
        raise RoleGroupError(f"template {template.id} has no chart {chart_id!r}")
    recipe = str(chart.get("recipe") or "series")
    if not _fills(cfg, chart) and (template.unmapped == PLACEHOLDER or recipe == PLACEHOLDER):
        # Its place is kept: the renderer draws an empty frame that says this.
        return {"placeholder": _waits_for(cfg, template, chart)}
    start, end, day = window_of(cfg, params)
    from axiom.extensions.builtins.scidisplay.chart_kinds import SeriesView

    # Which series the reader turned off (``hide``) or asked for alone (``only``), by id.
    more = ({"view": SeriesView.of(params.get("hide"), params.get("only")), "add": params.get("add")}
            if recipe == "series" else {})
    if recipe in REPLAYED and params.get(PLAY_PARAM) is not None:
        until = replay_cursor(start, end, FRAMES, params.get(PLAY_PARAM))
        out = _RECIPE[recipe](cfg, chart, start, end, None if until >= end else until, **more)
    else:
        out = _RECIPE[recipe](cfg, chart, start, end, **more)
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


def resolver(state_dir: Path):
    """A figure-source resolver for :data:`VERB`."""

    def _resolve(doc: Mapping[str, Any], data: Mapping[str, Any], state: Any) -> Mapping[str, Any]:
        verb = data.get("verb") or {}
        if verb.get("name") != VERB:
            raise RoleGroupError(f"no figure source answers the verb {verb.get('name')!r} here")
        return resolve_data({**(verb.get("params") or {}), **(getattr(state, "params", {}) or {})},
                            state_dir=state_dir)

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
