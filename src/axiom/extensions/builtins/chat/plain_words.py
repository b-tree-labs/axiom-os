# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""An answer a person reads: human labels, the site's own clock, no internal names.

A data answer used to say where its numbers came from in the platform's own terms: the verb that
read them (``data.show``, or the model's ``data__show``), the ``feed:channel`` ref, the role id, a
UTC timestamp, and a mark from the closed marks vocabulary ("suspect"). Every one of those is right
and none of them is what a person reading the answer needs. They need the label the site gave the
quantity ("Wall temperature 1"), the time on the site's clock, named once, and plain words for where
the numbers came from and how far to trust them.

The machine detail is not thrown away: a turn's reads keep their verb, refs and window as
provenance (``turn_data.answer_provenance``, ``turn_data.data_reads``) for a surface that shows
them on demand. This module only decides what the answer's words say.

Labels come from what the site declared: a role group's channels (``label`` per ``feed:channel``)
and any ``label`` the channel list carries. A name nobody labelled is spelled out from its parts
(``wall_temp_1`` reads "Wall temp 1"), never shown raw.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

log = logging.getLogger(__name__)


# ---- labels ------------------------------------------------------------------------------------


def humanize(name: str) -> str:
    """A name nobody labelled, spelled out: ``wall_temp_1`` -> ``Wall temp 1``, ``WallTemp1`` ->
    ``Wall temp 1``, ``alpha.panel`` -> ``alpha panel``."""
    text = str(name or "").strip()
    if not text:
        return ""
    text = re.sub(r"[_.\-:]+", " ", text)
    text = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", text)
    text = re.sub(r"(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])", " ", text)
    words = text.split()
    if not words:
        return ""
    out = [words[0] if words[0].isupper() and len(words[0]) > 1 else words[0].capitalize()]
    out += [w if (w.isupper() and len(w) > 1) else w.lower() for w in words[1:]]
    return " ".join(out)


class Labels:
    """Human labels by any name a value goes by: ``feed:channel``, channel, or role."""

    def __init__(self, by_name: Mapping[str, str] | None = None, *, feeds: Mapping[str, str] | None = None):
        self._by: dict[str, str] = {}
        for k, v in (by_name or {}).items():
            if k and v:
                self._by[str(k)] = str(v)
                self._by.setdefault(str(k).lower(), str(v))
        self._feeds = {str(k): str(v) for k, v in (feeds or {}).items() if k and v}

    def known(self) -> dict[str, str]:
        return dict(self._by)

    def add(self, name: str, label: str) -> None:
        if name and label and name not in self._by:
            self._by[name] = label
            self._by.setdefault(name.lower(), label)

    def of(self, name: Any) -> str:
        """The label for ``name``; a ``feed:channel`` ref falls back to its channel's label."""
        text = str(name or "").strip()
        if not text:
            return ""
        hit = self._by.get(text) or self._by.get(text.lower())
        if hit:
            return hit
        if ":" in text:
            _feed, channel = text.split(":", 1)
            hit = self._by.get(channel) or self._by.get(channel.lower())
            return hit or humanize(channel)
        return humanize(text)

    def feed(self, feed: Any) -> str:
        """A feed in words: its declared label, else ``the <feed in words>``."""
        text = str(feed or "").strip()
        if not text:
            return ""
        return self._feeds.get(text) or f"the {humanize(text).lower()}"


def _from_role_groups(found: Labels) -> None:
    from axiom.extensions.builtins.charts import prebuilt_match, role_groups

    for cfg in role_groups.registered_all(prebuilt_match.state_dir()):
        for role, chans in cfg.roles.items():
            for ch in chans:
                if ch.label and ch.label != ch.ref.split(":", 1)[-1]:
                    found.add(ch.ref, ch.label)
                    found.add(ch.ref.split(":", 1)[-1], ch.label)
            if len(chans) == 1 and chans[0].label:
                found.add(str(role), chans[0].label)


def _from_catalogue(found: Labels) -> None:
    from . import view_drive

    for row in view_drive.catalogue():
        label = str(row.get("label") or "").strip()
        if not label:
            continue
        found.add(f"{row.get('feed')}:{row.get('channel')}", label)
        found.add(str(row.get("channel") or ""), label)
        if row.get("role"):
            found.add(str(row["role"]), label)


def labels() -> Labels:
    """The site's labels, from what it declared. Never raises: no labels means names spelled out."""
    found = Labels()
    for source in (_from_role_groups, _from_catalogue):
        try:
            source(found)
        except Exception as exc:  # noqa: BLE001 - a missing label source is a spelled-out name
            log.debug("chat: labels from %s unavailable: %s", source.__name__, exc)
    return found


# ---- the site's clock --------------------------------------------------------------------------


def site_zone() -> ZoneInfo:
    """The site's zone: ``$AXIOM_SITE_TZ`` or ``site.timezone``, else a role group's, else UTC."""
    name = "UTC"
    try:
        from axiom.extensions.builtins.schedule.items import site_timezone

        name = site_timezone()
    except Exception:  # noqa: BLE001
        name = "UTC"
    if name == "UTC":
        try:
            from axiom.extensions.builtins.charts import prebuilt_match, role_groups

            zones = {c.timezone for c in role_groups.registered_all(prebuilt_match.state_dir())}
            zones.discard("UTC")
            if len(zones) == 1:
                name = zones.pop()
        except Exception:  # noqa: BLE001
            pass
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def instant(value: Any) -> datetime | None:
    """An ISO time as an aware instant, or None."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        t = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def zone_name(zone: ZoneInfo, when: datetime | None = None) -> str:
    """The zone as a reader names it: ``CST``, ``CEST``; ``UTC`` where the site keeps UTC."""
    return (when or datetime.now(UTC)).astimezone(zone).tzname() or str(zone)


def clock(value: Any, zone: ZoneInfo) -> str:
    """``HH:MM`` on the site's clock, or the value as given when it is not a time."""
    t = instant(value)
    return t.astimezone(zone).strftime("%H:%M") if t else str(value or "")


def day_words(t: datetime, zone: ZoneInfo) -> str:
    local = t.astimezone(zone)
    return f"{local.day} {local.strftime('%B %Y')}"


def span_words(start: Any, end: Any, zone: ZoneInfo) -> str:
    """A window on the site's clock: ``on 2 March 2026`` for a whole local day, else from/to."""
    a, b = instant(start), instant(end)
    if not (a and b):
        return "the latest day with readings"
    la, lb = a.astimezone(zone), b.astimezone(zone)
    if la.hour == la.minute == 0 and (lb - la).total_seconds() in (86400.0, 82800.0, 90000.0):
        return f"on {day_words(a, zone)}"
    if la.date() == lb.date():
        return f"on {day_words(a, zone)}, {la:%H:%M} to {lb:%H:%M}"
    return f"from {day_words(a, zone)} {la:%H:%M} to {day_words(b, zone)} {lb:%H:%M}"


# ---- where the numbers came from ---------------------------------------------------------------

_FN_WORDS = {"max": "peaks", "min": "lows", "mean": "means", "avg": "means", "sum": "totals",
             "last": "last readings", "first": "first readings", "count": "counts"}
_BUCKET_WORDS = {1: "minute-by-minute", 60: "hourly", 30: "half-hourly", 1440: "daily",
                 10080: "weekly"}


def bucket_words(bucket: Any) -> str:
    """``1 hour`` -> ``hourly``; ``15 minutes`` -> ``15-minute``; empty when not a bucket."""
    m = re.match(r"\s*(\d+)\s*(second|minute|hour|day|week)s?\s*$", str(bucket or ""), re.I)
    if not m:
        return ""
    n, unit = int(m.group(1)), m.group(2).lower()
    minutes = n * {"second": 1 / 60, "minute": 1, "hour": 60, "day": 1440, "week": 10080}[unit]
    if minutes in _BUCKET_WORDS:
        return _BUCKET_WORDS[minutes]
    return f"{n}-{unit}"


def _feed_is_modelled(feed: str) -> bool:
    return any(w in str(feed).lower() for w in ("model", "estimate", "sim", "rom", "state"))


def source_sentence(feeds: Iterable[str], *, what: str, zone: ZoneInfo, when: datetime | None,
                    labels_: Labels) -> str:
    """``From the instrument panel's measured readings, hourly peaks; times are CST.``"""
    names = [f for f in dict.fromkeys(str(f) for f in feeds if f)]
    measured = "modelled values" if names and all(_feed_is_modelled(f) for f in names) else "measured readings"
    if len(names) == 1:
        where = f"{labels_.feed(names[0])}'s {measured}"
    elif names:
        where = f"{measured} from " + _and([labels_.feed(f) for f in names])
    else:
        where = measured
    head = f"From {where}" if where.startswith("the ") or len(names) == 1 else f"From the {where}"
    head = head.replace("From the the ", "From the ")
    return f"{head}, {what}; times are {zone_name(zone, when)}."


def _and(items: Sequence[str]) -> str:
    items = [i for i in items if i]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


# ---- readings the data checks flagged ----------------------------------------------------------


def _lower_first(label: str) -> str:
    """A label mid-sentence: ``Load`` -> ``load``; an acronym keeps its case."""
    if len(label) > 1 and label[1].isupper():
        return label
    return label[:1].lower() + label[1:]


def _merge_labels(labels_: Sequence[str]) -> list[str]:
    """``Wall temperature 1``, ``Wall temperature 2`` -> ``wall temperatures 1 and 2``."""
    stems: dict[str, list[str]] = {}
    order: list[str] = []
    for label in labels_:
        m = re.match(r"^(.*\S)\s+(\d+)$", label)
        stem, num = (m.group(1), m.group(2)) if m else (label, "")
        if stem not in stems:
            stems[stem] = []
            order.append(stem)
        if num and num not in stems[stem]:
            stems[stem].append(num)
        elif not num:
            stems[stem].append("")
    out = []
    for stem in order:
        nums = [n for n in stems[stem] if n]
        word = _lower_first(stem)
        if len(nums) > 1:
            plural = word if word.endswith("s") else f"{word}s"
            out.append(f"{plural} {_and(nums)}")
        elif nums:
            out.append(f"{word} {nums[0]}")
        else:
            out.append(word)
    return out


def _human_reason(reason: Any) -> str:
    """A producer's own reason when it is words; an identifier (``check.a_vs_b``) says nothing, and
    the marks vocabulary's own default sentence is what the note already says."""
    text = str(reason or "").strip()
    try:
        from axiom.extensions.builtins.data_platform.marks import DEFAULT_REASON

        if text in DEFAULT_REASON.values():
            return ""
    except Exception:  # noqa: BLE001
        pass
    return text if " " in text else ""


def flagged_note(items: Sequence[Mapping[str, Any]], *, zone: ZoneInfo, left_out: bool,
                 zone_named: bool = False) -> str:
    """What the data checks flagged, said calmly: by label and local time, repeats merged.

    ``items`` are ``{"label", "mark", "start", "end", "reason"}``. ``left_out`` says the numbers
    quoted above did not use the flagged readings; otherwise the note says they are included.
    Never says "verdict", "marked" or "suspect": a reader is told what happened and what it means
    for the answer.
    """
    by_kind: dict[str, dict[str, list[str]]] = {}
    reasons: list[str] = []
    when_seen: datetime | None = None
    for item in items:
        start, end = item.get("start"), item.get("end")
        when_seen = when_seen or instant(start)
        a, b = clock(start, zone), clock(end, zone)
        when = f"at {a}" if a == b or not b else f"from {a} to {b}"
        kind = str(item.get("mark") or "suspect")
        bucket = by_kind.setdefault(kind, {})
        label = str(item.get("label") or "")
        whens = bucket.setdefault(label, [])
        if when not in whens:
            whens.append(when)
        why = _human_reason(item.get("reason"))
        if why and why not in reasons:
            reasons.append(why)
    if not by_kind:
        return ""

    def said(group: Mapping[str, list[str]]) -> str:
        # Labels flagged at the same times are named together; each group once.
        by_time: dict[tuple[str, ...], list[str]] = {}
        for label, whens in group.items():
            by_time.setdefault(tuple(whens), []).append(label)
        parts = []
        for whens, labels_ in by_time.items():
            times = _and(list(whens)).replace(" and at ", " and ")
            parts.extend(f"{name} {times}" for name in _merge_labels(labels_))
        return ", ".join(parts)

    sentences = []
    unreliable = {k: v for k, v in by_kind.items() if k in ("suspect", "stale")}
    if unreliable:
        merged: dict[str, list[str]] = {}
        for group in unreliable.values():
            for label, whens in group.items():
                merged.setdefault(label, []).extend(w for w in whens if w not in merged.get(label, []))
        listed = said(merged)
        if left_out:
            sentences.append(f"A few readings look unreliable, so I left them out of the numbers above: "
                             f"{listed}.")
        else:
            sentences.append(f"Note: the data checks flagged some readings as unreliable, and they are "
                             f"included in the numbers above, so treat them with caution: {listed}.")
    if "held" in by_kind:
        sentences.append("The data checks held back some readings, so no value is shown for "
                         f"{said(by_kind['held'])}.")
    if "gap" in by_kind:
        sentences.append(f"There are no readings for {said(by_kind['gap'])}.")
    if "refused" in by_kind:
        sentences.append(f"Some readings could not be read: {said(by_kind['refused'])}.")
    if reasons:
        sentences.append("The checks said: " + "; ".join(reasons[:3]) + ".")
    if not zone_named and sentences:
        # The zone, named once: after the first list of times.
        sentences[0] = sentences[0][:-1] + f" ({zone_name(zone, when_seen)})."
    return " ".join(sentences)


# ---- the model's own words ---------------------------------------------------------------------

#: A tool name as a function-calling API spells it (``ns__verb``): never a word a person uses.
_TOOL = re.compile(r"`?\b(?:node:)?[a-z][a-z0-9]*(?:_[a-z0-9]+)*__[a-z0-9_]+\b`?")
#: A served read's verb as the platform spells it (``data.show``).
_VERB = re.compile(r"`?\bdata\.(?:show|series|latest|channels|aggregate|compare|table|roles|catalog|"
                   r"deposits|describe|kit_verbs?|freshness)\b`?")
_CODE = re.compile(r"`([^`\n]+)`")
_UTC_PHRASE = re.compile(r"\b(?:the\s+)?explicit\s+UTC\s+(?:date|time)\s+", re.I)
_ISO = re.compile(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})\b")
_DATE = re.compile(r"(?<![\w-])(\d{4})-(\d{2})-(\d{2})(?![\w:-])")
#: A ``Source:`` sentence the model wrote: to the end of its sentence or line.
_SOURCE = re.compile(r"(?:\*\*)?\bSources?:(?:\*\*)?[ \t][^\n]*?(?:\.(?=\s|$)|$)", re.I | re.M)
#: The verbs' words, for a sentence that named one.
_VERB_WORDS = {"show": "readings", "series": "readings over time", "latest": "latest readings",
               "channels": "list of channels", "aggregate": "summary", "compare": "comparison",
               "table": "table", "roles": "list of quantities", "catalog": "catalogue"}


