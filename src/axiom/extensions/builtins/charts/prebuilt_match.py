# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Which prebuilt chart a question asks for, decided from its words: no model is asked.

A node's role groups (:mod:`.role_groups`) already hold charts with a title, roles, channel
labels and a day picker. "Show the temperatures on 10 September" is one of them with another
day, so the answer can carry it at once: :func:`match` reads the question and the groups the
asker can see and returns the chart, the day (or range, or a clock window within the day), how
sure it is and why; or nothing, and the turn runs as it always has.

**What a question can name.** A chart's title and subtitle, its id, its roles (their names and
what the template says each means), the labels and short names of the channels the site maps to
them, the names of its states, the group's name, and what the template teaches: a chart's
``keywords`` and ``asks`` (:class:`.role_groups.Template`). Nothing here knows any product's
vocabulary; a product or a site teaches its phrasing in its template.

**The day.** ISO dates, "30 September", "sept 29", "the 30th", "yesterday", "last Tuesday";
"the last run", "the last time", "most recent" and no day at all are the day the group opens
on. A date said without its year is the latest such day that has readings. "between 8 and 10 in
the morning" is a window within the day; "from A to B" and "on A and B" are a range. All of it
is on the group's own clock. A day with no readings is no chart: the answer names the nearest
days that have them (from the day list the group already keeps; nothing else is read).

**Precision over recall.** No match when the question is a definition, a who or a why; when it
asks for something no prebuilt chart draws (one quantity against another chart's, a difference,
an average, a distribution, another kind of chart); when it names things the best chart does
not hold; and when charts tie. Exactly two charts that fit equally are a one-line choice. Two
groups that draw the same channels the same way are the same chart: the first listed answers.

**What the answer carries.** :func:`block` is the chart block a page already draws
(``axiom.chart_suggestions/1``) with one suggestion whose data is the group's own verb, plus
``prebuilt`` naming the group, chart and day. :func:`facts` reads the chart's data once (gold,
through the group's source, as the picture does) and says its peak, low, when, and unit, with
the band where one is served: handed to the model, and the whole answer when no model replies.

**The slow path.** A chart built for the question takes longer; :func:`progress` is the small
fixed vocabulary the turn says while it does (``looking``, ``reading``, ``drawing``).
"""

from __future__ import annotations

import copy
import math
import os
import re
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from . import role_groups as rg

#: The switch for the fast path and the progress line in chat (a release flag of this extension).
FLAG = "chat_prebuilt_charts"
#: The least confidence a match is given at.
THRESHOLD = 0.3
#: The confidence a question needs when it has neither a picture verb nor a day in it.
THRESHOLD_BARE = 0.6
#: A rival within this share of the best score ties with it.
MARGIN = 0.15
#: What one call of :func:`match` may take with the groups kept.
BUDGET_S = 0.05
#: A word the best chart lacks, and another chart is named by, is let go when the best chart's
#: score is this many times that other chart's.
DOMINANT = 2.5
#: The stages a turn says while it builds a chart for a question, in order.
STAGES = ("looking", "reading", "drawing")
_STAGE_TEXT = {"looking": "Looking for the data that answers this…",
               "reading": "Reading the data…",
               "drawing": "Drawing the chart…"}

_W = {"ask": 6.0, "title": 3.0, "keyword": 3.0, "label": 2.0, "id": 1.5, "role": 1.5, "described": 1.5,
      "subtitle": 1.0, "group": 1.0}
#: Fields that name a chart; the others only support a match one of these made.
_NAMING = frozenset({"title", "keyword", "label", "id", "role"})


def _now() -> datetime:
    return datetime.now(UTC)


def state_dir() -> Path:
    from axiom.infra.paths import get_user_state_dir

    return Path(get_user_state_dir())


def enabled() -> bool:
    """Whether the flag is on here (an unreadable flag store keeps the declared default: off)."""
    try:
        from axiom.extensions.builtins.flags.service import FlagService, env_override

        pinned = env_override(FLAG)
        if pinned is not None:
            return pinned == "on"
        return FlagService().resolve_flag(FLAG, node=os.environ.get("AXIOM_NODE") or None) == "on"
    except Exception:  # noqa: BLE001 - the flag store is optional
        return False


def progress(stage: str, since_ms: float) -> dict[str, Any]:
    """One progress event of a chart being built for a question: ``{stage, text, since_ms}``."""
    if stage not in STAGES:
        raise ValueError(f"stage is one of {', '.join(STAGES)}")
    return {"stage": stage, "text": _STAGE_TEXT[stage], "since_ms": max(0, round(since_ms))}


# ---------------------------------------------------------------------------
# Words.
# ---------------------------------------------------------------------------

def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


_STOP = _words("""
a an and are as at be been by can could did do does for from get give had has have how i in is it its
like look me much many my of on or our out over please see so tell that the their them there these this
those to up us was we were what when where which will with would you your during between after before
until till since into than then just also about any some long well time day days today run ran running
went go got get make made let not no morning afternoon evening night
show plot chart graph draw display visualize visualise picture figure compare
""")
#: Words a question uses about a chart that name nothing in it.
_SOFT = _words("move moved moving track tracked tracking change changed vary varied behave behaved "
               "agree agreed happen happened read reading value level trace")
#: Words that ask for a chart no prebuilt one is: a transformation, or another kind.
_TRANSFORM = _words("""
difference differences minus ratio average averaged averages mean median hourly daily weekly monthly
distribution histogram scatter correlation correlate correlated error errors residual residuals
bar bars pie heatmap cumulative derivative rate across every versus vs normalized normalised
""")
_PICTURE = re.compile(
    r"\b(show|plot|chart|graph|draw|display|visuali[sz]e|compare)\b|\blook(ed)?\s+like\b|"
    r"\bhow\s+(did|does|do|well\s+did)\b.*\b(mov|track|chang|var|behav|agree)", re.IGNORECASE)
_NEVER = re.compile(
    r"^\s*(who|whom|whose|why)\b|^\s*what(\s+is|\s+are|\s+was|\s+were|'s)\s+(an?\b|[\w-]+\s*\??\s*$)|"
    r"^\s*(define|explain)\b|\bwhat\s+does\b.*\bmean\b|\bmeaning\s+of\b|\bhow\s+does\b.*\bwork\b",
    re.IGNORECASE)
_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Za-z])(?=\d)(?=\d+[A-Za-z])")
_WORD = re.compile(r"[a-z0-9]+")
_AGAINST = re.compile(r"\b(against|versus|vs\.?)\b", re.IGNORECASE)


def _stem(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is", "as")):
        return word[:-1]
    return word


def _tokens(text: str) -> list[str]:
    """The words of ``text`` that can name something: lower case, singular, no filler."""
    text = _CAMEL.sub(" ", str(text)).replace("'s", " ").replace("’s", " ").lower()
    out: list[str] = []
    for chunk in re.findall(r"[a-z0-9]+(?:[_-][a-z0-9]+)*", text):
        parts = _WORD.findall(chunk)
        for word in ([chunk] if len(parts) > 1 else []) + parts:
            if word in _STOP:
                continue  # before it is made singular: "does" is filler, not a "doe"
            word = _stem(word)
            # One letter names nothing; one digit tells "Pump 1" from "Pump 2".
            if (len(word) > 1 or word.isdigit()) and word not in _STOP and word not in out:
                out.append(word)
    return out


def wants_picture(question: str) -> bool:
    """Whether the question's own words ask to be shown something."""
    if _NEVER.search(question):
        return False
    return bool(_PICTURE.search(question)) or any(t in _TRANSFORM for t in _tokens(question))


