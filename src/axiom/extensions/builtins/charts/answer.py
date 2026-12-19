# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""From the data an answer read to the chart it carries: at most one per answer.

The chat loop hands every tool result of a turn to :func:`collect`; at the end
of the turn :func:`block_for_turn` merges the data reads into one result and
asks :func:`.block.build` for its chart block. Nothing here asks a model which
chart: the block is the deterministic ranking, and the person switches kinds
in the browser without another question.

Kept quiet on purpose (ADR-216): no block when the turn read nothing that
draws honestly (a single bare number, a refusal, an empty window), and never
more than one block per answer.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

#: The served data-door reads whose results can be charted. Tool names are the
#: verbs with ``.`` spelled ``__`` (the tool-name convention); both are read.
DATA_READS = frozenset({"data.series", "data.show", "data.aggregate", "data.compare", "data.latest",
                        # A filed table (``dataset = "library:<item id>"``): rows and columns in ``data``.
                        "data.table"})


def is_data_read(tool_name: str) -> bool:
    return tool_name.replace("__", ".") in DATA_READS


def _envelope(result: Any) -> Mapping[str, Any] | None:
    """The data-door envelope inside a tool result, unwrapped."""
    cur = result
    for _ in range(3):
        if not isinstance(cur, Mapping):
            return None
        if cur.get("error") or cur.get("ok") is False:
            return None
        if isinstance(cur.get("data"), (Mapping, list)):
            return cur
        cur = cur.get("value")
    return None


def _unit(env: Mapping[str, Any], row: Mapping[str, Any] | None = None) -> str:
    if row and row.get("unit"):
        return str(row["unit"])
    u = env.get("unit")
    if isinstance(u, Mapping):
        return str(u.get("value") or "")
    data = env.get("data") or {}
    units = data.get("units") if isinstance(data, Mapping) else None
    if isinstance(units, Sequence) and units and not isinstance(units, str):
        return str(units[0] or "")
    return str(u or "")


def _name(args: Mapping[str, Any], data: Mapping[str, Any]) -> str:
    for k in ("target", "channel", "column"):
        v = args.get(k)
        if isinstance(v, str) and v:
            return v
    chans = args.get("channels")
    if isinstance(chans, Sequence) and len(chans) == 1 and not isinstance(chans, str):
        return str(chans[0])
    return str(data.get("column") or "value")


def read_to_result(tool_name: str, args: Mapping[str, Any], result: Any) -> dict[str, Any] | None:
    """One data read as something ``suggest`` reads, or None when it holds no drawable data."""
    env = _envelope(result)
    if env is None:
        return None
    data = env["data"]
    if isinstance(data, list):
        data = {"series": data}
    rows = data.get("series")
    if isinstance(rows, list) and rows:
        out: list[dict[str, Any]] = []
        if all(isinstance(r, Mapping) and isinstance(r.get("points"), list) for r in rows):
            for r in rows:
                key = r.get("key") or {}
                label = " ".join(str(v) for v in key.values()) if isinstance(key, Mapping) else str(key)
                pts = [p for p in r["points"] if isinstance(p, Mapping)]
                out.append({"name": label or _name(args, data), "unit": _unit(env, pts[0] if pts else None),
                            "x": [p.get("t") for p in pts], "y": [p.get("value") for p in pts]})
        else:
            by: dict[str, dict[str, Any]] = {}
            for r in rows:
                if not isinstance(r, Mapping) or "value" not in r:
                    continue
                label = str(r.get("channel") or r.get("target") or _name(args, data))
                s = by.setdefault(label, {"name": label, "unit": _unit(env, r), "x": [], "y": []})
                s["x"].append(r.get("t") or r.get("ts") or r.get("time"))
                s["y"].append(r.get("value"))
            out = list(by.values())
        out = [s for s in out if any(isinstance(v, (int, float)) for v in s["y"])]
        return {"series": out} if out else None
    table_rows = data.get("rows")
    if isinstance(table_rows, list) and table_rows and all(isinstance(r, Mapping) for r in table_rows):
        # A rows table (a filed table read): the columns carry units and which column is whose
        # uncertainty; ``x``, ``y`` and ``group_by`` in the request choose the axes and the series,
        # and where the request names none the suggester reads them from the question.
        out_t: dict[str, Any] = {"rows": [dict(r) for r in table_rows]}
        if isinstance(data.get("columns"), list):
            out_t["columns"] = [dict(c) for c in data["columns"] if isinstance(c, Mapping)]
        if isinstance(env.get("units"), Mapping):
            out_t["units"] = {str(k): str(v) for k, v in env["units"].items() if v}
        for key in ("x", "y", "group_by"):
            if key in args and args[key] is not None:
                out_t[key] = args[key]
        return out_t
    groups = data.get("groups")
    if isinstance(groups, list) and groups:
        by_cols = [str(g) for g in data.get("group_by") or []]
        table = []
        for g in groups:
            if not isinstance(g, Mapping):
                continue
            row = {c: g.get(c) for c in by_cols}
            row[str(data.get("fn") or "value")] = g.get("value")
            table.append(row)
        unit = _unit(env)
        return {"rows": table, "units": {str(data.get("fn") or "value"): unit} if unit else {}}
    # A hierarchy: a nested {name, children}, bare or under ``tree``.
    tree = data.get("tree") if isinstance(data.get("tree"), Mapping) else data
    if isinstance(tree.get("children"), list) and tree["children"]:
        return dict(tree)
    if isinstance(data.get("value"), (int, float)):
        return {"value": data["value"], "unit": _unit(env), "label": _name(args, data)}
    return None


