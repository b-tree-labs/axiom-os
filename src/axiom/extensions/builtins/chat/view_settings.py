# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A chart's setting, set from the conversation by the chart's name.

A chart's settings reach the page as declared controls that say they are settings (the list
is ``charts.settings``; a control carries ``setting``). The page tells chat which each chart
on screen has, what each is set to, what it opens on and what it takes. A clear request is
planned here without a model, precision first: the chart is found by its name (the focused
one when none is named, every chart of the screen when the person says so), the setting by
the words for it, and the value is checked against what the control takes. What comes back
is the ``set_control`` commands and the sentences the answer is to say: what changed and
what it was, or why nothing did.

Nothing here knows which settings exist. It reads them off the screen's own controls, so a
setting added to the list is one a person can ask for.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

#: The settings a chart of means over windows has, by what a control says it is.
WINDOW_IDS = ("window-length", "summary-window")
START_ID, TIME_ID, REFERENCE_ID = "windows-from", "time-shown-as", "reference"

NOTHING = "Nothing was changed."

_DURATION = (r"(?:\d+(?:\.\d+)?\s*-?\s*(?:seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)\b"
             r"|half(?:\s+an)?[- ]hour|an\s+hour|one\s+hour|a\s+minute|one\s+minute|quarter(?:\s+of\s+an)?\s+hour)")
_WINDOW_WORD = r"(?:means?|windows?|averages?|bins?|buckets?)"
_EVERY = re.compile(r"\s+(?:on|for|in|across)\s+(?:every|all|each)(?:\s+of)?(?:\s+the)?\s+(?:charts?|graphs?|plots?)"
                    r"(?:\s+(?:here|in\s+(?:this|the)\s+group))?\s*$|\s+(?:on|for|in|across)\s+(?:this|the)(?:\s+whole)?\s+group\s*$", re.I)
_ON = re.compile(r"^(?P<rest>.+)\s+(?:on|for)\s+(?:the\s+)?(?P<graph>.+?)(?:\s+(?:chart|graph|plot))?$", re.I)
_LEAD = re.compile(r"^(?:show|draw|plot|display|give\s+me)\s+(?:the\s+)?(?P<graph>.+?)\s+(?:with|as|in|at|using)\s+(?P<rest>.+)$", re.I)
_COLON = re.compile(r"^(?P<graph>[^:]{3,80}):\s*(?P<rest>.+)$")
_STOP = {"the", "a", "an", "chart", "graph", "plot", "of", "my"}


@dataclass
class Asked:
    """What a request asks of a chart's settings."""

    #: ``window``, ``start``, ``time``, ``reference``, ``set`` (a setting by its label) or ``reset``.
    what: str
    value: Any = None
    #: the setting's label as the person wrote it (``set`` and ``reset``)
    label: str = ""
    #: the chart's name as written; empty is the focused chart
    graph: str = ""
    every: bool = False


@dataclass
class Outcome:
    commands: list[dict[str, Any]] = field(default_factory=list)
    said: list[str] = field(default_factory=list)


def _seconds(text: str) -> int | None:
    from axiom.extensions.builtins.charts.settings import seconds_of

    return seconds_of(re.sub(r"\s*-\s*", " ", text.strip().lower()))


def _said(seconds: Any) -> str:
    from axiom.extensions.builtins.charts.settings import said

    return said(seconds) if isinstance(seconds, int | float) and not isinstance(seconds, bool) else str(seconds)