# ---------------------------------------------------------------------------
# The day a question names.
# ---------------------------------------------------------------------------

_MONTHS = {m: i + 1 for i, names in enumerate([
    ("january", "jan"), ("february", "feb"), ("march", "mar"), ("april", "apr"), ("may",), ("june", "jun"),
    ("july", "jul"), ("august", "aug"), ("september", "sept", "sep"), ("october", "oct"),
    ("november", "nov"), ("december", "dec")]) for m in names}
_WEEKDAYS = {d: i for i, names in enumerate([
    ("monday", "mon"), ("tuesday", "tue", "tues"), ("wednesday", "wed"), ("thursday", "thu", "thur", "thurs"),
    ("friday", "fri"), ("saturday", "sat"), ("sunday", "sun")]) for d in names}
_MON = "(" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\.?"
_D = r"(\d{1,2})(?:st|nd|rd|th)?"
_Y = r"(?:,?\s+(\d{4}))?"
_JOIN = r"\s*(?:to|through|thru|until|and|-|–)\s*"
_ISO = r"(\d{4}-\d{2}-\d{2})"
_HOUR = r"(\d{1,2})(?::(\d{2}))?(?:\s*(am|pm)\b)?"
_PART = r"(?:\s+in\s+the\s+(morning|afternoon|evening))?"
_DATES: list[tuple[str, re.Pattern[str]]] = [(kind, re.compile(rx, re.IGNORECASE)) for kind, rx in [
    ("iso_range", rf"(?:from\s+|between\s+)?{_ISO}{_JOIN}{_ISO}"),
    ("iso", _ISO),
    ("dm_dm", rf"(?:from\s+|between\s+)?{_D}\s+(?:of\s+)?{_MON}{_JOIN}{_D}\s+(?:of\s+)?{_MON}{_Y}"),
    ("dd_m", rf"(?:from\s+|between\s+|on\s+)?(?:the\s+)?{_D}{_JOIN}(?:the\s+)?{_D}\s+(?:of\s+)?{_MON}{_Y}"),
    ("m_dd", rf"(?:from\s+|between\s+)?{_MON}\s+{_D}{_JOIN}{_D}\b{_Y}"),
    ("d_m", rf"(?:the\s+)?{_D}\s+(?:of\s+)?{_MON}\b{_Y}"),
    ("m_d", rf"{_MON}\s+{_D}\b{_Y}"),
    ("nth", r"\bthe\s+(\d{1,2})(?:st|nd|rd|th)\b"),
    ("yesterday", r"\b(?:the\s+day\s+before\s+yesterday|yesterday)\b"),
    ("weekday", r"\b(?:last|on|this\s+past)\s+(" + "|".join(sorted(_WEEKDAYS, key=len, reverse=True)) + r")\b"),
    ("latest", r"\b(?:the\s+)?(?:last|latest|most\s+recent|previous)\s+"
               r"(?:time(?:\s+(?:we|it|they)\s+(?:ran|run|operated|were\s+running))?|run|day|one|session|operation)\b"),
    ("latest", r"\b(?:the\s+)?(?:last|latest|most\s+recent|previous)\b"),
]]
_WINDOWS = [re.compile(rx, re.IGNORECASE) for rx in [
    rf"\bbetween\s+{_HOUR}\s+and\s+{_HOUR}{_PART}",
    rf"\bfrom\s+{_HOUR}\s+(?:to|until|till)\s+{_HOUR}{_PART}",
    rf"\b{_HOUR}\s*(?:to|-|–)\s*{_HOUR}{_PART}",
]]
#: Words that name a time without saying which: "that period", "then", "earlier", a clock time on
#: its own, an occurrence within the day ("the very first steady condition"). A chart for the
#: group's day would answer something else, so the fast path does not answer.
_UNPINNED = re.compile(
    r"\b(?:that|this|the\s+same|those|these)\s+(?:period|time|window|range|interval|span|stretch|hour|"
    r"minute|moment)s?\b"
    r"|(?<!\band\s)\bthen\b|\bearlier\b|\bago\b"
    r"|\b\d{1,2}:\d{2}\b|\b\d{1,2}\s*(?:am|pm)\b|\b(?:noon|midnight)\b"
    r"|\bthe\s+(?:very\s+)?(?:first|second|third|next|final)\s+(?:[a-z]+\s+){0,3}?"
    r"(?:condition|occurrence|event|time|instance|period|state|start|startup|excursion|transient)s?\b",
    re.IGNORECASE)
#: Words asking for values drawn against the clock: a chart of one figure is not that.
_OVER_TIME = re.compile(
    r"\bas\s+a\s+function\s+of\s+time\b|\bover\s+time\b|\b(?:versus|vs\.?|against)\s+time\b|"
    r"\btime\s+series\b|\bthrough(?:out)?\s+the\s+day\b", re.IGNORECASE)


@dataclass(frozen=True)
class _Said:
    """What a question says about when, before any group's calendar is asked."""

    kind: str = "default"  # default | day | range
    first: tuple[int | None, int | None, int | None] = (None, None, None)  # year, month, day
    last: tuple[int | None, int | None, int | None] = (None, None, None)
    back: int = 0  # days before today (yesterday is 1)
    weekday: int | None = None
    window: tuple[str, str] | None = None
    rest: str = ""  # the question with the day and the window taken out
    stated: bool = False  # whether the question said anything about when
    dayless: bool = False  # it said no day (a clock window may still be said)