def _verb_words(match: re.Match[str]) -> str:
    raw = match.group(0).strip("`")
    verb = re.split(r"__|\.", raw)[-1]
    return _VERB_WORDS.get(verb, "data")


def _date_words(match: re.Match[str]) -> str:
    try:
        d = datetime(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return match.group(0)
    return f"{d.day} {d.strftime('%B %Y')}"


def _internal(sentence: str, names: Sequence[str]) -> bool:
    """Does a sentence name a tool, a verb, a code span or a known id?"""
    if "`" in sentence or _TOOL.search(sentence) or _VERB.search(sentence):
        return True
    return any(re.search(rf"(?<![\w.:]){re.escape(n)}(?![\w:])", sentence)
               for n in names if re.search(r"[_.:]", n))


def plain_answer(text: str, *, labels_: Labels | None = None, zone: ZoneInfo | None = None,
                 drop_source_lines: bool = True) -> str:
    """The model's answer in plain words: labels for ids, no tool names, no inline code, the site's
    clock for an ISO time and words for a date. Bold stays: it marks the key values.

    The model is asked for this (:data:`PLAIN_RULE`); this is what holds when it forgets. A
    ``Source:`` sentence the model wrote is dropped when the turn says where from itself
    (``drop_source_lines``) or when it names internal tools or ids: the reads it names are kept
    with the answer as its citations and provenance.
    """
    if not text:
        return text
    found = labels_ if labels_ is not None else labels()
    tz = zone if zone is not None else site_zone()
    names = sorted(found.known(), key=len, reverse=True)
    out = _SOURCE.sub(lambda m: "" if drop_source_lines or _internal(m.group(0), names) else m.group(0), text)
    out = _UTC_PHRASE.sub("", out)
    # Known ids, spelled as the site labels them: in a code span, as "the <id> role", or bare when
    # the id cannot be a word (it has a separator, a digit or an inner capital).
    for name in names:
        label = found.of(name)
        quoted = re.compile(rf"(?:\bthe\s+)?`{re.escape(name)}`(?:\s+(?:role|channel|ref|series))?")
        out = quoted.sub(label, out)
        out = re.sub(rf"\bthe\s+{re.escape(name)}\s+(?:role|channel|ref|series)\b", label, out)
        if re.search(r"[_.:]|\d|[a-z][A-Z]", name):
            out = re.sub(rf"(?<![\w.:]){re.escape(name)}(?![\w:])", label, out)
    out = _TOOL.sub(_verb_words, out)
    out = _VERB.sub(_verb_words, out)

    # Anything else in a code span: a feed in words, an id spelled out, else the text unstyled.
    def unquote(m: re.Match[str]) -> str:
        inner = m.group(1)
        if inner in found._feeds:
            return found.feed(inner).removeprefix("the ")
        return found.of(inner) if re.search(r"[_.:]", inner) else inner

    out = _CODE.sub(unquote, out)
    out = _ISO.sub(lambda m: f"{clock(m.group(0), tz)} {zone_name(tz, instant(m.group(0)))} on "
                             f"{day_words(instant(m.group(0)), tz)}", out)
    out = _DATE.sub(_date_words, out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r" +([.,;])", r"\1", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


#: The rule every data turn's prompt carries.
PLAIN_RULE = (
    "Answer in plain language a person can read: use the human label for each quantity (the label "
    "the readings carry, e.g. 'Wall temperature 1'), never name internal tools, verbs, ids, tables, "
    "roles, channel refs or feeds, and use no inline code formatting; bold only the key values. "
    "Give times on the site's clock exactly as the readings give them, and name the time zone at "
    "most once."
)


__all__ = [
    "Labels",
    "PLAIN_RULE",
    "bucket_words",
    "clock",
    "flagged_note",
    "humanize",
    "instant",
    "labels",
    "plain_answer",
    "site_zone",
    "source_sentence",
    "span_words",
    "zone_name",
]