def _intent(rest: str) -> Asked | None:
    r = rest.strip().rstrip(".?!").strip()
    r = re.sub(r"\s*,?\s*(?:please|thanks|thank you)$", "", r, flags=re.I)
    m = re.match(r"^(?:please\s+)?reset\s+(?:the\s+)?(?P<label>(?:(?!\s(?:on|for)\s).)+)$", r, re.I)
    if m:
        return Asked("reset", label=m["label"])
    m = re.match(r"^(?:please\s+)?(?:use|make|set)\s+(?:the\s+)?(?P<ch>.+?)\s+(?:as|to\s+be)\s+(?:the\s+)?reference(?:\s+channel)?$", r, re.I)
    if m:
        return Asked("reference", value=m["ch"].strip())
    m = re.match(r"^(?:please\s+)?(?:count|start|begin|align)\s+(?:the\s+)?windows?\s+(?:from|at|to|on|by|with)\s+(?:the\s+)?"
                 r"(?P<where>clock|first\s+reading|start\s+of\s+the\s+run|run(?:'s)?\s+start|beginning)$", r, re.I)
    if m:
        return Asked("start", value="clock" if m["where"].lower() == "clock" else "first_reading")
    m = re.match(r"^(?:please\s+)?(?:show|use|label\s+(?:the\s+)?time(?:\s+axis)?\s+(?:in|as))\s+(?:the\s+)?"
                 r"(?P<how>hours\s+from\s+(?:the\s+)?start|elapsed\s+(?:hours|time)|hours|clock\s+time|clock|time\s+on\s+the\s+clock)"
                 r"(?:\s+on\s+the\s+time\s+axis)?$", r, re.I)
    if m:
        how = m["how"].lower()
        return Asked("time", value="clock" if "clock" in how else "hours")
    m = re.match(rf"^(?:please\s+)?set\s+(?:the\s+)?(?:window\s+length|summary\s+window|windows?)\s+to\s+(?P<d>{_DURATION}|\d+)$", r, re.I)
    if m:
        return Asked("window", value=m["d"])
    m = re.match(r"^(?:please\s+)?set\s+(?:the\s+)?(?P<label>.+?)\s+to\s+(?P<value>(?:(?!\s(?:on|for)\s).)+)$", r, re.I)
    if m:
        return Asked("set", label=m["label"].strip(), value=m["value"].strip())
    m = re.match(rf"^(?:please\s+)?(?:(?:use|show|draw|make|with|in|as|at)\s+)?(?P<d>{_DURATION})\s+{_WINDOW_WORD}$", r, re.I)
    if m:
        return Asked("window", value=m["d"])
    return None


def parse(question: str) -> Asked | None:
    """What a request asks of a chart's settings, or ``None`` when it is not about one."""
    q = (question or "").strip().rstrip(".?!").strip()
    if not q or len(q) > 240:
        return None
    every = bool(_EVERY.search(q))
    if every:
        q = _EVERY.sub("", q).strip()
    # "set <setting> on <chart> to <value>": the chart is named in the middle.
    m = re.match(r"^(?P<a>(?:please\s+)?set\s+(?:the\s+)?.+?)\s+(?:on|for)\s+(?:the\s+)?(?P<graph>.+?)\s+(?P<b>to\s+.+)$", q, re.I)
    if m:
        got = _intent(f"{m['a']} {m['b']}")
        if got:
            got.graph, got.every = ("" if every else m["graph"].strip()), every
            return got
    got = _intent(q)
    if got:
        got.every = every
        return got
    for pattern in (_ON, _LEAD, _COLON):
        m = pattern.match(q)
        if m:
            got = _intent(m["rest"])
            if got:
                got.graph, got.every = ("" if every else m["graph"].strip()), every
                return got
    return None


def _settings(g: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for c in g.get("controls") or [] if c.get("setting")]


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", text.lower()) if t not in _STOP}


def _named(graphs: list[dict[str, Any]], phrase: str) -> list[dict[str, Any]]:
    want = phrase.strip().lower()
    exact = [g for g in graphs if want in ((g.get("name") or "").lower(), g["key"].lower())]
    if exact:
        return exact
    tokens = _tokens(phrase)
    return [g for g in graphs if tokens and tokens <= _tokens(g.get("name") or "")]


def _title(g: dict[str, Any]) -> str:
    return g.get("name") or g["key"]


def _control(g: dict[str, Any], asked: Asked) -> tuple[dict[str, Any] | None, str]:
    """The setting of ``g`` the request means, or why it has none."""
    has = {c["setting"]: c for c in _settings(g)}
    if asked.what == "window":
        ctl = next((has[i] for i in WINDOW_IDS if i in has), None)
        return ctl, "" if ctl else f"{_title(g)} has no window length to set: it is not drawn as means over windows."
    by = {"start": START_ID, "time": TIME_ID, "reference": REFERENCE_ID}
    if asked.what in by:
        ctl = has.get(by[asked.what])
        words = {"start": "no windows to count", "time": "no time axis that can read hours from its start",
                 "reference": "no reference channel"}[asked.what]
        return ctl, "" if ctl else f"{_title(g)} has {words}."
    label = asked.label.strip().lower()
    ctl = next((c for c in has.values() if label in (c["label"].lower(), c["id"].lower(), c["id"].replace("-", " "))), None)
    if ctl is None and label:
        hits = [c for c in has.values() if _tokens(label) <= _tokens(c["label"])]
        ctl = hits[0] if len(hits) == 1 else None
    if ctl:
        return ctl, ""
    names = ", ".join(c["label"] for c in has.values())
    return None, (f"{_title(g)} has no setting called {asked.label!r} (it has: {names})." if names
                  else f"{_title(g)} has no settings chat can change.")