def _clock(hour: str, minute: str | None, half: str | None, part: str | None) -> int | None:
    h, m = int(hour), int(minute or 0)
    if h > 24 or m > 59:
        return None
    half = (half or "").lower() or ("pm" if (part or "").lower() in ("afternoon", "evening") else "")
    if half == "pm" and h < 12:
        h += 12
    if half == "am" and h == 12:
        h = 0
    return h * 60 + m


def _said(question: str) -> _Said:
    text = question
    window = None
    for rx in _WINDOWS:
        got = rx.search(text)
        if got is None:
            continue
        h1, m1, a1, h2, m2, a2, part = got.groups()
        # A clock needs saying: "from 9 to 10 September" is two days, not two hours.
        if not (a1 or a2 or m1 or m2 or part):
            continue
        start, end = _clock(h1, m1, a1 or a2, part), _clock(h2, m2, a2 or a1, part)
        if start is None or end is None or end <= start:
            continue
        window = (f"{start // 60:02d}:{start % 60:02d}", f"{end // 60:02d}:{end % 60:02d}")
        text = text[:got.start()] + " " + text[got.end():]
        break
    for kind, rx in _DATES:
        got = rx.search(text)
        if got is None:
            continue
        rest = text[:got.start()] + " " + text[got.end():]
        g = got.groups()
        try:
            if kind == "iso_range":
                a, b = date.fromisoformat(g[0]), date.fromisoformat(g[1])
                return _Said("range", (a.year, a.month, a.day), (b.year, b.month, b.day), window=window,
                             rest=rest, stated=True)
            if kind == "iso":
                a = date.fromisoformat(g[0])
                return _Said("day", (a.year, a.month, a.day), window=window, rest=rest, stated=True)
        except ValueError:
            continue
        year = lambda y: int(y) if y else None  # noqa: E731
        if kind == "dm_dm":
            return _Said("range", (year(g[4]), _MONTHS[g[1].lower()], int(g[0])),
                         (year(g[4]), _MONTHS[g[3].lower()], int(g[2])), window=window, rest=rest, stated=True)
        if kind == "dd_m":
            month = _MONTHS[g[2].lower()]
            return _Said("range", (year(g[3]), month, int(g[0])), (year(g[3]), month, int(g[1])),
                         window=window, rest=rest, stated=True)
        if kind == "m_dd":
            month = _MONTHS[g[0].lower()]
            return _Said("range", (year(g[3]), month, int(g[1])), (year(g[3]), month, int(g[2])),
                         window=window, rest=rest, stated=True)
        if kind == "d_m":
            return _Said("day", (year(g[2]), _MONTHS[g[1].lower()], int(g[0])), window=window, rest=rest, stated=True)
        if kind == "m_d":
            return _Said("day", (year(g[2]), _MONTHS[g[0].lower()], int(g[1])), window=window, rest=rest, stated=True)
        if kind == "nth":
            return _Said("day", (None, None, int(g[0])), window=window, rest=rest, stated=True)
        if kind == "yesterday":
            return _Said("day", back=2 if "before" in got.group(0).lower() else 1, window=window, rest=rest,
                         stated=True)
        if kind == "weekday":
            return _Said("day", weekday=_WEEKDAYS[g[0].lower()], window=window, rest=rest, stated=True)
        return _Said("default", window=window, rest=rest, stated=True)
    return _Said("default", window=window, rest=text, stated=window is not None, dayless=True)


def _pinned(question: str, said: _Said, earlier: Sequence[str]) -> _Said | None:
    """``said`` with a clock window's day taken from the conversation, or None when the question
    names a time that cannot be pinned down (PM-1). Never the group's default day for a named time.

    A clock range said with no day takes the day of the most recent of ``earlier`` (the person's
    earlier turns, oldest first) that names one, read as this module reads a day, and only from
    that one: the reading :mod:`axiom.extensions.builtins.chat.question_window` gives a pre-read.
    """
    if _UNPINNED.search(said.rest):
        return None
    if not (said.window and said.dayless):
        return said
    for turn in reversed(list(earlier)):
        then = _said(turn if isinstance(turn, str) else "")
        if then.dayless:
            continue
        if then.kind == "range" and then.first != then.last:
            return None  # several days: which one?
        return replace(said, kind="day" if then.kind == "range" else then.kind, first=then.first,
                       last=then.last, back=then.back, weekday=then.weekday, dayless=False)
    return None


def _resolve(when: tuple[int | None, int | None, int | None], today: date, have: Sequence[date]) -> date | None:
    """A day said with or without its month and year: the latest such day with readings, else the
    latest such day on the calendar that is not after today."""
    year, month, day = when
    if day is None:
        return None
    if year is not None and month is not None:
        try:
            return date(year, month, day)
        except ValueError:
            return None
    fits = [d for d in have if d.day == day and (month is None or d.month == month) and d <= today]
    if fits:
        return max(fits)
    y, m = today.year, month or today.month
    for _ in range(24):
        try:
            cand = date(y, m, day)
        except ValueError:
            cand = None
        if cand is not None and cand <= today:
            return cand
        if month is None:
            y, m = (y - 1, 12) if m == 1 else (y, m - 1)
        else:
            y -= 1
    return None


def _day_words(d: date) -> str:
    return f"{d.day} {d:%B} {d.year}"


# ---------------------------------------------------------------------------
# The groups a question is matched against, kept.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChartIndex:
    id: str
    title: str
    kind: str
    recipe: str
    placeholder: bool
    weights: Mapping[str, tuple[float, str]]  # token -> (weight, the field it is strongest in)
    title_tokens: frozenset[str]
    asks: tuple[frozenset[str], ...]
    channels: tuple[str, ...]
    same_as: tuple[Any, ...]  # two charts with this equal draw the same picture
    spec: Mapping[str, Any]
    #: What the site calls each channel the chart draws, in drawing order.
    labels: tuple[str, ...] = ()
    #: What names this chart as a whole (PM-2), each the words a question must all say: its
    #: title (its own day left out), its id, each keyword and state, and, when it draws its
    #: channels against the clock, each channel's label and short name, each role's name, and
    #: each word of what a role means. One word of a longer title is not among them.
    names: tuple[frozenset[str], ...] = ()


@dataclass(frozen=True)
class GroupIndex:
    id: str
    name: str
    site: str
    template: str
    timezone: str
    tokens: frozenset[str]
    charts: tuple[ChartIndex, ...]
    days: tuple[date, ...]
    default_day: date | None
    day_picker: bool = True


