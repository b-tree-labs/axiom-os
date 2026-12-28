# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A prebuilt chart's readings as a table, for a question that asks for rows.

"Hourly averages of the level on 10 September as a table" names a prebuilt chart
(:mod:`.prebuilt_match`) and asks for it as rows. The chart's own data, read once through the
group's verb as for the chart, is bucketed by the clock time it carries (the group's time zone)
and sent as the one table chart kind (``table`` in ``scidisplay``): a header naming each column
with the unit its values read in, a row per bucket. Without a bucket the table is a row per
series: lowest, mean, highest and when the highest was. Nothing here asks a model; no value is
made up: an empty bucket is absent, never zero.
"""

from __future__ import annotations

import copy
import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

from . import prebuilt_match as pm

#: A question asking for rows: a table, tabulated, or a list of every one.
_TABLE = re.compile(
    r"\b(?:as|in|into)\s+(?:a\s+)?table\b|\btable\s+of\b|^\s*table\b|\btabulat\w*|\btabular\b|"
    r"\bspreadsheet\b|\bas\s+rows\b|\btable\s*(?:please|pls)?\s*[.?!]?\s*$",
    re.IGNORECASE)
#: A table inside a document is a document question, not this.
_DOCUMENT_TABLE = re.compile(r"\btable\s+[a-z]?\d+\b", re.IGNORECASE)
#: Words a table question uses that name no chart: stripped before matching.
_TABLE_WORDS = re.compile(
    r"\b(?:as|in|into)\s+(?:a\s+)?table\b|\btable\s+of\b|\btable\b|\btabulat\w*|\btabular\b|"
    r"\bspreadsheet\b|\bas\s+rows\b|\b(?:hourly|half[- ]hourly)\b|\b(?:every|each|per)\s+hour\b|"
    r"\b\d+\s*[- ]?\s*min(?:ute)?s?\b|\b(?:averages?|averaged|means?)\b|\bplease\b|\bgive\s+me\b",
    re.IGNORECASE)
_MINUTES = re.compile(r"\b(\d+)\s*[- ]?\s*min(?:ute)?s?\b", re.IGNORECASE)
_HOUR = re.compile(r"\bhourly\b|\b(?:every|each|per|by)\s+hour\b|\bhours?\s+averages?\b", re.IGNORECASE)
_HALF_HOUR = re.compile(r"\bhalf[- ]hourly\b", re.IGNORECASE)
#: A row's longest table: past this the rows are coarsened, never cut.
MAX_ROWS = 200


def asks_for_table(question: str) -> bool:
    """Whether ``question`` asks for its answer as rows (and not about a table in a document)."""
    return bool(_TABLE.search(question or "")) and not _DOCUMENT_TABLE.search(question or "")


def bucket_minutes(question: str) -> int | None:
    """The bucket a question names, in minutes ("hourly" is 60, "10-minute" is 10), or None."""
    if _HALF_HOUR.search(question or ""):
        return 30
    got = _MINUTES.search(question or "")
    if got and 0 < int(got.group(1)) <= 24 * 60:
        return int(got.group(1))
    return 60 if _HOUR.search(question or "") else None


def match_for_table(question: str, groups: Sequence[pm.GroupIndex], **kw: Any) -> pm.Match | None:
    """The prebuilt chart a table question is about, its table words taken out first."""
    plain = _TABLE_WORDS.sub(" ", question or "")
    found = pm.match(f"show {plain}", groups, **kw)
    return found if found is not None and found.outcome == "chart" else None


def _num(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v)


def _scale(unit: str, values: Sequence[float]) -> tuple[float, str]:
    """``(divisor, unit)`` the values read in: the same prefix a chart's axis would take."""
    from axiom.extensions.builtins.scidisplay.chart_svg import (
        _axis_scale,  # noqa: PLC2701 - one rule for both
    )

    nums = [abs(v) for v in values if _num(v)]
    if not nums or not unit:
        return 1.0, unit
    try:
        return _axis_scale(unit, (min(nums), max(nums)))
    except ValueError:
        return 1.0, unit


def _clock(x: Any) -> tuple[str, int] | None:
    """``(day, minute of day)`` from a timestamp as served (ISO, in the group's time zone)."""
    text = str(x)
    got = re.match(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}):(\d{2})", text)
    return (got.group(1), int(got.group(2)) * 60 + int(got.group(3))) if got else None