def _value(ctl: dict[str, Any], asked: Asked, g: dict[str, Any]) -> tuple[Any, str]:
    """The value to set, as the control takes it, or why it cannot take what was asked."""
    if asked.what == "reset":
        return ctl.get("default", ctl.get("value")), ""
    options, labels = ctl.get("options") or [], ctl.get("option_labels") or []
    raw = asked.value
    if options:
        want = str(raw).strip().lower()
        for n, o in enumerate(options):
            if want in (str(o).lower(), str(o).lower().replace("_", " "), (labels[n].lower() if n < len(labels) else "")):
                return o, ""
        shown = ", ".join((labels or [str(o) for o in options])[:12])
        return None, f"{ctl['label']} on {_title(g)} takes one of: {shown}; not {raw!r}."
    seconds = raw if isinstance(raw, int) and not isinstance(raw, bool) else _seconds(str(raw))
    lo, hi = ctl.get("min"), ctl.get("max")
    if seconds is None:
        return None, f"{ctl['label']} is a length of time, such as 10 min; not {raw!r}."
    if lo is not None and hi is not None and not lo <= seconds <= hi:
        return None, f"{ctl['label']} takes {_said(lo)} to {_said(hi)} on {_title(g)}; {_said(seconds)} is outside that."
    return seconds, ""


def _shown(ctl: dict[str, Any], value: Any) -> str:
    options, labels = ctl.get("options") or [], ctl.get("option_labels") or []
    if value in options and options.index(value) < len(labels):
        return labels[options.index(value)]
    return _said(value)


def _whole(ctl: dict[str, Any], graphs: list[dict[str, Any]]) -> dict[str, Any]:
    """``ctl`` with its choices, when a crowded screen was sent without them.

    A screen with many charts sends each list of choices once and has every other chart that
    takes the same list name the chart that carries it (``options_of``). The value is then
    still checked, and still said in the page's words.
    """
    if not ctl.get("options_cut") or ctl.get("options"):
        return ctl
    holder = next((g for g in graphs if g["key"] == ctl.get("options_of")), None)
    held = next((c for c in _settings(holder or {}) if c["id"] == ctl["id"] and c.get("options")), None)
    return {**ctl, "options": held["options"], "option_labels": held.get("option_labels") or []} if held else ctl


def plan(question: str, graphs: list[dict[str, Any]], focus: dict[str, Any] | None) -> Outcome | None:
    """The commands and the sentences for a request about a chart's setting; ``None`` when it is not one."""
    if not any(_settings(g) for g in graphs):
        return None
    asked = parse(question)
    if asked is None:
        return None
    out = Outcome()
    if asked.every:
        targets = [g for g in graphs if _control(g, asked)[0] is not None]
        if not targets:
            out.said.append(f"No chart on screen has that setting. {NOTHING}")
            return out
    elif asked.graph:
        targets = _named(graphs, asked.graph)
        if not targets:
            names = ", ".join(_title(g) for g in graphs[:12])
            out.said.append(f"There is no chart called {asked.graph!r} on screen (the charts are: {names}). {NOTHING}")
            return out
        if len(targets) > 1:
            names = " and ".join(_title(g) for g in targets[:6])
            out.said.append(f"{len(targets)} charts match {asked.graph!r}: {names}. Which one? {NOTHING}")
            return out
    elif focus is not None:
        targets = [focus]
    else:
        out.said.append(f"Which chart? No chart has focus and none was named. {NOTHING}")
        return out
    for g in targets:
        ctl, why = _control(g, asked)
        if ctl is None:
            out.said.append(f"{why} {NOTHING}")
            continue
        ctl = _whole(ctl, graphs)
        if ctl.get("options_cut") and not ctl.get("options") and asked.what != "reset":
            out.said.append(f"{ctl['label']} on {_title(g)} was not sent with its choices, because the screen has "
                            f"many charts. Open that chart's settings, or give it focus and ask again. {NOTHING}")
            continue
        value, why = _value(ctl, asked, g)
        if why:
            out.said.append(f"{why} {NOTHING}")
            continue
        was = ctl.get("value")
        if value == was:
            out.said.append(f"{_title(g)} already has {ctl['label'].lower()} {_shown(ctl, value)}.")
            continue
        sentence = f"{_title(g)}: {ctl['label'].lower()} is now {_shown(ctl, value)}; it was {_shown(ctl, was)}."
        out.said.append(sentence)
        out.commands.append({"type": "set_control", "graph": g["key"], "control": ctl["id"], "value": value,
                             "label": sentence})
    return out