_lock = threading.Lock()
_kept: dict[str, tuple[Any, tuple[GroupIndex, ...]]] = {}


def clear_cache() -> None:
    with _lock:
        _kept.clear()


def _chart_index(cfg: rg.RoleGroupConfig, template: rg.Template, chart: Mapping[str, Any],
                 graph: Mapping[str, Any]) -> ChartIndex:
    weights: dict[str, tuple[float, str]] = {}

    def add(text: Any, fld: str) -> None:
        for tok in _tokens(str(text or "")):
            if _W[fld] > weights.get(tok, (0.0, ""))[0]:
                weights[tok] = (_W[fld], fld)

    roles = [str(r) for r in [*(chart.get("roles") or []), *(chart.get("estimates") or []),
                              *([chart["of"]] if chart.get("of") else [])]]
    chans = [ch for r in roles for ch in cfg.roles.get(r) or []]
    add(chart.get("title"), "title")
    for word in chart.get("keywords") or []:
        add(word, "keyword")
    add(str(chart["id"]).replace("-", " "), "id")
    add(chart.get("label"), "label")
    for ch in chans:
        add(ch.label, "label")
        add(ch.channel, "label")
    for state in chart.get("states") or []:
        add(state.get("name"), "label")
    for role in roles:
        add(role.replace("_", " "), "role")
        add(template.roles.get(role), "described")
    add(chart.get("subtitle"), "subtitle")
    recipe = str(chart.get("recipe") or "series")
    placeholder = bool(graph.get("placeholder"))
    names: list[frozenset[str]] = []

    def name(text: Any, *, rest: bool = False) -> None:
        words = frozenset(_tokens(_said(str(text or "")).rest if rest else str(text or "")))
        if words and words not in names:
            names.append(words)

    name(chart.get("title"), rest=True)
    name(str(chart["id"]).replace("-", " "))
    for word in chart.get("keywords") or []:
        name(word)
    for state in chart.get("states") or []:
        name(state.get("name"))
    # A chart that turns its channels into one figure, a state band or a bar reads them; it does
    # not draw them, so they do not name it.
    if recipe == "series" or (placeholder and str(graph.get("kind") or "") in rg.KINDS_OF["series"]):
        name(chart.get("label"))
        for ch in chans:
            name(ch.label)
            name(ch.channel)
        for role in roles:
            name(role.replace("_", " "))
            for word in _tokens(str(template.roles.get(role) or "")):
                name(word)
    same = ((cfg.site, template.id, chart["id"]) if placeholder else
            (cfg.site, recipe, tuple(sorted(ch.ref for ch in chans)),
             str((chart.get("where") or {}).get("role") or "")))
    return ChartIndex(
        id=str(chart["id"]), title=str(chart.get("title") or chart["id"]), kind=str(graph.get("kind") or ""),
        recipe=recipe, placeholder=placeholder, weights=weights,
        title_tokens=frozenset(_tokens(str(chart.get("title") or ""))),
        asks=tuple(frozenset(_tokens(a)) for a in chart.get("asks") or [] if _tokens(a)),
        channels=tuple(dict.fromkeys(ch.channel for ch in chans)), same_as=same, spec=graph["spec"],
        labels=tuple(dict.fromkeys(ch.label for ch in chans)), names=tuple(names))


def _group_index(cfg: rg.RoleGroupConfig) -> GroupIndex | None:
    try:
        doc = rg.build_group(cfg)
        template = rg._template_of(cfg)  # noqa: SLF001 - the same template the group was built from
    except rg.RoleGroupError:
        return None  # not offered on the Charts page either
    by_id = {str(g["spec"]["data"]["verb"]["params"]["chart"]): g for g in doc["graphs"]}
    charts = tuple(_chart_index(cfg, template, c, by_id[str(c["id"])])
                   for c in template.charts if str(c["id"]) in by_id)
    return GroupIndex(
        id=str(doc["id"]), name=str(doc["name"]), site=cfg.site, template=template.id, timezone=cfg.timezone,
        tokens=frozenset(_tokens(template.name)), charts=charts,
        days=tuple(date.fromisoformat(d["date"]) for d in doc.get("days") or []),
        default_day=date.fromisoformat(doc["default_day"]) if doc.get("default_day") else None,
        day_picker=bool(doc.get("day_picker", True)))


def index(state: Path, *, principal: str) -> tuple[GroupIndex, ...]:
    """The role groups ``principal`` sees in the Charts navigation, ready to match against.

    The same authority as the group listing (``charts.prebuilt_groups``): somebody signed in sees
    the groups of the sites they may read (:mod:`.site_bound`), and nobody else sees any. A group its site hides from the
    navigation is left out: a chart nobody was shown is not volunteered in an answer. Kept until
    a registration or a template changes, and for the hour the day list is kept.
    """
    if not str(principal or "").strip():
        return ()
    root = Path(state).joinpath(*rg.CONFIG_DIR)
    try:
        stamp: list[Any] = [(p.name, p.stat().st_mtime_ns) for p in sorted(root.glob("*.json"))]
    except OSError:
        stamp = []
    stamp.append(rg._now().strftime("%Y-%m-%dT%H"))  # noqa: SLF001 - the day list's own hour
    key = str(Path(state))
    with _lock:
        got = _kept.get(key)
    if got is None or got[0] != stamp:
        # Kept for the node, not for whoever asked first: every registered group is indexed, and
        # which of them this caller may read is asked on each call, below.
        groups = tuple(g for g in (_group_index(cfg) for cfg in rg.registered_on_node(Path(state))
                                   if cfg.visibility != "hidden") if g is not None)
        got = (stamp, groups)
        with _lock:
            _kept[key] = got
    from .site_bound import reads

    return tuple(g for g in got[1] if reads(g.site))