def merge(results: Sequence[Mapping[str, Any]]) -> Any:
    """The turn's reads as one result: series sets join; otherwise the last read stands."""
    series = [s for r in results for s in (r.get("series") or [])]
    if series:
        seen: dict[str, int] = {}
        for s in series:
            seen[s["name"]] = seen.get(s["name"], 0) + 1
        return {"series": series}
    return results[-1] if results else None


def collect(reads: list[tuple[str, dict[str, Any], Any]], tool_name: str, args: Any, result: Any) -> None:
    """Keep one tool result for the turn's chart, if it is a data read."""
    if is_data_read(tool_name) and isinstance(result, Mapping):
        reads.append((tool_name, dict(args or {}), result))


#: The reads whose points are stored readings (or stretches of them): the only ones a chart
#: says "what a reading is" of. A table, a comparison or a grouped total draws none.
READING_READS = frozenset({"data.series"})


def _stretch_seconds(bucket: Any) -> int | None:
    """A read's bucket (``1 minute``, ``15m``) in seconds, or None when it names none."""
    from axiom.extensions.builtins.data_platform.friendly import WindowError, interval_seconds

    try:
        return interval_seconds(str(bucket)) or None
    except (WindowError, ValueError, KeyError):
        return None


def stored_channels(reads: Sequence[tuple[str, Mapping[str, Any], Any]]) -> list[dict[str, Any]]:
    """What each read knows of the stored readings behind its points, one entry per series.

    Handed as it is to ``figure_facts.reading_facts``, which decides what may be said: the
    points' instants, the stretch each point covers, how many stored readings a point holds on
    average (the rows gold matched over the points served) and the derivation labels gold counted.
    """
    out: list[dict[str, Any]] = []
    for tool, args, result in reads:
        env = _envelope(result) if tool.replace("__", ".") in READING_READS else None
        data = env["data"] if env else None
        rows = data.get("series") if isinstance(data, Mapping) else None
        if not isinstance(rows, list) or not rows:
            continue
        grouped = all(isinstance(r, Mapping) and isinstance(r.get("points"), list) for r in rows)
        groups = [(" ".join(str(v) for v in (r.get("key") or {}).values()), r["points"]) for r in rows] if grouped \
            else [(str(rows[0].get("channel") or rows[0].get("target") or ""), rows)]
        comp = (env.get("provenance") or {}).get("composition") or {}
        matched = max((sum(int(n or 0) for n in col.values()) for col in comp.values() if isinstance(col, Mapping)),
                      default=0)
        served = sum(len(points) for _, points in groups)
        stretch = _stretch_seconds(data.get("bucket"))
        for label, points in groups:
            one: dict[str, Any] = {"name": label or _name(args, data),
                                   "times": [p.get("t") for p in points if isinstance(p, Mapping)]}
            if stretch:
                one["bucket_s"] = stretch
                if matched and served:
                    one["per_bucket"] = matched / served
            if isinstance(comp.get("derivation"), Mapping):
                one["derivation"] = comp["derivation"]
            out.append(one)
    return out


def _named(args: Mapping[str, Any], *keys: str) -> list[str]:
    found: list[str] = []
    for k in keys:
        v = args.get(k)
        found.extend([v] if isinstance(v, str) and v else
                     [str(x) for x in v if x] if isinstance(v, Sequence) and not isinstance(v, str) else [])
    return found


def block_for_turn(question: str, reads: Sequence[tuple[str, Mapping[str, Any], Any]], *,
                   width: int = 720, state_dir: Any = None, principal: Any = "") -> dict[str, Any] | None:
    """The one chart block this answer carries, or None.

    The block says what the shared chart card needs beside the picture, each from the function
    the Charts page uses: what a stored reading is (``figure_facts.reading_facts``) and, for a
    chart of one site, the event families the node offers ``principal`` for it
    (``role_groups.site_event_layers``). With no ``state_dir`` there is no registry to ask.
    """
    from axiom.extensions.builtins.scidisplay.suggest import SuggestError

    from . import block

    found = [r for r in (read_to_result(n, a, res) for n, a, res in reads) if r]
    if not found:
        return None
    merged = merge(found)
    verbs = sorted({n.replace("__", ".") for n, _a, _r in reads})
    sites = sorted({str(a.get("site")) for _n, a, _r in reads if a.get("site")})
    source = {"verbs": verbs, **({"sites": sites} if sites else {})}
    from axiom.extensions.builtins.scidisplay import figure_facts as fx

    layers = None
    if state_dir is not None and len(sites) == 1:
        from . import role_groups

        try:
            layers = role_groups.site_event_layers(
                sites[0], state_dir, principal=principal,
                feeds=sorted({f for _n, a, _r in reads for f in _named(a, "feed", "feeds")}),
                channels=sorted({c for _n, a, _r in reads for c in _named(a, "channel", "channels", "target")}))
        except Exception:  # noqa: BLE001 - layers are chrome; the chart stands without them
            layers = None
    try:
        return block.build(merged, question, source=source, width=width,
                           reading=fx.reading_facts(stored_channels(reads)), event_layers=layers)
    except SuggestError:
        return None


__all__ = ["DATA_READS", "block_for_turn", "collect", "is_data_read", "merge", "read_to_result", "stored_channels"]