def rows_of(data: Mapping[str, Any], *, minutes: int | None) -> dict[str, Any]:
    """The ``data.table`` document (``{columns, rows}``) of a chart's series."""
    series = [s for s in data.get("series") or [] if isinstance(s, Mapping)]
    return _bucketed(series, minutes) if minutes else _summary(series)


def _bucketed(series: Sequence[Mapping[str, Any]], minutes: int) -> dict[str, Any]:
    days = {c[0] for s in series for c in map(_clock, s.get("x") or []) if c}
    many_days = len(days) > 1
    while len(days) * math.ceil(24 * 60 / minutes) > MAX_ROWS and minutes < 24 * 60:
        minutes *= 2
    sums: dict[tuple[str, int], dict[int, list[float]]] = {}
    for i, s in enumerate(series):
        for x, y in zip(s.get("x") or [], s.get("y") or [], strict=False):
            c = _clock(x)
            if c is None or not _num(y):
                continue
            key = (c[0], c[1] // minutes * minutes)
            sums.setdefault(key, {}).setdefault(i, []).append(float(y))
    columns: list[dict[str, Any]] = [{"name": "t", "label": "Hour" if minutes == 60 else "From", "type": "str"}]
    rows: list[dict[str, Any]] = []
    scales = []
    for i, s in enumerate(series):
        means = [sum(v) / len(v) for b in sums.values() for j, v in b.items() if j == i]
        div, unit = _scale(str(s.get("unit") or ""), means)
        scales.append(div)
        columns.append({"name": f"s{i}", "label": str(s.get("name") or f"Series {i + 1}"), "unit": unit,
                        "type": "float"})
    for (day, start) in sorted(sums):
        clock = f"{start // 60:02d}:{start % 60:02d}"
        row: dict[str, Any] = {"t": f"{day} {clock}" if many_days else clock}
        for i in range(len(series)):
            got = sums[(day, start)].get(i)
            row[f"s{i}"] = sum(got) / len(got) / scales[i] if got else None
        rows.append(row)
    return {"columns": columns, "rows": rows}


def _summary(series: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    rows = []
    units = set()
    for s in series:
        pts = [(x, float(y)) for x, y in zip(s.get("x") or [], s.get("y") or [], strict=False) if _num(y)]
        if not pts:
            continue
        ys = [y for _x, y in pts]
        top = max(pts, key=lambda p: p[1])
        c = _clock(top[0])
        units.add(str(s.get("unit") or ""))
        rows.append({"series": str(s.get("name") or ""), "lowest": min(ys), "mean": sum(ys) / len(ys),
                     "highest": top[1], "at": f"{c[1] // 60:02d}:{c[1] % 60:02d}" if c else str(top[0]),
                     "unit": str(s.get("unit") or "")})
    one = len(units) == 1
    div, unit = _scale(next(iter(units)), [r[k] for r in rows for k in ("lowest", "highest")]) if one else (1.0, "")
    if one:
        for r in rows:
            for k in ("lowest", "mean", "highest"):
                r[k] = r[k] / div
    numeric = {"type": "float", **({"unit": unit} if one else {})}
    columns = [{"name": "series", "label": "Series", "type": "str"},
               {"name": "lowest", "label": "Lowest", **numeric}, {"name": "mean", "label": "Mean", **numeric},
               {"name": "highest", "label": "Highest", **numeric}, {"name": "at", "label": "Highest at", "type": "str"}]
    if not one:
        columns.append({"name": "unit", "label": "Unit", "type": "str"})
    if one and div != 1.0:
        # The values are in the shown unit; the raw rows keep theirs for nobody, so drop it.
        for r in rows:
            r.pop("unit", None)
    return {"columns": columns, "rows": rows}


def block(m: pm.Match, table: Mapping[str, Any], question: str, *, minutes: int | None) -> dict[str, Any]:
    """The answer's block: the matched chart's block, drawn as the table kind from these rows."""
    from axiom.extensions.builtins.scidisplay import suggest as sg

    out = pm.block(m, question)
    first = out["suggestions"][0]
    spec = copy.deepcopy(dict(first["spec"]))
    for key in ("encoding", "axes", "series", "display_units", "series_colours"):
        spec.pop(key, None)
    how = f"{'hourly' if minutes == 60 else f'{minutes}-minute'} means" if minutes else "lowest, mean and highest"
    spec.update({"kind": "table", "title": f"{m.title}, {m.when()}", "subtitle": f"{how}, from {m.group_name}"})
    data = {"table": dict(table)}
    key = sg._digest(data)  # noqa: SLF001 - the block's own digest of its data
    out["suggestions"] = [{"id": "table", "kind": "table", "label": spec["title"], "reason": "asked for as a table",
                           "spec": spec, "data": key}]
    out["datasets"] = {key: data}
    out["prebuilt"] = {**out["prebuilt"], "as": "table", "bucket_minutes": minutes}
    return out


def facts(m: pm.Match, table: Mapping[str, Any], *, minutes: int | None) -> tuple[str, str]:
    """``(sentence, prompt)``: the table in one sentence, and the rows a model is handed."""
    from axiom.extensions.builtins.scidisplay.numeric_format import ABSENT, display_number
    from axiom.extensions.builtins.scidisplay.units import qualify

    cols = list(table.get("columns") or [])
    rows = list(table.get("rows") or [])
    head = f"{m.title}, {m.when()} ({m.group_name})"
    if not rows:
        sentence = f"{head}: no readings to put in a table."
        return sentence, pm.note(m) if m.outcome != "chart" else f"\n\n{sentence}"
    shown = [qualify(str(c.get("label") or c["name"]), c.get("unit")) if c.get("unit") else
             str(c.get("label") or c["name"]) for c in cols]

    def cell(r: Mapping[str, Any], c: Mapping[str, Any]) -> str:
        v = r.get(c["name"])
        return ABSENT if v is None else display_number(v) if _num(v) else str(v)

    lines = [" | ".join(shown)] + [" | ".join(cell(r, c) for c in cols) for r in rows[:48]]
    more = f"\n({len(rows) - 48} more rows are in the table)" if len(rows) > 48 else ""
    sentence = f"{head}: a table of {len(rows)} row{'s' if len(rows) != 1 else ''}" + (
        f", {'hourly' if minutes == 60 else f'{minutes}-minute'} means." if minutes else ", one per series.")
    prompt = ("\n\n--- THE TABLE WITH THIS ANSWER ---\n"
              f"A table of \"{m.title}\" from the prebuilt group \"{m.group_name}\" for {m.when()} is already shown "
              "to the person, above your answer, drawn from the site's served data. Do not repeat the table or "
              "call a tool to read it again. Answer in one to three plain sentences about what the rows show.\n"
              + "\n".join(lines) + more)
    return sentence, prompt


# ---------------------------------------------------------------------------
# A filed table: a table group's chart, or a filed table named by its name or label.
# ---------------------------------------------------------------------------

#: Share of a chart title's words a question must say for the chart to be the one it names.
TITLE_COVER = 0.75


def _phrase(text: Any) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(text or "").lower()))


