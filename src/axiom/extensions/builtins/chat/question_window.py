# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The window a question names, on the site's clock, or that it named one it cannot pin down.

A deterministic pre-read (``view_drive.named_calls``, ``view_drive.focus_calls``) answers before
the model does, and a read with no start or end is a read of today. So a pre-read asks here
first: :func:`resolve` returns the window the person named, or says they named a time it could
not resolve, in which case the pre-read does not run and the model answers with its tools. A
default window is never put in place of a time somebody named.

The words are the ones the prebuilt-chart matcher already reads (:mod:`..charts.prebuilt_match`:
month names and abbreviations, ``3rd``, a year or none, ``yesterday``, ``last Tuesday``, clock
ranges with am/pm or 24h); this module adds what a window needs on top: ``today``, every clock
range in the question rather than the first, ISO instants, the day from an earlier turn, and the
expressions that name a time without saying which (``that period``, ``then``, a lone ``9:40``).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo

from axiom.extensions.builtins.charts import prebuilt_match as pm


@dataclass(frozen=True)
class Asked:
    """What a question says about when."""

    #: the question names a time or a day (resolved or not)
    named: bool = False
    #: ``{"from", "to"}`` in UTC, when what it names resolves to one window
    window: dict[str, str] | None = None

    @property
    def unresolved(self) -> bool:
        return self.named and self.window is None


_ISO_INSTANT = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?"
_INSTANT_SPAN = re.compile(rf"({_ISO_INSTANT})\s*(?:to|through|until|-|–)\s*({_ISO_INSTANT})", re.I)
_TODAY = re.compile(r"\btoday\b", re.I)
#: "December 1 to December 5": a span the prebuilt matcher reads as its first day only.
_MD_MD = re.compile(rf"{pm._MON}\s+{pm._D}{pm._JOIN}{pm._MON}\s+{pm._D}\b{pm._Y}", re.I)
#: A clock time on its own: an instant, not a window.
_LONE_CLOCK = re.compile(r"\b\d{1,2}:\d{2}\b|\b\d{1,2}\s*(?:am|pm)\b|\b(?:noon|midnight)\b", re.I)
#: Words that name a time without saying which one.
_VAGUE = re.compile(
    r"\b(?:that|this|the\s+same|those|these)\s+(?:period|time|times|window|range|interval|span|"
    r"stretch|hour|minute|moment|morning|afternoon|evening|night|day|week)s?\b"
    r"|\bthen\b|\bearlier\b|\bago\b|\btonight\b|\bovernight\b"
    r"|\b(?:last|previous|past)\s+(?:night|week|month|hour|minutes?|run|time|session|shift)\b"
    r"|\b(?:morning|afternoon|evening)\b",
    re.I,
)
#: A part of a day: with no clock range it is not the whole day, and not a window either.
_PART_OF_DAY = re.compile(r"\b(?:morning|afternoon|evening|night)\b", re.I)