# ---------------------------------------------------------------------------
# The match.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Match:
    """What a question asks for. ``outcome`` is ``chart`` (draw it), ``choice`` (two fit: ask
    which, in ``sentence``) or ``no_readings`` (the day has none: ``sentence`` names ``nearest``)."""

    outcome: str
    group: str
    group_name: str
    site: str
    template: str
    chart: str
    title: str
    kind: str = ""
    day: str | None = None
    start: str | None = None
    end: str | None = None
    window: str = ""
    confidence: float = 0.0
    why: str = ""
    sentence: str = ""
    offer: str = ""
    nearest: tuple[str, ...] = ()
    options: tuple[dict[str, str], ...] = ()
    placeholder: bool = False
    channels: tuple[str, ...] = ()
    timezone: str = "UTC"
    spec: Mapping[str, Any] = field(default_factory=dict, compare=False, repr=False)

    def params(self) -> dict[str, str]:
        """The parameters the group's verb (``charts.role_data``) draws this chart with."""
        out = {"site": self.site, "template": self.template, "chart": self.chart}
        if self.start and self.end:
            return {**out, "from": self.start, "to": self.end}
        return {**out, "day": str(self.day)}

    def when(self) -> str:
        """The stretch in words: a day, a day and its window, or a range."""
        if self.day:
            words = _day_words(date.fromisoformat(self.day))
            return f"{words}, {self.window.replace('/', ' to ')}" if self.window else words
        a, b = date.fromisoformat(str(self.start)[:10]), date.fromisoformat(str(self.end)[:10])
        return f"{a.day}{'' if (a.month, a.year) == (b.month, b.year) else f' {a:%B}'}" \
               f"{'' if a.year == b.year else f' {a.year}'} to {_day_words(b)}"


@dataclass
class _Scored:
    group: GroupIndex
    chart: ChartIndex
    score: float = 0.0
    evidence: float = 0.0
    hits: dict[str, str] = field(default_factory=dict)  # token -> field
    asked: bool = False
    ask_hit: bool = False  # an ask of the template is said, of one word or several
    loose: int = 0  # words of its title the question did not say
    group_hits: int = 0  # words of the question that are in its group's name and not in the chart


def _score(q: Sequence[str], groups: Sequence[GroupIndex]) -> list[_Scored]:
    charts = [(g, c) for g in groups for c in g.charts]
    if not charts:
        return []
    seen: dict[str, int] = {}
    for _g, c in charts:
        for tok in c.weights:
            seen[tok] = seen.get(tok, 0) + 1
    asked = set(q)
    out: list[_Scored] = []
    for g, c in charts:
        s = _Scored(g, c)
        for tok in q:
            got = c.weights.get(tok)
            if got is None:
                continue
            gain = got[0] * (1.0 + math.log(len(charts) / seen[tok]))
            s.evidence += gain
            s.hits[tok] = got[1]
        best_ask, words = max(((len(a & asked) / len(a), len(a)) for a in c.asks), default=(0.0, 0))
        if best_ask >= 0.75:
            # A phrase of several words is how the chart is asked for; one word is a keyword.
            s.asked = words > 1
            s.ask_hit = True
            s.evidence += _W["ask"] * best_ask
            s.hits["(as the template says it is asked)"] = "ask"
        if not s.hits:
            continue
        s.score = s.evidence
        s.loose = len(c.title_tokens - asked)
        # The group's name supports a chart the question already named.
        for tok in q:
            if tok in g.tokens and tok not in c.weights:
                s.score += _W["group"]
                s.group_hits += 1
                s.hits[tok] = "group"
        out.append(s)
    # A chart asked for as its template says is asked for comes before one the words only name.
    out.sort(key=lambda s: (not s.asked, -s.score))
    return out


def _near(ranked: Sequence[_Scored]) -> list[_Scored]:
    """The charts within the margin of the best, asked for as it was."""
    best = ranked[0]
    floor = best.score - MARGIN * abs(best.score)
    return [s for s in ranked if s.score >= floor and s.asked == best.asked]


def _ties(ranked: Sequence[_Scored]) -> list[_Scored]:
    """The charts that fit as well as the best: within the margin, and as plain. Of charts the
    question names equally, the one whose title says nothing more is the one asked for."""
    near = _near(ranked)
    # A group the question names is the group meant.
    named = max(s.group_hits for s in near)
    near = [s for s in near if s.group_hits == named]
    plain = min(s.loose for s in near)
    return [s for s in near if s.loose == plain]


def match(question: str, groups: Sequence[GroupIndex], *, now: datetime | None = None,
          earlier: Sequence[str] = ()) -> Match | None:
    """The prebuilt chart ``question`` asks for among ``groups``, or None. Reads nothing.

    ``earlier`` is the person's earlier turns, oldest first: a clock range said with no day takes
    its day from them (:func:`_pinned`).
    """
    if not groups or not question or _NEVER.search(question):
        return None
    said = _pinned(question, _said(question), earlier)
    if said is None:
        return None
    return _match_said(question, said, groups, now)


#: What joins two things asked for in one question: "power and temperature", "power, rods".
_BOTH = re.compile(r"\s*(?:,\s*(?:and\s+)?|\band\b|&|\bplus\b)\s*", re.IGNORECASE)


def matches(question: str, groups: Sequence[GroupIndex], *, now: datetime | None = None,
            earlier: Sequence[str] = ()) -> tuple[Match, ...]:
    """Every prebuilt chart ``question`` asks for: one, or one per part of "this and that". Reads nothing.

    Each part joined by "and" (or a comma) is matched on its own, with the day said once for all of them: "flow and inlet
    temperature on 30 September" is two charts. Every part must be a chart, and the charts
    distinct; a part that is a choice between two takes the one in a group another part chose.
    Otherwise the question is one chart or none, as :func:`match` says: a wrong picture is worse
    than none.
    """
    if not groups or not question or _NEVER.search(question):
        return ()
    said = _pinned(question, _said(question), earlier)
    if said is None:
        return ()
    one = _match_said(question, said, groups, now)
    several = _parts(question, said, groups, now)
    if several and not (one is not None and one.outcome == "chart" and _covers(one, said)):
        return several
    return (one,) if one is not None else ()


def _covers(m: Match, said: _Said) -> bool:
    """Whether one chart's own words reach every part of "this and that": "the twin and the
    measured power" is the one chart that draws both, not two."""
    named = {part.split(" (")[0] for part in m.why.split("; ") if " (group)" not in part}
    return all(named & set(_tokens(p)) for p in _BOTH.split(said.rest) if _tokens(p))


def _parts(question: str, said: _Said, groups: Sequence[GroupIndex], now: datetime | None) -> tuple[Match, ...]:
    """One chart per part of "this and that", or nothing when any part is not a chart of its own."""
    parts = [p for p in _BOTH.split(said.rest) if _tokens(p)]
    if not 2 <= len(parts) <= 4:
        return ()
    # "inlet and outlet temperatures": a lone word shares the last part's noun.
    head = _tokens(parts[-1])
    if len(head) >= 2:
        parts = [f"{p} {parts[-1].split()[-1]}" if len(_tokens(p)) == 1 else p for p in parts]
    found = [_match_said(question, replace(said, rest=p), groups, now) for p in parts]
    if any(m is None or m.outcome == "no_readings" for m in found):
        return ()
    groups_chosen = {m.group for m in found if m.outcome == "chart"}
    out: list[Match] = []
    for m, part in zip(found, parts, strict=True):
        if m.outcome == "choice":
            pick = next((o for o in m.options if o["group"] in groups_chosen), None)
            if pick is None:
                return ()
            m = _match_said(question, replace(said, rest=f"{part} {pick['group_name']}"), groups, now)
            if m is None or m.outcome != "chart" or (m.group, m.chart) != (pick["group"], pick["chart"]):
                return ()
        out.append(m)
    # Two parts that name one chart ask for that chart once.
    seen: set[tuple[str, str]] = set()
    return tuple(m for m in out if (m.group, m.chart) not in seen and not seen.add((m.group, m.chart)))


