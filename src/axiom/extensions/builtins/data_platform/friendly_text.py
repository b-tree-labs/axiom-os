# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Terminal text for the everyday verbs, ending in one ``next:`` block.

Used only for ``--format text``. JSON, CSV and NDJSON are written from the
result itself and never see a ``next:`` line, so a pipe or a script reads
exactly what the verb returned.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from axiom.observation import uncertainty_words
from axiom.observation.render import reading_text

from . import friendly as fr

TEXT_VERBS = frozenset({"roles", "channels", "deposits", "latest", "show", "stats", "series", "aggregate"})

#: Most channels shown side by side in a ``show`` table before the rest are only summarised.
_MAX_COLUMNS = 6


def _table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    cells = [[str(c) for c in headers]] + [["" if c is None else str(c) for c in r] for r in rows]
    widths = [max(len(r[i]) for r in cells) for i in range(len(headers))]
    lines = ["  ".join(c.ljust(widths[i]) for i, c in enumerate(r)).rstrip() for r in cells]
    return "\n".join(lines)


def _stamp(value: Any) -> str:
    dt = fr.parse_instant(value)
    return dt.strftime("%Y-%m-%d %H:%MZ") if dt else "-"


def _num(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        return f"{value:.6g}"
    return str(value)


def _roles(value: dict[str, Any], prog: str) -> str:
    roles = (value.get("data") or {}).get("roles") or []
    if not roles:
        return "no roles are declared on this node yet"
    body = _table(
        ["role", "sites", "units", "comparable"],
        [(r.get("role"), ", ".join(r.get("sites") or []), ", ".join(r.get("units") or []) or "-",
          "yes" if r.get("comparable") else "no") for r in roles],
    )
    return body + fr.next_block(fr.next_for_roles(roles, prog))


def _channels(value: dict[str, Any], prog: str) -> str:
    data = value.get("data") or {}
    rows = data.get("channels") or []
    site = data.get("site") or ""
    head = f"{len(rows)} channel{'' if len(rows) == 1 else 's'} at {site}"
    if data.get("role"):
        head += f" for role {data['role']}"
    if not rows:
        return head
    body = _table(
        ["feed", "channel", "unit", "role", "first reading", "last reading"],
        [(r.get("feed"), r.get("channel"), r.get("unit") or "-", r.get("role") or "-",
          _stamp(r.get("first_ts")), _stamp(r.get("last_ts"))) for r in rows],
    )
    return f"{head}\n\n{body}" + fr.next_block(fr.next_for_channels(rows, site, prog))


def _deposits(value: dict[str, Any], prog: str) -> str:
    data = value.get("data") or {}
    rows = data.get("files") or []
    site = data.get("site") or ""
    counts = data.get("summary") or {}
    head = (
        f"{site}: {counts.get('landed', 0)} landed, {counts.get('declined', 0)} declined, "
        f"{counts.get('failed', 0)} failed"
    )
    if data.get("newest_reading"):
        head += f"; newest reading {_stamp(data['newest_reading'])}"
    if not rows:
        return head
    body = _table(
        ["file", "outcome", "readings", "channels", "first reading", "last reading", "why"],
        [(r.get("file"), r.get("outcome"), r.get("readings"), r.get("channels"),
          _stamp(r.get("first_ts")), _stamp(r.get("last_ts")), r.get("reason") or "") for r in rows],
    )
    return f"{head}\n\n{body}\n\nA file not listed has not been read yet."


def _latest(value: dict[str, Any], prog: str) -> str:
    data = value.get("data") or {}
    rows = data.get("readings") or []
    site = data.get("site") or ""
    head = f"latest value of {len(rows)} channel{'' if len(rows) == 1 else 's'} at {site}"
    if not rows:
        return head
    body = _table(
        ["feed", "channel", "role", "value", "unit", "uncertainty", "at"],
        [(r.get("feed"), r.get("channel"), r.get("role") or "-", _num(r.get("value")),
          r.get("unit") or "",
          uncertainty_words(r.get("uncertainty"), r.get("unit")) if r.get("ts") else "-",
          _stamp(r.get("ts")) if r.get("ts") else f"not read (last {_stamp(r.get('last_ts'))})")
         for r in rows],
    )
    note = (value.get("provenance") or {}).get("note")
    return f"{head}\n\n{body}" + (f"\n\n{note}" if note else "") + fr.next_block(fr.next_for_latest(rows, site, prog))


def _claimable(point: dict[str, Any]) -> bool:
    return uncertainty_words(point.get("uncertainty")) != "not reported"


def _coverage(points: list[dict[str, Any]]) -> str:
    """How many of a channel's points carry a bound. Counted, never combined: a bound
    across points needs their correlation, which the magnitudes do not show."""
    n = sum(1 for p in points if _claimable(p))
    return "not reported" if n == 0 else f"reported on {n} of {len(points)} points"


def _cell(point: dict[str, Any] | None) -> str:
    if point is None:
        return _num(None)
    if not _claimable(point):
        return _num(point.get("value"))
    return f"{_num(point.get('value'))} {uncertainty_words(point.get('uncertainty'))}"


def _show(value: dict[str, Any], prog: str) -> str:
    data = value.get("data") or {}
    points = data.get("series") or []
    units = data.get("units") or []
    win = data.get("window") or {}
    when = (f"{data['day']} (UTC)" if data.get("day")
            else f"{_stamp(win.get('start'))} to {_stamp(win.get('end'))}")
    head = (f"{data.get('target')} at {data.get('site')}, {when}, "
            f"{data.get('fn')} every {data.get('bucket')}" + (f", {', '.join(units)}" if units else ""))
    lines = [head]
    if data.get("defaulted_window"):
        lines.append("(no window given: showing the latest day with readings)")
    if data.get("what_a_reading_is"):
        # What a point is made of: the bucket's aggregate, of readings the feed stores its own way.
        lines.append(str(data["what_a_reading_is"]))

    by_channel: dict[str, list[dict[str, Any]]] = {}
    for p in points:
        by_channel.setdefault(str(p.get("channel")), []).append(p)
    stats = []
    for name, pts in sorted(by_channel.items()):
        vals = [p["value"] for p in pts if isinstance(p.get("value"), (int, float))]
        stats.append((name, len(pts), _num(min(vals)) if vals else "-",
                      _num(sum(vals) / len(vals)) if vals else "-", _num(max(vals)) if vals else "-",
                      _coverage(pts)))
    lines += ["", _table(["channel", "points", "min", "mean", "max", "uncertainty"], stats)]

    shown = sorted(by_channel)[:_MAX_COLUMNS]
    stamps = sorted({p["t"] for name in shown for p in by_channel[name]})
    single_day = bool(data.get("day"))
    grid = {(str(p["channel"]), p["t"]): p for name in shown for p in by_channel[name]}
    table = _table(
        ["time (UTC)", *shown],
        [((fr.parse_instant(t).strftime("%H:%M") if single_day else fr.parse_instant(t).strftime("%Y-%m-%d %H:%M")),
          *[_cell(grid.get((c, t))) for c in shown]) for t in stamps],
    )
    lines += ["", table]
    if len(by_channel) > _MAX_COLUMNS:
        lines.append(f"\n({len(by_channel) - _MAX_COLUMNS} more channel(s) summarised above; "
                     "use --format csv for every point)")
    return "\n".join(lines) + fr.next_block(fr.next_for_show(data, prog))


def _unit_of(value: dict[str, Any]) -> str | None:
    unit = value.get("unit")
    return unit.get("value") if isinstance(unit, dict) else None


def _footer(value: dict[str, Any]) -> str:
    prov = value.get("provenance") or {}
    bits = [f"{prov['rows']} rows" if prov.get("rows") is not None else "", prov.get("note") or ""]
    return "\n".join(b for b in bits if b)


def _aggregate(value: dict[str, Any], prog: str) -> str:
    """One reading line (ungrouped) or a table with an uncertainty column (grouped)."""
    data = value.get("data")
    prov = value.get("provenance") or {}
    if not isinstance(data, dict):
        return str(prov.get("note") or "no value to report")
    unit = _unit_of(value)
    head = f"{prov.get('method') or data.get('fn')} over {prov.get('source') or data.get('table')}"
    if "groups" in data:
        keys = list(data.get("group_by") or [])
        rows = [(*[g.get(k) for k in keys], _num(g.get("value")), unit or "",
                 uncertainty_words(g.get("uncertainty"), unit), g.get("rows"))
                for g in data["groups"]]
        body = _table([*keys, "value", "unit", "uncertainty", "rows"], rows)
        return "\n\n".join(b for b in (head, body, _footer(value)) if b)
    line = f"{head}: {reading_text(data.get('value'), unit, value.get('uncertainty'))}"
    return "\n".join(b for b in (line, _footer(value)) if b)


def _series(value: dict[str, Any], prog: str) -> str:
    """A table of points, each with its own bound; grouped series are named by their key."""
    data = value.get("data")
    prov = value.get("provenance") or {}
    if not isinstance(data, dict):
        return str(prov.get("note") or "no series to report")
    unit = _unit_of(value)
    head = f"{prov.get('method') or data.get('fn')} over {prov.get('source') or data.get('table')}"
    items = data.get("series") or []
    groups = ([(", ".join(f"{k}={v}" for k, v in (i.get("key") or {}).items()), i.get("points") or [])
               for i in items] if items and isinstance(items[0], dict) and "points" in items[0]
              else [("", items)])
    rows = [(name, _stamp(p.get("t")), _num(p.get("value")), unit or "",
             uncertainty_words(p.get("uncertainty"), unit), p.get("quality") or "")
            for name, pts in groups for p in pts]
    headers = ["series", "time (UTC)", "value", "unit", "uncertainty", "quality"]
    if not any(r[0] for r in rows):
        rows, headers = [r[1:] for r in rows], headers[1:]
    if not any(r[-1] for r in rows):
        rows, headers = [r[:-1] for r in rows], headers[:-1]
    return "\n\n".join(b for b in (head, _table(headers, rows), _footer(value)) if b)


def _stats(value: dict[str, Any], prog: str) -> str:
    """The table and plain lines the result already carries: one text on every surface."""
    data = value.get("data") or {}
    text = str(value.get("text") or "")
    if data.get("windows") is None and data.get("target") and (data.get("span") or {}).get("start"):
        span = data["span"]
        site = fr._site_flag(data.get("site"))
        text += fr.next_block([
            f"{prog} data stats {data['target']}{site} --start {span['start']} --end {span['end']} "
            "--window 60s --step 10s"])
    return text


_RENDERERS = {
    "stats": _stats,
    "roles": _roles,
    "channels": _channels,
    "deposits": _deposits,
    "latest": _latest,
    "show": _show,
    "series": _series,
    "aggregate": _aggregate,
}


def render(verb: str, value: Any, prog: str | None = None) -> str:
    """The text answer for ``verb``, ending in a ``next:`` block of ready-to-run lines."""
    value = value if isinstance(value, dict) else {}
    return _RENDERERS[verb](value, prog or fr.cli_name())