def match_group_chart(question: str, groups: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """The chart of a table group (``table_groups.provider``) whose title the question says.

    A chart is named when the question says at least :data:`TITLE_COVER` of its title's words, and
    two of them. The best cover wins; between equals a table is taken for a question asking for
    rows, else the first. ``{"group": the group, "graph": the chart}``, or None.
    """
    said = set(pm._tokens(_TABLE_WORDS.sub(" ", question or "")))  # noqa: SLF001 - one tokenizer
    rows = asks_for_table(question)
    best: tuple[float, int, int] | None = None
    found: dict[str, Any] | None = None
    for g in groups:
        if g.get("visibility") == "hidden":
            continue
        for graph in g.get("graphs") or []:
            words = set(pm._tokens(str(graph.get("name") or "")))  # noqa: SLF001
            hit = len(words & said)
            if not words or hit < 2 or hit / len(words) < TITLE_COVER:
                continue
            score = (hit / len(words), hit, int(rows and graph.get("kind") == "table"))
            if best is None or score > best:
                best, found = score, {"group": g, "graph": graph}
    return found


def match_filed_table(question: str, catalog: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """The filed table the question names by its name or its label, or None (none, or two)."""
    said = f" {_phrase(question)} "
    hits: dict[str, tuple[int, Mapping[str, Any]]] = {}
    for t in catalog:
        for name in (t.get("name"), t.get("title"), t.get("file_name")):
            words = _phrase(name)
            if len(words) >= 3 and f" {words} " in said and t.get("ref"):
                if len(words) > hits.get(str(t["ref"]), (0, t))[0]:
                    hits[str(t["ref"])] = (len(words), t)
    if not hits:
        return None
    ranked = sorted(hits.values(), key=lambda h: -h[0])
    if len(ranked) > 1 and ranked[0][0] == ranked[1][0]:
        return None
    return dict(ranked[0][1])


def filed_spec(table: Mapping[str, Any]) -> dict[str, Any]:
    """A table chart of a filed table's own rows, read through the table verb as its reader."""
    from . import table_groups as tg

    title = str(table.get("title") or table.get("name") or "Filed table")
    return {"schema_version": "2.0", "id": f"filed.{table.get('name') or table['ref']}", "kind": "table",
            "title": title, "subtitle": f"the filed table {table.get('name') or title}",
            "data": {"verb": {"name": tg.VERB, "params": {"dataset": str(table["ref"])}}},
            "catalog": {"origin": f"filed table {table.get('name') or title} (gold)", "verb": tg.VERB}}


def served_block(spec: Mapping[str, Any], question: str, *, group: str, group_name: str, site: str,
                 chart: str) -> dict[str, Any]:
    """The answer's block for a chart that reads a filed table: the verb is read when it is drawn."""
    from axiom.extensions.builtins.scidisplay import suggest as sg

    from . import table_groups as tg

    spec = copy.deepcopy(dict(spec))
    data = spec.pop("data")
    key = sg._digest(data)  # noqa: SLF001 - the block's own digest of its data
    kind = str(spec.get("kind") or "table")
    return {
        "kind": "chart_suggestions", "schema": sg.BLOCK_SCHEMA, "question": question,
        "profile": {"form": "prebuilt"}, "intents": [],
        "suggestions": [{"id": kind, "kind": kind, "label": str(spec.get("title") or chart),
                         "reason": f"the chart in {group_name}", "spec": spec, "data": key}],
        "more": [], "invalid": [], "datasets": {key: data},
        "source": {"verbs": [tg.VERB], "sites": [site] if site else []},
        "prebuilt": {"group": group, "group_name": group_name, "site": site, "chart": chart,
                     "title": str(spec.get("title") or chart), **({"as": "table"} if kind == "table" else {})},
    }


def served_facts(title: str, where: str, drawn: Mapping[str, Any]) -> tuple[str, str]:
    """``(sentence, prompt)`` for a chart drawn from a filed table: its rows or its series, read once."""
    from axiom.extensions.builtins.scidisplay.numeric_format import ABSENT, display_number

    notes = "".join(f"\n- {n}" for n in drawn.get("notes") or [])
    if drawn.get("table"):
        t = drawn["table"]
        names = [str(n) for n in t.get("shown") or []] or [str(c["name"]) for c in t.get("columns") or []]
        by = {str(c["name"]): c for c in t.get("columns") or []}
        heads = [str(by.get(n, {}).get("label") or n) + (f" ({by[n]['unit']})" if by.get(n, {}).get("unit") else "")
                 for n in names]
        rows = list(t.get("rows") or [])

        def cell(r: Mapping[str, Any], n: str) -> str:
            v = r.get(n)
            return ABSENT if v is None else display_number(v) if _num(v) else str(v)

        lines = [" | ".join(heads)] + [" | ".join(cell(r, n) for n in names) for r in rows[:48]]
        more = f"\n({len(rows) - 48} more rows are in the table)" if len(rows) > 48 else ""
        sentence = f"{title} ({where}): a table of {len(rows)} row{'s' if len(rows) != 1 else ''}."
        body = "\n".join(lines) + more
    else:
        series = list(drawn.get("series") or [])
        sentence = f"{title} ({where}): {len(series)} series, " + ", ".join(
            f"{s.get('name')} ({len(s.get('x') or [])} points)" for s in series[:6]) + "."
        body = sentence
    prompt = ("\n\n--- THE CHART WITH THIS ANSWER ---\n"
              f"\"{title}\" from {where} is already shown to the person, above your answer, read from the filed "
              "table. Do not repeat it or call a tool to read it again. Answer in one to three plain sentences "
              f"about what it shows.\n{body}{notes}")
    return sentence, prompt