def _z(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _instant(text: str) -> datetime:
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _blank(text: str, m: re.Match[str]) -> str:
    return text[: m.start()] + " " * (m.end() - m.start()) + text[m.end() :]


def _clock_windows(text: str) -> tuple[list[tuple[int, int]], bool, str]:
    """Every clock range the text says, in minutes of the day; whether one could not be pinned to
    a day (an end before its start); and the text with them taken out."""
    found: list[tuple[int, int]] = []
    broken = False
    for rx in pm._WINDOWS:
        for m in list(rx.finditer(text)):
            h1, m1, a1, h2, m2, a2, part = m.groups()
            # A clock needs saying: "from 9 to 10 September" is two days, not two hours.
            if not (a1 or a2 or m1 or m2 or part):
                continue
            start, end = pm._clock(h1, m1, a1 or a2, part), pm._clock(h2, m2, a2 or a1, part)
            if start is None or end is None or end <= start:
                broken = True
            elif (start, end) not in found:
                found.append((start, end))
            text = _blank(text, m)
    return found, broken, text


def _days(text: str, today: date) -> tuple[bool, tuple[date, date] | None]:
    """``(named, (first, last))``: whether the text names a day, and the days it names when it
    resolves to them (``last`` inclusive)."""
    if _TODAY.search(text):
        return True, (today, today)
    span = _MD_MD.search(text)
    if span:
        m1, d1, m2, d2, y = span.groups()
        year = int(y) if y else None
        said = pm._Said(
            "range",
            (year, pm._MONTHS[m1.lower()], int(d1)),
            (year, pm._MONTHS[m2.lower()], int(d2)),
        )
    else:
        said = pm._said(text)
    if said.kind == "day":
        if said.back:
            d = today - timedelta(days=said.back)
            return True, (d, d)
        if said.weekday is not None:
            d = today - timedelta(days=(today.weekday() - said.weekday) % 7 or 7)
            return True, (d, d)
        d = pm._resolve(said.first, today, ())
        return True, ((d, d) if d else None)
    if said.kind == "range":
        a, b = pm._resolve(said.first, today, ()), pm._resolve(said.last, today, ())
        if said.first[0] is None and a and b and b < a:
            a = pm._resolve((a.year - 1, a.month, a.day), today, ())
        return True, ((a, b) if a and b and a <= b else None)
    return False, None


def _one_day(text: str, today: date) -> tuple[bool, date | None]:
    named, days = _days(text, today)
    if not named:
        return False, None
    return True, (days[0] if days and days[0] == days[1] else None)


def resolve(
    question: str, *, zone: tzinfo, earlier: Sequence[str] = (), now: datetime | None = None
) -> Asked:
    """The window ``question`` names on the site's clock ``zone``.

    A clock range with no day takes the day from the most recent of ``earlier`` (oldest first)
    that names one, and only from that one. Anything named that does not come down to one
    window (two different clock ranges, a lone clock time, ``that period`` with nothing to
    refer to, a clock range with no day anywhere) is :attr:`Asked.unresolved`.
    """
    if not isinstance(question, str):
        return Asked()
    now = now or datetime.now(UTC)
    today = now.astimezone(zone).date()
    text = question

    instants = list(_INSTANT_SPAN.finditer(text))
    if instants:
        if len(instants) > 1:
            return Asked(named=True)
        a, b = _instant(instants[0].group(1)), _instant(instants[0].group(2))
        if b <= a:
            return Asked(named=True)
        return Asked(named=True, window={"from": _z(a), "to": _z(b)})

    clocks, broken, text = _clock_windows(text)
    lone = bool(_LONE_CLOCK.search(text))
    day_named, days = _days(text, today)
    vague = bool(_VAGUE.search(text))
    named = bool(clocks or broken or lone or day_named or vague)
    if not named:
        return Asked()
    if broken or lone or len(clocks) > 1:
        return Asked(named=True)
    if day_named and days is None:
        return Asked(named=True)
    if not clocks and _PART_OF_DAY.search(text):
        return Asked(named=True)  # "yesterday morning": a part of the day, not the day

    if clocks:
        if days is not None:
            if days[0] != days[1]:
                return Asked(named=True)  # a clock range over a span of days: which day?
            day = days[0]
        else:
            day = None
            for turn in reversed(list(earlier)):
                said, day = _one_day(turn if isinstance(turn, str) else "", today)
                if said:
                    break
            if day is None:
                return Asked(named=True)
        start, end = clocks[0]
        base = datetime.combine(day, time(0), tzinfo=zone)
        return Asked(
            named=True,
            window={
                "from": _z(base + timedelta(minutes=start)),
                "to": _z(base + timedelta(minutes=end)),
            },
        )
    if days is not None:
        first = datetime.combine(days[0], time(0), tzinfo=zone)
        last = datetime.combine(days[1] + timedelta(days=1), time(0), tzinfo=zone)
        return Asked(named=True, window={"from": _z(first), "to": _z(last)})
    return Asked(named=True)  # only words like "that period": nothing to read


__all__ = ["Asked", "resolve"]