def _named(s: _Scored, words: set[str]) -> bool:
    """Whether the question asks for what this chart shows (PM-2): one of its asks, or one of its
    names said as a whole. One word of its title is not enough."""
    return s.asked or s.ask_hit or any(n <= words for n in s.chart.names)


def _match_said(question: str, said: _Said, groups: Sequence[GroupIndex], now: datetime | None) -> Match | None:
    over_time = bool(_OVER_TIME.search(said.rest))
    if over_time:
        said = replace(said, rest=_OVER_TIME.sub(" ", said.rest))
    q = _tokens(said.rest)
    if not q:
        return None
    ranked = _score(q, groups)
    if not ranked:
        return None
    asked_for = set(q)
    candidates = [s for s in ranked if _named(s, asked_for)]
    if not candidates:
        return None
    tied = _ties(candidates)
    best = tied[0]
    # The same picture in another group is the same answer: the group the question names has it.
    twins = [s for s in candidates if s.chart.same_as == best.chart.same_as and s.asked == best.asked]
    words = set(q)
    said_group = max(twins, key=lambda s: len(words & s.group.tokens))
    if len(words & said_group.group.tokens) > len(words & best.group.tokens):
        tied = [said_group, *(s for s in tied if s.chart.same_as != best.chart.same_as)]
        best = said_group
    named = {tok for s in ranked for tok, fld in s.hits.items() if fld != "group"}
    # It asks for something no prebuilt chart is: a transformation, however the chart is asked for.
    if any(t in _TRANSFORM and t not in best.chart.weights for t in q):
        return None
    # It asks for values against the clock, and this chart draws one figure for the stretch.
    if over_time and best.chart.recipe not in rg.REPLAYED:
        return None
    if not best.asked:
        mine = set(best.hits)
        # It names what this chart does not hold.
        # A word this chart lacks and another is named by: two things are asked for, unless this
        # chart is named far more than that one (a word in passing). A description or a subtitle
        # names no chart, and "against" is weighed below, side by side.
        for tok in q:
            if tok in mine or tok in _SOFT or _AGAINST.fullmatch(tok):
                continue
            rival = max((s.score for s in ranked if s.hits.get(tok) in _NAMING), default=0.0)
            if rival and best.score < DOMINANT * rival:
                return None
        fields = {fld for fld in best.hits.values()}
        unexplained = [t for t in q if t not in named and t not in best.group.tokens and t not in _SOFT]
        if not fields & _NAMING and unexplained:
            return None  # a role's description alone, in a question about something else
        if len(unexplained) > len([t for t in best.hits if t in q]):
            return None
        sides = _AGAINST.split(said.rest)
        if len(sides) >= 3:
            # One thing against another is this chart only when each side is, on its own.
            for side in (sides[0], sides[-1]):
                part = _score(_tokens(side), groups)
                if part and not any(s.chart.same_as == best.chart.same_as for s in _near(part)):
                    return None
    confidence = round(min(1.0, best.evidence / 6.0), 2)
    stated = said.stated or bool(_PICTURE.search(question))
    if confidence < (THRESHOLD if stated or best.asked else THRESHOLD_BARE):
        return None
    pictures = {s.chart.same_as for s in tied}
    why = "; ".join(f"{tok} ({fld})" for tok, fld in best.hits.items())
    if len(pictures) > 2:
        return None
    if len(pictures) == 2:
        other = next(s for s in tied if s.chart.same_as != best.chart.same_as)
        return _choice(best, other, confidence, why)
    return _on_its_day(best, said, confidence, why, now or _now())


def _base(s: _Scored, confidence: float, why: str) -> dict[str, Any]:
    g, c = s.group, s.chart
    return {"group": g.id, "group_name": g.name, "site": g.site, "template": g.template, "chart": c.id,
            "title": c.title, "kind": c.kind, "confidence": confidence, "why": why,
            "placeholder": c.placeholder, "channels": c.channels, "timezone": g.timezone, "spec": c.spec}


def _choice(a: _Scored, b: _Scored, confidence: float, why: str) -> Match:
    def one(s: _Scored) -> str:
        return f"{s.chart.title} in {s.group.name}"

    if a.group.id == b.group.id:
        sentence = f"Two charts in {a.group.name} fit: {a.chart.title} or {b.chart.title}. Which one?"
    else:
        sentence = f"Two charts fit: {one(a)}, or {one(b)}. Which one?"
    return Match("choice", **_base(a, confidence, why), sentence=sentence,
                 options=tuple({"group": s.group.id, "chart": s.chart.id, "title": s.chart.title,
                                "group_name": s.group.name} for s in (a, b)))


def _on_its_day(s: _Scored, said: _Said, confidence: float, why: str, now: datetime) -> Match:
    from zoneinfo import ZoneInfo

    g = s.group
    today = now.astimezone(ZoneInfo(g.timezone)).date()
    have = g.days
    base = _base(s, confidence, why)

    def none_on(words: str, around: date) -> Match:
        near = tuple(d.isoformat() for d in sorted(sorted(have, key=lambda d: abs((d - around).days))[:2]))
        named = " and ".join(_day_words(date.fromisoformat(d)) for d in near)
        tail = (f" The nearest day{'s' if len(near) > 1 else ''} with readings "
                f"{'are' if len(near) > 1 else 'is'} {named}.") if near else ""
        return Match("no_readings", **base, nearest=near,
                     sentence=f"There are no readings for {words} in {g.name}.{tail}")

    if said.kind == "range":
        a, b = _resolve(said.first, today, have), _resolve(said.last, today, have)
        if a is not None and b is not None and b < a and said.first[0] is None:
            a = _resolve((b.year - (1 if said.first[1] and said.first[1] > b.month else 0),
                          said.first[1] or b.month, said.first[2]), today, have)
        if a is None or b is None or b < a:
            return none_on("those days", today)
        if a == b:
            day: date | None = a
        elif s.chart.placeholder or (b - a).days + 1 > rg.MAX_RANGE_DAYS:
            # The chart is drawn for one day: the first, and the rest is offered.
            return _one_day(s, a, said, base, have, none_on,
                            offer=f"It is drawn for {_day_words(a)}; ask for another day up to {_day_words(b)}.")
        else:
            if g.day_picker and not any(a <= d <= b for d in have):
                return none_on(f"{_day_words(a)} to {_day_words(b)}", a)
            return Match("chart", **base, start=a.isoformat(), end=b.isoformat())
    elif said.kind == "day":
        if said.back:
            day = today - timedelta(days=said.back)
        elif said.weekday is not None:
            day = today - timedelta(days=(today.weekday() - said.weekday - 1) % 7 + 1)
        else:
            day = _resolve(said.first, today, have)
        if day is None:
            return none_on("that day", today)
    else:
        day = g.default_day
        if day is None:
            return none_on("any day", today)
    return _one_day(s, day, said, base, have, none_on)


