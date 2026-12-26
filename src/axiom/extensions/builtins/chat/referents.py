# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""What "this", "that" and "the previous one" point to, decided before the model, and said.

A person in a conversation points: "this window", "the previous one", "same period", "an hour
earlier", "broaden it", "zoom in", "with that definition". Left to the model, the pointer was lost
between turns and the reads fell back to today (seen on a production node, 2026-12-09 and
2026-12-16). This module resolves the pointer deterministically, from three things only:

1. the message's words, matched against a closed table of reference forms kept in data
   (``referent_phrases.toml``; :func:`load_table` takes more), each naming an operation;
2. what the person is looking at (the request's ``view_context``: the selection, the chart they
   last touched at its current zoom, the focused chart, the charts in the conversation);
3. what earlier answers showed (the conversation's :class:`~.subject_log.SubjectLog`).

The priority is fixed: an explicit selection, then the chart last touched (with its zoom), then the
focused chart, then the most recent subject an answer showed, then earlier ones by ordinal. Words
in the message that name a day, a clock range or a channel always win over the subject's. Two
candidates closer than :data:`MARGIN` are a question to the person with the candidates as choices,
and nothing is read until they pick (:attr:`Resolution.clarify`).

The result, a :class:`Resolution`, becomes a compact facts block for the prompt
(:meth:`Resolution.facts`), the defaults for the data tools' arguments (:func:`apply_tool_defaults`),
the turn's own reads (:func:`subject_calls`), and the answer's first line (:meth:`Resolution.lead`).
Nothing here reads data, and a subject never holds a reading.
"""

from __future__ import annotations

import re
import tomllib
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from functools import lru_cache
from pathlib import Path
from typing import Any

PHRASES_FILE = Path(__file__).with_name("referent_phrases.toml")

#: What a subject is.
KINDS = ("chart", "table", "stats_result", "window", "definition", "answer")
#: Every key a stored subject may carry: the parameters of what was shown and a label, never a reading.
SUBJECT_FIELDS = frozenset({
    "id", "kind", "source", "label", "channels", "site", "window", "whole", "value_range", "params", "key",
    "turn",
})
#: Parameters a subject keeps (a statistic's name, a typed rule, a table's verb and bucket).
PARAM_KEYS = ("fn", "rule", "verb", "bucket", "message")
#: Two candidates closer than this are asked about, never picked between.
MARGIN = 0.05
#: How strongly each place points at a subject (design item 3's priority order).
SCORE = {"selection": 1.0, "chosen": 0.95, "touched": 0.9, "in_view": 0.8, "focus": 0.8, "latest": 0.75,
         "answer": 0.7, "on_screen": 0.6}
#: The words the answer's first line uses for where a subject came from.
SOURCE_WORDS = {"selection": "as you selected", "chosen": "as you chose", "last_touched": "as on your chart",
                "focus": "as on your chart", "on_screen": "as on your chart", "typed": "as you said",
                "answer": "as in the answer above"}

#: A rule a person types is kept to this many characters.
RULE_CHARS = 240
_NUMBERS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "twelve": 12}
_FNS = (("standard deviation", "std"), ("std", "std"), ("average", "mean"), ("mean", "mean"),
        ("median", "median"), ("max", "max"), ("peak", "max"), ("highest", "max"), ("min", "min"),
        ("lowest", "min"), ("range", "range"), ("count", "count"), ("sum", "sum"), ("total", "sum"))
#: A pure "this"/"that" only points at a subject when the message is about something shown.
_ABOUT_DATA = re.compile(
    r"\b(?:peak(?:ed|s)?|max(?:imum)?|min(?:imum)?|highest|lowest|average|median|range|std|deviation|"
    r"values?|readings?|data|chart|graph|plot|window|period|time|trend|show|draw|zoom|when|level|one|"
    r"statistics|stats|series|span|stretch|interval|view|figure|numbers)\b|\bthe\s+mean\b|\bmean\s+(?:value|of)\b",
    re.I,
)


def new_id() -> str:
    return uuid.uuid4().hex[:12]


# ---- subjects ---------------------------------------------------------------------------------


def _window(value: Any, zone: tzinfo | None = None) -> dict[str, str] | None:
    if not isinstance(value, dict) or not value.get("from") or not value.get("to"):
        return None
    out = {"from": str(value["from"]), "to": str(value["to"])}
    z = value.get("zone") or (_zone_key(zone) if zone else "")
    if z:
        out["zone"] = str(z)
    return out


def _zone_key(zone: tzinfo | None) -> str:
    return str(getattr(zone, "key", None) or zone or "")


@dataclass
class Subject:
    """A structured referent: what was shown, never what it read."""

    kind: str = "chart"
    #: ``selection``, ``last_touched``, ``focus``, ``on_screen``, ``chosen``, ``answer:<turn>``, ``typed:<turn>``
    source: str = ""
    channels: list[str] = field(default_factory=list)
    site: str = ""
    #: ``{"from", "to", "zone"}``, instants in UTC and the clock they are read on
    window: dict[str, str] | None = None
    #: the whole stretch a chart was drawn over, when ``window`` is a zoom into it
    whole: dict[str, str] | None = None
    #: the value axis's zoom, by unit: ``{"W": [lo, hi]}``
    value_range: dict[str, list[float]] | None = None
    params: dict[str, Any] = field(default_factory=dict)
    #: the chart's key on the page, when it is on screen
    key: str = ""
    turn: int = 0
    label: str = ""
    id: str = field(default_factory=new_id)

    def same_as(self, other: Subject) -> bool:
        a, b = self.window or {}, other.window or {}
        return (sorted(self.channels) == sorted(other.channels) and (self.site or "") == (other.site or "")
                and a.get("from") == b.get("from") and a.get("to") == b.get("to")
                and self.params.get("rule") == other.params.get("rule"))

    @property
    def zoomed(self) -> bool:
        w, whole = self.window or {}, self.whole or {}
        return bool(whole) and (w.get("from"), w.get("to")) != (whole.get("from"), whole.get("to"))

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": self.id, "kind": self.kind, "source": self.source, "label": self.label[:240],
                               "channels": [str(c)[:160] for c in self.channels][:16], "site": self.site[:128],
                               "turn": int(self.turn or 0)}
        for k in ("window", "whole"):
            w = _window(getattr(self, k))
            if w:
                out[k] = w
        if self.value_range:
            out["value_range"] = {str(u)[:24]: [float(v[0]), float(v[1])] for u, v in list(self.value_range.items())[:8]}
        params = {k: self.params[k] for k in PARAM_KEYS if self.params.get(k) not in (None, "")}
        if "rule" in params:
            params["rule"] = str(params["rule"])[:RULE_CHARS]
        if params:
            out["params"] = params
        if self.key:
            out["key"] = self.key[:80]
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Subject:
        vr = raw.get("value_range")
        return cls(
            kind=str(raw.get("kind") or "chart"), source=str(raw.get("source") or ""),
            channels=[str(c) for c in raw.get("channels") or []], site=str(raw.get("site") or ""),
            window=_window(raw.get("window")), whole=_window(raw.get("whole")),
            value_range={str(k): list(v) for k, v in vr.items()} if isinstance(vr, dict) else None,
            params={k: v for k, v in (raw.get("params") or {}).items() if k in PARAM_KEYS},
            key=str(raw.get("key") or ""), turn=int(raw.get("turn") or 0), label=str(raw.get("label") or ""),
            id=str(raw.get("id") or new_id()),
        )

    def chip(self) -> dict[str, Any]:
        """The subject as the web app's chip carries it (spec-chat-prompt-pipeline §2b, the contract)."""
        out = {"id": self.id, "kind": self.kind, "label": self.label, "source": self.source,
               "window": _window(self.window), "channels": list(self.channels), "site": self.site}
        if self.value_range:
            out["value_range"] = self.value_range
        return out


def _source_kind(source: str) -> str:
    return source.split(":", 1)[0]


def _local(value: str, zone: tzinfo) -> datetime:
    t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return (t if t.tzinfo else t.replace(tzinfo=UTC)).astimezone(zone)


def _z(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clock(t: datetime, seconds: bool) -> str:
    return t.strftime("%H:%M:%S" if seconds else "%H:%M")


def window_words(window: dict[str, str] | None, zone: tzinfo) -> str:
    """``3 Dec 09:45:44–09:50:02 CST``: a window on the site's clock, seconds only when it has them."""
    if not window:
        return ""
    a, b = _local(window["from"], zone), _local(window["to"], zone)
    seconds = bool(a.second or b.second)
    name = a.tzname() or _zone_key(zone)
    day_a = f"{a.day} {a.strftime('%b')}"
    if a.date() == b.date() or (b - a <= timedelta(days=1) and b.time() == time(0) and b.date() == a.date() + timedelta(days=1)):
        if a.time() == time(0) and b - a == timedelta(days=1):
            return f"{day_a} (whole day) {name}"
        end = "24:00" if b.date() != a.date() else _clock(b, seconds)
        return f"{day_a} {_clock(a, seconds)}–{end} {name}"
    return f"{day_a} {_clock(a, seconds)} – {b.day} {b.strftime('%b')} {_clock(b, seconds)} {name}"


def _channel_words(channels: list[str]) -> str:
    from . import plain_words as pw

    try:
        labels = pw.labels()
        names = [labels.of(c) for c in channels]
    except Exception:  # noqa: BLE001 - a name spelled out is still a name
        names = [pw.humanize(str(c).split(":", 1)[-1]) for c in channels]
    names = [n for n in names if n]
    if len(names) > 3:
        return ", ".join(names[:3]) + f" and {len(names) - 3} more"
    return ", ".join(names)


def label_for(subject: Subject, zone: tzinfo | None = None) -> str:
    """The short human label: ``Rods · 3 Dec 09:45:44–09:50:02 CST``."""
    from . import plain_words as pw

    zone = zone or pw.site_zone()
    if subject.kind == "definition":
        rule = str(subject.params.get("rule") or "")
        return "Definition · " + (rule[:60] + ("…" if len(rule) > 60 else ""))
    what = _channel_words(subject.channels) or {"table": "Table", "stats_result": "Statistics"}.get(subject.kind, "Window")
    if subject.kind == "stats_result" and subject.params.get("fn"):
        what = f"{what} ({subject.params['fn']})"
    when = window_words(subject.window, zone)
    return f"{what} · {when}" if when else what


def subject_from_graph(g: dict[str, Any], *, source: str, zone: tzinfo) -> Subject:
    """A chart on the person's screen as a subject: its channels, site, window (its zoom) and range."""
    window = g.get("window") or (g.get("drawn") or {}).get("window")
    vr = g.get("value_range")
    s = Subject(kind="chart", source=source, channels=list(g.get("series") or []), site=str(g.get("site") or ""),
                window=_window(window, zone), whole=_window(g.get("whole"), zone),
                value_range={str(k): list(v) for k, v in vr.items()} if isinstance(vr, dict) and vr else None,
                key=str(g.get("key") or ""))
    s.label = label_for(s, zone)
    return s


def subject_from_provenance(provenance: dict[str, Any], *, turn: int, zone: tzinfo | None = None,
                            fn: str = "") -> Subject | None:
    """What a turn's own reads showed (``turn_data.answer_provenance``), as a subject. Parameters only."""
    from . import plain_words as pw

    if not isinstance(provenance, dict) or not provenance.get("refs"):
        return None
    zone = zone or pw.site_zone()
    verb = str(provenance.get("verb") or "")
    kind = "chart" if verb == "data.series" else ("table" if verb == "data.table" else "stats_result")
    params: dict[str, Any] = {"verb": verb}
    if provenance.get("bucket"):
        params["bucket"] = str(provenance["bucket"])[:40]
    fns = provenance.get("fn")
    if fn or (isinstance(fns, list) and len(fns) == 1):
        params["fn"] = fn or fns[0]
    s = Subject(kind=kind, source=f"answer:{turn}", channels=[str(r) for r in provenance["refs"]][:16],
                site=str(provenance.get("site") or ""), window=_window(provenance.get("window"), zone),
                params=params, turn=turn)
    s.label = label_for(s, zone)
    return s


# ---- the phrase table -------------------------------------------------------------------------


@dataclass(frozen=True)
class Phrase:
    family: str
    pattern: re.Pattern[str]
    operation: str
    strength: int = 1
    args: tuple[tuple[str, Any], ...] = ()

    def arg(self, name: str, default: Any = None) -> Any:
        return dict(self.args).get(name, default)


@dataclass(frozen=True)
class Match:
    phrase: Phrase
    groups: dict[str, str]


@dataclass(frozen=True)
class Table:
    phrases: tuple[Phrase, ...]
    definitions: tuple[re.Pattern[str], ...] = ()

    def match(self, text: str) -> list[Match]:
        out = []
        for p in self.phrases:
            m = p.pattern.search(text)
            if m:
                out.append(Match(p, {k: v for k, v in m.groupdict().items() if v}))
        return out

    def defines(self, text: str) -> bool:
        return any(rx.search(text) for rx in self.definitions)


def _phrase(raw: dict[str, Any]) -> Phrase:
    return Phrase(family=str(raw["family"]), pattern=re.compile(str(raw["pattern"]), re.I),
                  operation=str(raw.get("operation") or "refer"), strength=int(raw.get("strength") or 1),
                  args=tuple(sorted((raw.get("args") or {}).items())))


@lru_cache(maxsize=4)
def _read(path: str) -> tuple[tuple[Phrase, ...], tuple[re.Pattern[str], ...]]:
    data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    return (tuple(_phrase(p) for p in data.get("phrase") or []),
            tuple(re.compile(str(d["pattern"]), re.I) for d in data.get("definition") or []))


def load_table(extra: list[dict[str, Any]] | None = None, *, path: Path = PHRASES_FILE) -> Table:
    """The reference forms: the shipped table, plus ``extra`` rows of the same shape (a site's own)."""
    phrases, definitions = _read(str(path))
    more = tuple(_phrase(p) for p in extra or [])
    more_defs = tuple(re.compile(str(p["pattern"]), re.I) for p in extra or [] if p.get("family") == "define")
    return Table(phrases=phrases + tuple(p for p in more if p.family != "define"), definitions=definitions + more_defs)


# ---- the resolution ---------------------------------------------------------------------------

_OP_WORDS = {"refer": "as shown", "shift": "the same view moved in time", "widen": "a wider window",
             "narrow": "a narrower window", "zoom_in": "zoomed in", "extend": "the window extended",
             "add_channels": "channels added", "remove_channels": "channels removed",
             "only_channels": "only the channels named", "stats": "statistics over it",
             "apply_definition": "the person's earlier definition applied", "return": "back to an earlier subject",
             "compare": "a comparison", "correct": "the person's correction"}


@dataclass
class Resolution:
    """What a message refers to, what it asks done to it, and how sure the resolver is."""

    subject: Subject | None = None
    #: every subject the turn is about (two for a comparison), the primary first
    subjects: list[Subject] = field(default_factory=list)
    operation: str = ""
    confidence: float = 0.0
    alternatives: list[Subject] = field(default_factory=list)
    #: ``{"question", "choices": [chip], "ask"}`` when the candidates were too close to pick between
    clarify: dict[str, Any] | None = None
    #: the reference-form families the message used, in table order
    forms: list[str] = field(default_factory=list)
    #: a definition the person typed earlier, when the message applies it
    definition: Subject | None = None

    @property
    def window(self) -> dict[str, str] | None:
        return (self.subject.window if self.subject else None) or None

    @property
    def site(self) -> str:
        return self.subject.site if self.subject else ""

    def lead(self) -> str:
        """The answer's first line: what it used. ``Rods, 3 Dec 09:45:44–09:50:02 CST, as on your chart.``"""
        if not self.subject:
            return ""
        said = " and ".join(s.label.replace(" · ", ", ") for s in (self.subjects or [self.subject]))
        words = SOURCE_WORDS.get(_source_kind(self.subject.source), "")
        line = f"{said}, {words}" if words else said
        if self.definition is not None:
            line += ", with your definition"
        return line + "."

    def facts(self) -> str:
        """The compact facts block the prompt carries."""
        s = self.subject
        if s is None:
            return ""
        lines = ["\n\n--- What the person is referring to (resolved before you answer) ---",
                 f"Subject: {s.label} ({SOURCE_WORDS.get(_source_kind(s.source), s.source)})."]
        if s.channels:
            lines.append(f"Channels: {', '.join(s.channels)}" + (f"; site: {s.site}." if s.site else "."))
        elif s.site:
            lines.append(f"Site: {s.site}.")
        if s.window:
            lines.append(f"Window: {s.window['from']} to {s.window['to']} (UTC), read on {s.window.get('zone') or 'UTC'}.")
        if s.value_range:
            lines.append("Value range on the chart: " + "; ".join(f"{lo} to {hi} {u}" for u, (lo, hi) in s.value_range.items()) + ".")
        if self.operation:
            lines.append(f"Asked: {_OP_WORDS.get(self.operation, self.operation)}"
                         + (f" ({s.params['fn']})" if s.params.get("fn") else "") + ".")
        for other in self.subjects[1:]:
            lines.append(f"Compared with: {other.label}; channels {', '.join(other.channels)}; "
                         f"window {(other.window or {}).get('from')} to {(other.window or {}).get('to')} (UTC).")
        if self.definition is not None:
            lines.append(f"The person's earlier definition, to apply: \"{self.definition.params.get('rule', '')}\".")
        lines.append("Use this window, these channels and this site for every data read: do not read today or any "
                     "default window, and do not ask the person for the window again.")
        lines.append(f"Begin the answer with this line, as written: {self.lead()}")
        return "\n".join(lines)

    def chip(self) -> dict[str, Any] | None:
        return self.subject.chip() if self.subject else None


def _about_data(text: str) -> bool:
    return bool(_ABOUT_DATA.search(text))


def _singular(word: str) -> str:
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def _resolve_channels(phrase: str, catalogue: list[dict[str, Any]], current: list[str]) -> list[str]:
    """``feed:channel`` refs for channel words (plurals read as their singular)."""
    from . import view_drive as vd

    pool = list(catalogue) + [{"feed": r.split(":", 1)[0], "channel": r.split(":", 1)[-1]}
                              for r in current if ":" in r]
    seen: set[str] = set()
    pool = [e for e in pool if not (f"{e.get('feed')}:{e.get('channel')}" in seen or seen.add(f"{e.get('feed')}:{e.get('channel')}"))]
    phrase = re.sub(r"\b(?:the|a|an|its|their|those|these)\b", " ", phrase, flags=re.I)
    found = vd.resolve_series(phrase, pool)
    if found.refs:
        return found.refs
    singular = " ".join(_singular(w) for w in phrase.split())
    return vd.resolve_series(singular, pool).refs


def _named_channels(text: str, catalogue: list[dict[str, Any]]) -> list[str]:
    from . import view_drive as vd

    return [f"{e['feed']}:{e['channel']}" for e in vd.named_refs(text, catalogue)]


def _day_of(window: dict[str, str] | None, zone: tzinfo) -> date | None:
    return _local(window["from"], zone).date() if window else None


def _at(day: date, minutes: int, zone: tzinfo) -> datetime:
    return datetime.combine(day, time(0), tzinfo=zone) + timedelta(minutes=minutes)


def _explicit_window(text: str, base: dict[str, str] | None, zone: tzinfo, now: datetime, *,
                     correction: bool = False) -> dict[str, str] | None:
    """The window the message states outright, completed from ``base`` where it says only part.

    A clock range and a day replace the window; a clock range alone takes the subject's day; a day
    alone moves the subject's clock times to that day (or is the whole day, for a subject longer
    than a day or none).
    """
    from . import question_window as qw

    if correction:
        text = re.sub(r",?\s*\bnot\s+(?:on\s+)?[^,.;!?]+", " ", text, flags=re.I)
    instants = list(qw._INSTANT_SPAN.finditer(text))
    if len(instants) == 1:
        a, b = qw._instant(instants[0].group(1)), qw._instant(instants[0].group(2))
        if b > a:
            return {"from": _z(a), "to": _z(b), "zone": _zone_key(zone)}
    today = now.astimezone(zone).date()
    clocks, _broken, rest = qw._clock_windows(text)
    _named, days = qw._days(rest, today)
    if clocks:
        start, end = clocks[0]
        if days is not None and days[0] == days[1]:
            day = days[0]
        else:
            day = _day_of(base, zone)
        if day is None:
            return None
        return {"from": _z(_at(day, start, zone)), "to": _z(_at(day, end, zone)), "zone": _zone_key(zone)}
    if days is None:
        return None
    if days[0] != days[1]:
        return {"from": _z(_at(days[0], 0, zone)), "to": _z(_at(days[1] + timedelta(days=1), 0, zone)),
                "zone": _zone_key(zone)}
    if base:
        a, b = _local(base["from"], zone), _local(base["to"], zone)
        if b - a <= timedelta(days=1):
            offset = days[0] - a.date()
            return {"from": _z(a + offset), "to": _z(b + offset), "zone": _zone_key(zone)}
    return {"from": _z(_at(days[0], 0, zone)), "to": _z(_at(days[0] + timedelta(days=1), 0, zone)),
            "zone": _zone_key(zone)}


def _shifted(window: dict[str, str], match: Match, zone: tzinfo) -> dict[str, str]:
    a, b = _local(window["from"], zone), _local(window["to"], zone)
    unit = str(match.phrase.arg("unit") or match.groups.get("unit") or "hours").lower()
    if unit == "same_clock":
        return window
    if unit == "next_morning":
        day = a.date() + timedelta(days=1)
        return {"from": _z(_at(day, 6 * 60, zone)), "to": _z(_at(day, 12 * 60, zone)), "zone": _zone_key(zone)}
    n_word = str(match.groups.get("n") or "1").lower()
    n = int(n_word) if n_word.isdigit() else _NUMBERS.get(n_word, 1)
    sign = match.phrase.arg("sign")
    if sign is None:
        sign = -1 if str(match.groups.get("dir") or "").lower() in ("earlier", "before", "sooner") else 1
    step = {"minute": timedelta(minutes=1), "hour": timedelta(hours=1), "day": timedelta(days=1),
            "week": timedelta(weeks=1)}[unit.rstrip("s")]
    delta = step * n * int(sign)
    # A day or a week moves on the calendar (the same clock times), whatever the zone's offset.
    return {"from": _z(a + delta), "to": _z(b + delta), "zone": _zone_key(zone)}


def _scaled(window: dict[str, str], factor: float) -> dict[str, str]:
    a = datetime.fromisoformat(window["from"].replace("Z", "+00:00"))
    b = datetime.fromisoformat(window["to"].replace("Z", "+00:00"))
    mid, half = a + (b - a) / 2, (b - a) * factor / 2
    return {**window, "from": _z(mid - half), "to": _z(mid + half)}


def _clock_minutes(text: str) -> int | None:
    m = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*", text or "", re.I)
    if not m:
        return None
    h, mi, ap = int(m[1]), int(m[2] or 0), (m[3] or "").lower()
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    return h * 60 + mi if h < 24 and mi < 60 else None


def _stat(word: str) -> str:
    w = word.lower()
    return next((fn for key, fn in _FNS if w.startswith(key)), "")


def _candidates(view: dict[str, Any] | None, log: Any, zone: tzinfo) -> list[tuple[float, Subject]]:
    """Every subject the message could point at, scored by design item 3's priority order."""
    from . import view_drive as vd

    out: list[tuple[float, Subject]] = []
    current = log.current() if log is not None else None
    if current is not None and log.pinned:
        out.append((SCORE["chosen"], replace(current, source="chosen")))
    if view:
        sel = view.get("selection") or {}
        if sel.get("graph") or sel.get("window"):
            g = vd.graph(view, sel.get("graph")) or vd.focused_graph(view) or {}
            s = subject_from_graph(g, source="selection", zone=zone)
            if sel.get("window"):
                s.window = _window(sel["window"], zone)
            if sel.get("series"):
                s.channels = list(sel["series"])
            s.label = label_for(s, zone)
            out.append((SCORE["selection"], s))
        focus = vd.graph(view, view.get("focus"))
        graphs = [g for g in vd.graphs_of(view) if g.get("series")]
        if focus:
            reason = str(view.get("focus_reason") or "")
            source = "last_touched" if reason == "touched" else "focus"
            out.append((SCORE.get(reason, SCORE["focus"]), subject_from_graph(focus, source=source, zone=zone)))
        elif len(graphs) == 1:
            out.append((SCORE["focus"], subject_from_graph(graphs[0], source="focus", zone=zone)))
        else:
            out += [(SCORE["on_screen"], subject_from_graph(g, source="on_screen", zone=zone))
                    for g in graphs if g.get("in_view") is not False]
    data = log.data_subjects() if log is not None else []
    if data:
        out.append((SCORE["answer"], data[-1]))
    kept: list[tuple[float, Subject]] = []
    for score, s in sorted(out, key=lambda x: -x[0]):
        if not any(k.same_as(s) for _sc, k in kept):
            kept.append((score, s))
    return kept


def _by_ordinal(match: Match, view: dict[str, Any] | None, log: Any, zone: tzinfo) -> Subject | None:
    from . import view_drive as vd

    data = log.data_subjects() if log is not None else []
    if not data and view:
        data = [subject_from_graph(g, source="on_screen", zone=zone) for g in vd.graphs_of(view) if g.get("series")]
    index, back = match.phrase.arg("index"), match.phrase.arg("back")
    if index is not None and 0 <= int(index) < len(data):
        return data[int(index)]
    if back is not None and len(data) > int(back):
        return data[-1 - int(back)]
    return None


def _by_words(what: str, log: Any) -> Subject | None:
    from . import view_drive as vd

    wanted = {_singular(t) for t in vd._tokens(what)} - vd._STOP
    if not wanted or log is None:
        return None
    for s in reversed(log.data_subjects()):
        have = {_singular(t) for c in s.channels for t in vd._tokens(c.split(":", 1)[-1])}
        if wanted & have:
            return s
    return None


def resolve(message: str, view: dict[str, Any] | None, log: Any, *, catalogue: Any = (),
            zone: tzinfo | None = None, now: datetime | None = None, table: Table | None = None,
            margin: float = MARGIN) -> Resolution:
    """What ``message`` refers to, from what is on screen (``view``) and what answers showed (``log``)."""
    from . import plain_words as pw

    if not isinstance(message, str) or not message.strip():
        return Resolution()
    table = table or load_table()
    matches = table.match(message)
    if not matches:
        return Resolution()
    forms = list(dict.fromkeys(m.phrase.family for m in matches))
    lead = max(matches, key=lambda m: m.phrase.strength)
    operation = lead.phrase.operation
    if operation == "refer" and not _about_data(message):
        return Resolution(forms=forms)  # "what does this mean": a pointer, at nothing shown
    zone = zone or pw.site_zone()
    now = now or datetime.now(UTC)
    catalogue = list((catalogue() if callable(catalogue) else catalogue) or [])
    ordinal = next((m for m in matches if m.phrase.family == "ordinal"), None)

    primary: Subject | None = None
    alternatives: list[Subject] = []
    confidence = 0.0
    if operation == "return":
        primary = _by_ordinal(ordinal, view, log, zone) if ordinal else _by_words(lead.groups.get("what", ""), log)
        confidence = 0.9 if primary else 0.0
    elif ordinal is not None:
        primary = _by_ordinal(ordinal, view, log, zone)
        confidence = 0.9 if primary else 0.0
    if primary is None:
        scored = _candidates(view, log, zone)
        if not scored:
            return Resolution(forms=forms, operation=operation)
        top = scored[0][0]
        close = [s for score, s in scored if top - score < margin - 1e-9]
        if len(close) > 1:
            choices = close[:4]
            names = ", or ".join(c.label for c in choices)
            return Resolution(forms=forms, operation=operation, alternatives=choices, clarify={
                "question": f"Which do you mean: {names}?",
                "choices": [c.chip() for c in choices],
                "ask": message,
            })
        primary, confidence = scored[0][1], top
        alternatives = [s for _score, s in scored[1:4]]

    eff = replace(primary, id=new_id(), params=dict(primary.params), channels=list(primary.channels))
    base = eff.window
    res = Resolution(operation=operation, confidence=confidence, alternatives=alternatives, forms=forms)

    if operation == "compare":
        what = lead.groups.get("what", "")
        other = replace(eff, id=new_id(), channels=list(eff.channels))
        when = _explicit_window(what, base, zone, now)
        named = _resolve_channels(what, catalogue, []) if not when else []
        if when:
            other.window = when
        elif named:
            other.channels = named
        else:
            other = _by_ordinal(ordinal, view, log, zone) if ordinal else (_by_words(what, log) or other)
        other.label = label_for(other, zone)
        eff.label = label_for(eff, zone)
        res.subject, res.subjects = eff, [eff, other]
        return res

    window = _explicit_window(message, base, zone, now, correction=operation == "correct")
    if window is None and base:
        if operation == "shift":
            window = _shifted(base, next(m for m in matches if m.phrase.family == "time_shift"), zone)
        elif operation == "widen":
            window = _scaled(base, 2.0)
        elif operation == "narrow" or (operation == "zoom_in" and not eff.zoomed):
            window = _scaled(base, 0.5)
        elif operation == "extend":
            minutes = _clock_minutes(lead.groups.get("when", ""))
            end_day = _day_of({"from": base["to"]}, zone)
            if minutes is not None and end_day is not None:
                end = _at(_local(base["from"], zone).date(), minutes, zone)
                if end > _local(base["from"], zone):
                    window = {**base, "to": _z(end)}
    if window is not None:
        eff.window = {**window, "zone": window.get("zone") or _zone_key(zone)}
    elif eff.window and "zone" not in eff.window:
        eff.window = {**eff.window, "zone": _zone_key(zone)}

    edit = next((m for m in matches if m.phrase.family == "channel_edit"), None)
    zoom_only = lead if lead.phrase.arg("channels") == "only" else None
    if edit is not None or zoom_only is not None:
        m = zoom_only or edit
        op = "only_channels" if zoom_only is not None else m.phrase.operation
        found = _resolve_channels(m.groups.get("what", ""), catalogue, eff.channels)
        if op == "add_channels":
            eff.channels += [r for r in found if r not in eff.channels]
        elif op == "remove_channels":
            eff.channels = [r for r in eff.channels if r not in found]
        elif found:
            eff.channels = found
    else:
        named = _named_channels(message, catalogue)
        if named:
            eff.channels = named  # a channel the message names wins over the subject's

    if operation == "stats":
        word = next((m.groups.get("fn") for m in matches if m.groups.get("fn")), "")
        if word:
            eff.params["fn"] = _stat(word)
        eff.kind = "stats_result"
    if operation == "apply_definition" and log is not None and log.definitions():
        res.definition = log.definitions()[-1]
    if eff.kind == "definition":
        return Resolution(forms=forms, operation=operation)
    eff.label = label_for(eff, zone)
    res.subject, res.subjects = eff, [eff]
    return res


# ---- what the turn does with it ---------------------------------------------------------------

#: The data reads that take a window as ``start``/``end``, and those that take it as ``window``.
_STARTEND_TOOLS = frozenset({"data__show", "data__compare", "data__gaps"})
_WINDOW_TOOLS = frozenset({"data__series", "data__aggregate", "data__table"})


def apply_tool_defaults(name: str, params: dict[str, Any], res: Resolution | None) -> dict[str, Any]:
    """Fill a data read's missing site and window from the resolution. What the call said stays."""
    if res is None or res.subject is None or not isinstance(params, dict):
        return params
    tool = name.replace(".", "__")
    if tool not in _STARTEND_TOOLS | _WINDOW_TOOLS:
        return params
    window = res.subject.window
    if res.subject.site and not params.get("site"):
        params["site"] = res.subject.site
    if window and tool in _STARTEND_TOOLS and not (params.get("start") or params.get("end")
                                                   or params.get("day") or params.get("last")):
        params["start"], params["end"] = window["from"], window["to"]
    if window and tool in _WINDOW_TOOLS and not params.get("window"):
        params["window"] = {"column": "ts", "start": window["from"], "end": window["to"]}
    return params


#: Operations whose answer is a picture of the window, read as a series.
_DRAWN = frozenset({"shift", "widen", "narrow", "zoom_in", "extend", "add_channels", "remove_channels",
                    "only_channels", "return", "compare", "correct"})


def subject_calls(res: Resolution, question: str, tools: dict[str, Any]) -> list[dict[str, Any]]:
    """The gold reads that answer a resolved turn: ``{"tool", "params"}`` each, every one over the
    resolved window and site. None when there is no window or no channel to read, or no read
    answers the operation here (the model then reads with its tools, the defaults applied)."""
    from . import view_drive as vd

    s = res.subject
    if s is None or not s.window or not s.channels:
        return []
    refs = [{"feed": r.split(":", 1)[0], "channel": r.split(":", 1)[-1]} if ":" in r else {"feed": "", "channel": r}
            for r in s.channels][: vd.MAX_FOCUS_SERIES]
    if res.operation in _DRAWN and vd.SERIES_TOOL in tools:
        calls = []
        for subj in res.subjects or [s]:
            if subj.window and subj.channels:
                these = [{"feed": r.split(":", 1)[0], "channel": r.split(":", 1)[-1]} for r in subj.channels
                         if ":" in r][: vd.MAX_FOCUS_SERIES]
                if these:
                    calls.append(vd.series_call(these, subj.window))
        return calls
    if vd.SHOW_TOOL not in tools:
        return []
    fn = s.params.get("fn")
    if fn and fn not in ("max", "min"):
        return []  # a statistic the turn's own read does not compute: the model reads it, defaults applied
    fns = ("max", "min") if fn == "min" or vd._ASKS_LOW.search(question or "") else ("max",)
    calls = []
    for e in refs:
        base: dict[str, Any] = {"target": e["channel"], "start": s.window["from"], "end": s.window["to"]}
        if e["feed"]:
            base["feed"] = e["feed"]
        if s.site:
            base["site"] = s.site
        calls += [{"tool": vd.SHOW_TOOL, "params": {**base, "fn": f}} for f in fns]
    return calls


def note_turn(log: Any, message: str, res: Resolution, *, turn: int, provenance: dict[str, Any] | None = None,
              table: Table | None = None, zone: tzinfo | None = None) -> Subject | None:
    """Record what this turn showed: a definition the person typed, then the subject the answer
    used (its own reads' parameters when it read, else the resolved subject). Returns the current."""
    if log is None:
        return None
    from . import plain_words as pw

    zone = zone or pw.site_zone()
    table = table or load_table()
    if isinstance(message, str) and table.defines(message):
        rule = re.sub(r"\s+", " ", message).strip()[:RULE_CHARS]
        d = Subject(kind="definition", source=f"typed:{turn}", params={"rule": rule}, turn=turn)
        d.label = label_for(d, zone)
        log.append(d, current=False)
    shown = subject_from_provenance(provenance or {}, turn=turn, zone=zone,
                                    fn=(res.subject.params.get("fn", "") if res.subject else ""))
    if shown is None and res.subject is not None:
        shown = replace(res.subject, source=f"answer:{turn}", turn=turn, key="")
    if shown is not None:
        shown.label = shown.label or label_for(shown, zone)
        log.append(shown)
    return log.current()


__all__ = [
    "KINDS", "MARGIN", "PHRASES_FILE", "SUBJECT_FIELDS", "Match", "Phrase", "Resolution", "Subject", "Table",
    "apply_tool_defaults", "label_for", "load_table", "note_turn", "resolve", "subject_calls",
    "subject_from_graph", "subject_from_provenance", "window_words",
]