def _one_day(s: _Scored, day: date, said: _Said, base: dict[str, Any], have: Sequence[date], none_on: Any,
             *, offer: str = "") -> Match:
    if s.group.day_picker and have and day not in have:
        return none_on(_day_words(day), day)
    if said.window:
        a, b = said.window
        return Match("chart", **base, day=day.isoformat(), window=f"{a}/{b}", offer=offer,
                     start=f"{day.isoformat()}T{a}", end=f"{day.isoformat()}T{b}")
    return Match("chart", **base, day=day.isoformat(), offer=offer)


def for_question(question: str, *, principal: str, now: datetime | None = None,
                 earlier: Sequence[str] = ()) -> Match | None:
    """:func:`match` against the groups ``principal`` sees on this node."""
    return match(question, index(state_dir(), principal=principal), now=now or _now(), earlier=earlier)


def all_for_question(question: str, *, principal: str, now: datetime | None = None,
                     earlier: Sequence[str] = ()) -> tuple[Match, ...]:
    """:func:`matches` against the groups ``principal`` sees on this node."""
    return matches(question, index(state_dir(), principal=principal), now=now or _now(), earlier=earlier)


def drawn(*found: Match) -> str:
    """One line saying which prebuilt charts an answer drew, from which group, for which stretch
    (PM-3), so a wrong match is plain to the person: "Drawn from Loop day · Site A: Level, for 10
    September 2026, 08:00 to 10:00." Charts of one group are named under it once."""
    by_group: dict[str, list[Match]] = {}
    for m in found:
        if m.outcome == "chart":
            by_group.setdefault(m.group_name, []).append(m)
    parts = []
    for name, ms in by_group.items():
        whens = {m.when() for m in ms}
        if len(whens) == 1:
            charts = " and ".join(m.title for m in ms)
            parts.append(f"{name}: {charts}, for {whens.pop()}")
        else:
            parts.append(f"{name}: " + "; ".join(f"{m.title}, for {m.when()}" for m in ms))
    return f"Drawn from {'; '.join(parts)}." if parts else ""


# ---------------------------------------------------------------------------
# What the answer carries.
# ---------------------------------------------------------------------------


def block(m: Match, question: str = "") -> dict[str, Any]:
    """The answer's chart block for a matched chart: the block a page already draws, whose one
    suggestion reads the group's own verb, and ``prebuilt`` naming the chart it is."""
    from axiom.extensions.builtins.scidisplay import suggest as sg

    spec = copy.deepcopy(dict(m.spec))
    data = spec.pop("data")
    data["verb"]["params"] = m.params()
    key = sg._digest(data)  # noqa: SLF001 - the block's own digest of its data
    ref: dict[str, Any] = {"group": m.group, "group_name": m.group_name, "site": m.site, "template": m.template,
                           "chart": m.chart, "title": m.title, "day": m.day, "window": m.window}
    if m.start and m.end:
        ref.update({"from": m.start, "to": m.end})
    if m.offer:
        ref["offer"] = m.offer
    if m.placeholder:
        ref["placeholder"] = True
    kind = str(spec.get("kind") or m.kind)
    return {
        "kind": "chart_suggestions", "schema": sg.BLOCK_SCHEMA, "question": question,
        "profile": {"form": "prebuilt"}, "intents": [],
        "suggestions": [{"id": kind, "kind": kind, "label": m.title, "reason": f"the prebuilt chart in {m.group_name}",
                         "spec": spec, "data": key}],
        "more": [], "invalid": [], "datasets": {key: data},
        "source": {"verbs": [rg.VERB], "sites": [m.site]},
        "prebuilt": ref,
    }


@dataclass(frozen=True)
class Facts:
    """What a matched chart shows, read once: one sentence, the same as rows, and the note a model is handed."""

    sentence: str
    prompt: str
    rows: tuple[dict[str, Any], ...] = ()
    ok: bool = True


def _clock_of(x: Any, many_days: bool) -> str:
    try:
        return datetime.fromisoformat(str(x)).strftime("%d %b %H:%M" if many_days else "%H:%M")
    except ValueError:
        return str(x)


def _rows(data: Mapping[str, Any], many_days: bool) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for s in data.get("series") or []:
        ys, xs = list(s.get("y") or []), list(s.get("x") or [])
        row: dict[str, Any] = {"name": str(s.get("name") or ""), "unit": str(s.get("unit") or "")}
        if s.get("levels"):
            levels = list(s["levels"])
            held = [levels[int(y)] for y in ys if y is not None]
            row["states"] = {name: round(held.count(name) / len(held), 3) for name in levels} if held else {}
        elif xs and len(xs) == len(ys) and any(isinstance(x, str) and x[:4].isdigit() for x in xs):
            got = [(i, y) for i, y in enumerate(ys) if isinstance(y, int | float)]
            if not got:
                continue
            hi, lo = max(got, key=lambda p: (p[1], -p[0])), min(got, key=lambda p: (p[1], p[0]))
            row.update({"max": hi[1], "max_at": _clock_of(xs[hi[0]], many_days), "min": lo[1],
                        "min_at": _clock_of(xs[lo[0]], many_days), "first": got[0][1], "last": got[-1][1]})
            low, high = s.get("low") or [], s.get("high") or []
            if len(low) == len(ys) and len(high) == len(ys) and low[hi[0]] is not None and high[hi[0]] is not None:
                row["max_plus_minus"] = round((high[hi[0]] - low[hi[0]]) / 2.0, 4)
        elif xs and len(xs) == len(ys):
            row["values"] = {str(x): y for x, y in zip(xs, ys, strict=False)}
        elif ys:
            row["value"] = ys[0]
        else:
            continue
        rows.append(row)
    return rows


def _reader_of(values: Sequence[Any], unit: str) -> Callable[[Any], str]:
    """How values of one series are said: each at its own SI prefix, as a reader writes it.

    The platform's one rule for a number in words (``scidisplay.numeric_format.format_quantity``):
    908 kW and 100 µW in one sentence, about three significant figures, the unit's reading
    spelling (``degC`` is °C), and never scientific notation where a prefix fits. An axis shares
    one prefix across its ticks; a sentence says each value on its own. ``values`` is kept for
    callers that name the series' values; no shared scale is taken from them.
    """
    from axiom.extensions.builtins.scidisplay.numeric_format import format_quantity, spoken_number
    from axiom.extensions.builtins.scidisplay.units import declared

    del values

    def say(v: Any) -> str:
        if not isinstance(v, int | float) or isinstance(v, bool):
            return "no reading" if v is None else str(v)
        return format_quantity(v, unit) if declared(unit) else spoken_number(float(v))

    return say


def _say(row: Mapping[str, Any]) -> str:
    said = _reader_of([row.get(k) for k in ("max", "min", "value", "first", "last")]
                 + list((row.get("values") or {}).values()), str(row.get("unit") or ""))
    if "states" in row:
        parts = [f"{name} {share:.0%}" for name, share in row["states"].items() if share]
        return f"{row['name']}: {', '.join(parts)} of the readings" if parts else f"{row['name']}: no readings"
    if "values" in row:
        return ", ".join(f"{k} {'no reading' if v is None else said(v)}" for k, v in row["values"].items())
    if "value" in row:
        return f"{row['name']}: {'no value' if row['value'] is None else said(row['value'])}"
    band = f" (plus or minus {said(row['max_plus_minus'])})" if row.get("max_plus_minus") is not None else ""
    n = row.get("left_out")
    left = (f" ({n} reading{'' if n == 1 else 's'} marked bad left out)" if n else "")
    return (f"{row['name']} peaked at {said(row['max'])} at {row['max_at']}{band} "
            f"and was lowest at {said(row['min'])} at {row['min_at']}{left}")


def _from_readings(m: Match, rows: list[dict[str, Any]], state: Path | None) -> None:
    """Put each row's peak and lowest value as the readings say them, not the drawing.

    The drawing is bucket means: its highest point is the highest mean, at the bucket's time.
    A peak is one reading, so it is read again as each bucket's maximum (and minimum) over the
    readings not marked bad (``role_groups.extremes``). A row the read cannot reach keeps what
    the drawing says.
    """
    if not any("max" in r for r in rows):
        return
    try:
        found = rg.extremes(m.params(), state_dir=Path(state) if state else state_dir())
    except (rg.RoleGroupError, OSError, ValueError):
        return
    many_days = not m.day
    for row in rows:
        got = found.get(row.get("name") or "")
        if "max" not in row or not got:
            continue
        row.update({"max": got["max"], "max_at": _clock_of(got["max_at"], many_days),
                    "min": got["min"], "min_at": _clock_of(got["min_at"], many_days)})
        row.pop("max_plus_minus", None)
        if got.get("left_out"):
            row["left_out"] = got["left_out"]


def facts(m: Match, state: Path | None = None) -> Facts:
    """Read the matched chart's data (gold, through the group's own source) and say what it shows."""
    head = f"{m.title}, {m.when()} ({m.group_name})"
    try:
        data = rg.resolve_data(m.params(), state_dir=Path(state) if state else state_dir())
    except (rg.RoleGroupError, OSError, ValueError) as exc:
        sentence = f"{head}: {str(exc).rstrip('.')}."
        return Facts(sentence, _prompt(m, sentence, ()), (), ok=False)
    if data.get("placeholder"):
        sentence = f"{m.title} ({m.group_name}) is not drawn yet. {str(data['placeholder']).rstrip('.')}."
        return Facts(sentence, _prompt(m, sentence, ()), (), ok=False)
    rows = _rows(data, many_days=not m.day)
    _from_readings(m, rows, state)
    said = [_say(r) for r in rows[:4]]
    more = f"; and {len(rows) - 4} more" if len(rows) > 4 else ""
    sentence = f"{head}: {'; '.join(said)}{more}." if said else f"{head}: no readings."
    if m.offer:
        sentence = f"{sentence} {m.offer}"
    notes = tuple(str(n) for n in data.get("notes") or [])
    return Facts(sentence, _prompt(m, sentence, notes), tuple(rows))


def _prompt(m: Match, sentence: str, notes: Sequence[str]) -> str:
    extra = "".join(f"\n- {n}" for n in notes)
    return ("\n\n--- THE CHART WITH THIS ANSWER ---\n"
            f"The chart \"{m.title}\" from the prebuilt group \"{m.group_name}\" for {m.when()} is already shown "
            "to the person, above your answer, drawn from the site's served data. Answer in one to three plain "
            "sentences from these facts. Never say you cannot show a chart, do not describe how to make one, and "
            "do not call a tool to read the same data again.\n"
            f"Facts read from the chart: {sentence}{extra}")


def note(m: Match) -> str:
    """What a model is told when the match is not a chart: the choice to put, or the day with no readings."""
    if m.outcome == "choice":
        return ("\n\n--- A CHART FOR THIS QUESTION ---\n"
                f"Two prebuilt charts fit this question equally. Ask the person which one, in one line: {m.sentence}")
    return ("\n\n--- A CHART FOR THIS QUESTION ---\n"
            f"The prebuilt chart \"{m.title}\" answers this, but not for the day asked. Say this plainly and offer "
            f"the days named; do not invent readings: {m.sentence}")


def same_data(channels: Sequence[str], args: Any) -> bool:
    """Whether a data read's arguments name a channel the matched chart already draws."""
    import json

    try:
        text = json.dumps(args, default=str).lower()
    except (TypeError, ValueError):
        return False
    return any(re.search(rf"(?<![a-z0-9_]){re.escape(ch.lower())}(?![a-z0-9_])", text) for ch in channels if ch)


__all__ = [
    "BUDGET_S", "FLAG", "STAGES", "THRESHOLD", "ChartIndex", "Facts", "GroupIndex", "Match", "block",
    "clear_cache", "drawn", "enabled", "facts", "for_question", "index", "match", "note", "progress", "same_data",
    "state_dir", "wants_picture",
]
