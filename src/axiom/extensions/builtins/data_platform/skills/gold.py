# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Generic answering over the served tiers (ADR-115).

Read-only verbs that let a base install answer quantitative questions about
whatever it has ingested, with no domain code:

``aggregate``  one deterministic aggregate
``series``     a bucketed series (the analytics tool's input shape)
``roles``      which quantities the fleet can answer, and where
``compare``    one quantity across sites, on a shared time axis

What exists and what shape it has are ``catalog`` and ``describe``, which
answer for every tier and live in :mod:`.medallion`.

The executor (validation, filter grammar, tier guard, envelope) lives in
:mod:`..gold_query` and is unit-tested without a database. These wrappers own
only connection handling and the ``SkillResult`` shape, so the security
properties are proven where they are implemented rather than through the DB.
"""

from __future__ import annotations

import time
from typing import Any

from axiom.infra.skills import SkillContext, SkillResult

from .. import gold_query as gq
from ..query_timeout import note_if_timeout


def _access_tiers(params: dict[str, Any], ctx: SkillContext) -> tuple[str, ...]:
    """Access tiers this caller may read.

    Named for the access-control axis, not the medallion one: ``tier`` on
    these verbs means bronze/silver/gold, and one word cannot mean both.

    Defaults to ``public`` only. A caller cannot widen its own tiers by passing
    a parameter — that would make the guard decorative — so an explicit
    ``tiers`` is honoured only when the principal is the node owner, and even
    then the table's own tier column is what does the filtering.
    """
    declared = params.get("tiers")
    if declared and getattr(getattr(ctx, "principal", None), "assured", False):
        return tuple(str(t) for t in declared)
    return ("public",)


def _restricted(params: dict[str, Any]) -> frozenset[str]:
    return frozenset(str(t) for t in (params.get("restricted_tables") or ()))


def _group_by(params: dict[str, Any]) -> tuple[str, ...]:
    """``group_by`` as a tuple, accepting a comma-separated string from the CLI."""
    raw = params.get("group_by") or ()
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.split(",")]
    return tuple(str(c) for c in raw if str(c).strip())


def _allow_mixed(params: dict[str, Any]) -> bool:
    """Whether the caller has stated that a blended population is intended.

    Default false. Summarising a measurement and a prediction into one number
    has to be something a caller asked for in words, not something they get by
    omitting an argument.
    """
    return bool(params.get("allow_mixed", False))


def _site_scope() -> str | None:
    """The one site this request's credential is held to, or ``None`` for an operator.

    Read where the query is built, not where the call arrives: a verb that takes a
    table and a filter names its site INSIDE the filter, or omits it, so the
    argument-level site check cannot see it. The scope is applied as a predicate the
    caller's filter cannot remove (see :func:`..gold_query.scope_clause`).
    """
    from axiom.infra.site_authority import tenant_scope

    return tenant_scope()


def _site_read(params: dict[str, Any]):
    """Which site this read covers: the one function every SQL-building gold verb asks.

    The credential's own site when it is held to one; otherwise what the request named
    (``site``, or ``*`` for every site) or, when it named none, this node's home site.
    The predicate is built in :func:`..gold_query.site_predicate`, which also refuses a
    held caller naming another site and writes the site into the answer's method.
    """
    from axiom.infra.site_authority import read_scope

    return read_scope(params.get("site"))


_GUARD = None


def meter_key(principal: Any) -> str:
    """Whose budget a read is charged to (ADR-157): the verified principal and the key it presented.

    One principal may hold several keys, and each key is metered on its own. A caller with no
    identity is ``@anonymous``, which has its own, smallest bucket.
    """
    handle = getattr(principal, "handle", None) or "@anonymous"
    credential = getattr(principal, "credential_id", None)
    return f"{handle}#{credential}" if credential and handle != "@anonymous" else handle


def _guard():
    """The process's serving guard (ADR-157), built on first use."""
    global _GUARD
    if _GUARD is None:
        from axiom.infra import serving_guard as sgm

        _GUARD = sgm.ServingGuard(sgm.load_policy())
    return _GUARD


def _run(
    params: dict[str, Any],
    ctx: SkillContext,
    fn,
    *,
    verb: str = "data.gold",
    cost_class: str | None = None,
    pre=None,
) -> SkillResult:
    """Admit the call, open a read-only connection, hand the cursor to ``fn``.

    The limits live HERE, at the one door every gold verb passes through
    (ADR-157): admission (suspension, declared cost class, per-principal rate
    and concurrency) comes first, then ``pre(budget)`` — the cheap preflight
    that can refuse or reshape BEFORE a connection is paid for — and only
    then the query. The connection string comes from the deployment
    (environment or platform config), never from ``params``: a caller cannot
    redirect the database (prd-gold-serving-safeguards Phase 0.2).
    """
    from axiom.infra import serving_guard as sgm

    from .._dsn import dsn_source, resolve_dsn
    from ..read_target import ask, resolve_read_target

    target = resolve_read_target()
    if target.where == "binding":
        # This install does not hold the medallion. The read follows the
        # binding. It must not open postgres here, and it must not fall into
        # the kit sandbox. Nor is it admitted here: the node's door meters it
        # under the key the binding presents, which is the caller's verified
        # identity. Admitting it here too charged every bound reader on this
        # install to one local, unverified identity in the anonymous class,
        # so readers holding different keys shared one tiny bucket.
        return ask(target, verb=verb, params=params)

    guard = _guard()
    outcome = guard.admit(
        verb=verb,
        cost_class=cost_class,
        caller_class=sgm.caller_class(
            surface=getattr(ctx, "surface", None),
            assured=getattr(getattr(ctx, "principal", None), "assured", False),
        ),
        principal=meter_key(getattr(ctx, "principal", None)),
    )
    if not outcome.allowed:
        return SkillResult(ok=False, errors=[f"refused: {outcome.reason}"])

    try:
        if pre is not None:
            refusal = pre(outcome.budget)
            if refusal is not None:
                return refusal

        try:
            import psycopg2
        except ImportError:
            return SkillResult(ok=False, errors=["psycopg2 is not installed"])

        try:
            dsn = resolve_dsn()
        except Exception as exc:  # noqa: BLE001
            return SkillResult(ok=False, errors=[f"no database: {exc}"])

        conn = None
        started = time.monotonic()
        try:
            conn = psycopg2.connect(dsn, connect_timeout=15)
            conn.set_session(readonly=True, autocommit=True)
            with conn.cursor() as cur:
                value = fn(cur)
            return SkillResult(ok=True, value=value)
        except gq.GoldQueryError as exc:
            # Caller error (unknown table/column, bad filter, tier refusal) — a
            # typed message, not a database traceback. A refusal that names what would
            # succeed also says it as data (`unmet[].hints`), so a table offers the fix.
            hints = list(getattr(exc, "hints", None) or [])
            unmet = [{
                "id": "table.refused", "why": str(exc),
                "fix": "; ".join(str(h.get("label", "")) for h in hints if h.get("label")),
                "hints": hints,
            }] if hints else []
            return SkillResult(ok=False, errors=[str(exc)], unmet=unmet)
        except Exception as exc:  # noqa: BLE001
            # Name the verb and how long it ran when the database cancelled it (#2683).
            note_if_timeout(
                exc, verb=verb, elapsed_s=time.monotonic() - started,
                source=str(params.get("table") or "") or None,
            )
            # WHERE the DSN came from, not just what it was (#1064). A request
            # can no longer carry one (ADR-157 Phase 0.2), so the source is
            # always the deployment's: an env var belongs to whoever set it,
            # the platform default means nothing was configured at all.
            return SkillResult(
                ok=False,
                errors=[f"{type(exc).__name__}: {exc}", f"database: {dsn_source()}"],
            )
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
    finally:
        outcome.release()


def _filed(params: dict[str, Any], ctx: SkillContext, *, verb: str, cost_class: str, answer) -> SkillResult:
    """A filed-table read: gold (``gold.filed_tables``, ``gold.filed_table_rows``) through the one
    door every gold verb passes (admission, the binding, a read-only connection), scoped by the
    labels the rows carry for the caller the gate verified."""
    from axiom.infra.site_authority import caller_site

    from .. import filed_tables as ft

    handle = str(getattr(getattr(ctx, "principal", None), "handle", "") or "")

    def _fn(cur):
        try:
            return answer(cur, handle, caller_site() or _site_scope())
        except (ft.NotServed, ft.BadRequest) as exc:
            raise gq.GoldQueryError(f"refused: {exc}") from None
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ in ("UndefinedTable", "InvalidSchemaName"):
                # No table has been filed and conformed on this node yet: nothing to read.
                raise gq.GoldQueryError(f"refused: {ft.NotServed('no filed table has been conformed on this node')}") from None
            raise

    return _run(params, ctx, _fn, verb=verb, cost_class=cost_class)


#: How a consumer reads a filed table, said once in the catalog.
_FILED_HOW = ('data.table with dataset "library:<item id>" (optional: columns, where, sort, limit, offset); '
              "the answer carries each column's unit and the uncertainty columns paired with their quantity")


def _filed_catalog(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    from .. import filed_tables as ft

    def answer(cur, handle, site):
        try:
            listed = ft.catalog(cur, principal=handle, site_scope=site)
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ not in ("UndefinedTable", "InvalidSchemaName"):
                raise
            listed = []  # nothing filed here yet
        return {
            "data": {"filed_tables": listed, "how_to_read": _FILED_HOW},
            "provenance": {"source": ft.FILED_TABLES, "tier": "gold",
                           "method": "filed tables this caller may read", "rows": len(listed)},
        }

    return _filed(params, ctx, verb="data.tables", cost_class="lookup", answer=answer)


def tables(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """List the gold tier's tables/views, and the filed tables the caller may read.

    ``source = "library"`` lists only the filed tables (each with its reference, title,
    columns, row count, filer and filed date).
    """
    if str(params.get("source") or "").lower() == "library":
        return _filed_catalog(params, ctx)
    result = _run(
        params, ctx, lambda cur: gq.list_tables(cur),
        verb="data.tables", cost_class="lookup",
    )
    value = result.value
    if result.ok and isinstance(value, dict) and isinstance(value.get("data"), dict) \
            and "filed_tables" not in value["data"]:
        filed = _filed_catalog(params, ctx)
        if filed.ok and filed.value["data"]["filed_tables"]:
            value["data"].update(filed.value["data"])
    return result


def describe(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Columns + types for one gold table."""
    table = params.get("table")
    if not table:
        return SkillResult(ok=False, errors=["`table` is required"])
    return _run(
        params, ctx, lambda cur: gq.describe(cur, str(table)),
        verb="data.describe", cost_class="lookup",
    )


def aggregate(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """One deterministic aggregate (sum/mean/min/max/std/count) of a column."""
    table, column, fn = params.get("table"), params.get("column"), params.get("fn")
    missing = [k for k, v in (("table", table), ("column", column), ("fn", fn)) if not v]
    if missing:
        return SkillResult(ok=False, errors=[f"required: {', '.join(missing)}"])
    from axiom.infra import serving_guard as sgm

    def _agg_pre(budget) -> SkillResult | None:
        required = sgm.missing_required_filters(
            required=_guard().policy.table_policy(str(table)).required_filters,
            filter_text=params.get("filter"),
            group_by=_group_by(params),
        )
        if required:
            col = required[0]
            return SkillResult(
                ok=False,
                errors=[
                    f"refused: {table} requires a filter on "
                    f"{', '.join(required)} (the index prefix; measured about "
                    f"3,000x cheaper); add filter=\"{col} = '...'\" or "
                    f"group_by={col}"
                ],
            )
        return None

    scope = _site_read(params)
    return _run(
        params,
        ctx,
        lambda cur: gq.aggregate(
            cur,
            table=str(table),
            column=str(column),
            fn=str(fn),
            window=params.get("window"),
            filter=params.get("filter"),
            group_by=_group_by(params),
            allow_mixed=_allow_mixed(params),
            access_tiers=_access_tiers(params, ctx),
            restricted_tables=_restricted(params),
            include_synthetic=bool(params.get("include_synthetic")),
            allow_mixed_units=bool(params.get("allow_mixed_units")),
            site_scope=scope,
            include_bad=bool(params.get("include_bad")),
        ),
        verb="data.aggregate",
        cost_class="aggregate",
        pre=_agg_pre,
    )


def _bound_series(
    value: dict[str, Any],
    *,
    req_window: float | None,
    req_bucket: float | None,
    eff_bucket: str,
    reshaped: bool,
    max_points: int,
) -> dict[str, Any]:
    """The served block leads, and the points fit the budget (ADR-157).

    The preflight widened the bucket from the window estimate; this is the
    backstop for what an estimate cannot see (grouped series multiply the
    points by the group count). Sampling is even across the whole result —
    never its oldest slice — and the block says what was done, first.
    """
    from axiom.infra import serving_guard as sgm

    data = value.get("data") or {}
    series_val = data.get("series") or []
    grouped = bool(series_val) and isinstance(series_val[0], dict) and "points" in series_val[0]
    lists = [g["points"] for g in series_val] if grouped else [series_val]
    total = sum(len(pts) for pts in lists)
    sampled = False
    if total > max_points and lists:
        share = max(1, max_points // len(lists))
        if grouped:
            for g in series_val:
                g["points"] = sgm.sample_evenly(g["points"], share)
        else:
            data["series"] = sgm.sample_evenly(series_val, max_points)
            lists = [data["series"]]
        sampled = True
        total = sum(len(g["points"]) for g in series_val) if grouped else len(data["series"])

    stamps = [p["t"] for pts in lists for p in pts if p.get("t") is not None]
    covered = (str(min(stamps)), str(max(stamps))) if stamps else None
    served = sgm.served_block(
        requested_window_seconds=req_window,
        requested_bucket_seconds=req_bucket,
        effective_bucket_seconds=sgm.interval_seconds(eff_bucket),
        returned_points=total,
        covered=covered,
        reduced=reshaped or sampled,
    )
    return {"served": served, **value}


def series(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """A bucketed series from a gold table."""
    table, column = params.get("table"), params.get("column")
    bucket, time_column = params.get("bucket"), params.get("time_column")
    missing = [
        k
        for k, v in (
            ("table", table),
            ("column", column),
            ("bucket", bucket),
            ("time_column", time_column),
        )
        if not v
    ]
    if missing:
        return SkillResult(ok=False, errors=[f"required: {', '.join(missing)}"])

    from axiom.infra import serving_guard as sgm

    # The spellings a caller writes: ``gold.signals`` for the table its answers name, and
    # ``1h`` for a bucket, as ``data.show`` takes it. Read here, before the budget and the
    # table's policy are looked up under either.
    table = gq.bare_table(table)
    bucket = gq.interval_literal(bucket)
    req_bucket = sgm.interval_seconds(str(bucket))
    req_window = sgm.window_seconds(params.get("window"))
    cell: dict[str, Any] = {}
    scope = _site_read(params)

    def _pre(budget) -> SkillResult | None:
        cell["budget"] = budget
        required = sgm.missing_required_filters(
            required=_guard().policy.table_policy(str(table)).required_filters,
            filter_text=params.get("filter"),
            group_by=_group_by(params),
        )
        if required:
            col = required[0]
            return SkillResult(
                ok=False,
                errors=[
                    f"refused: {table} requires a filter on "
                    f"{', '.join(required)} (the index prefix; measured about "
                    f"3,000x cheaper); add filter=\"{col} = '...'\" or "
                    f"group_by={col}"
                ],
            )
        if req_bucket is None:
            return None  # an invalid bucket gets gq.series' grammar error
        plan = sgm.preflight_series(
            window_seconds=req_window, bucket_seconds=req_bucket, budget=budget
        )
        if plan.refused:
            return SkillResult(
                ok=False, errors=[f"refused: {plan.reason}; {plan.cheaper_call}"]
            )
        cell["plan"] = plan
        return None

    def _fn(cur):
        plan = cell.get("plan")
        eff_bucket = str(bucket)
        if plan is not None and plan.reshaped:
            eff_bucket = sgm.format_interval(plan.bucket_seconds)
        # A coarse ask reads the declared rollup, so wide windows stop
        # re-reading raw rows the deployment already summarised (Phase 3.1).
        # Reshaping first means a widened bucket can newly qualify.
        eff_table = sgm.choose_rollup(
            policy=_guard().policy,
            table=str(table),
            bucket_seconds=sgm.interval_seconds(eff_bucket),
        ) or str(table)
        value = gq.series(
            cur,
            table=eff_table,
            column=str(column),
            bucket=eff_bucket,
            time_column=str(time_column),
            fn=str(params.get("fn") or "mean"),
            window=params.get("window"),
            filter=params.get("filter"),
            group_by=_group_by(params),
            allow_mixed=_allow_mixed(params),
            access_tiers=_access_tiers(params, ctx),
            restricted_tables=_restricted(params),
            include_synthetic=bool(params.get("include_synthetic")),
            allow_mixed_units=bool(params.get("allow_mixed_units")),
            site_scope=scope,
            include_bad=bool(params.get("include_bad")),
        )
        budget = cell.get("budget")
        bounded = _bound_series(
            value,
            req_window=req_window,
            req_bucket=req_bucket,
            eff_bucket=eff_bucket,
            reshaped=bool(plan is not None and plan.reshaped),
            max_points=budget.max_points if budget is not None else 10_000,
        )
        if eff_table != str(table):
            bounded["served"]["source_table"] = eff_table
        return bounded

    return _run(
        params, ctx, _fn, verb="data.series", cost_class="series", pre=_pre
    )


def roles(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Which quantities the fleet can answer, and which sites answer each."""
    return _run(
        params, ctx,
        lambda cur: gq.roles(
            cur,
            include_synthetic=bool(params.get("include_synthetic")),
            site_scope=_site_read(params),
        ),
        verb="data.roles", cost_class="lookup",
    )


def compare(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """One quantity across sites, on a shared time axis."""
    role, bucket = params.get("role"), params.get("bucket")
    missing = [k for k, v in (("role", role), ("bucket", bucket)) if not v]
    if missing:
        return SkillResult(ok=False, errors=[f"missing required param(s): {', '.join(missing)}"])
    raw = params.get("sites") or ()
    sites = tuple(s.strip() for s in raw.split(",")) if isinstance(raw, str) else tuple(raw)
    return _run(
        params, ctx,
        lambda cur: gq.compare(
            cur,
            role=str(role),
            bucket=str(bucket),
            sites=tuple(s for s in sites if s),
            fn=str(params.get("fn") or "mean"),
            window=params.get("window"),
            tiers=_access_tiers(params, ctx),
            include_synthetic=bool(params.get("include_synthetic")),
            allow_mixed_units=bool(params.get("allow_mixed_units")),
            site_scope=_site_read(params),
        ),
        verb="data.compare", cost_class="aggregate",
    )


def uncertainty_coverage(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """How much of the served surface can say how well it is known.

    A verb rather than a view, because a surface nobody knows to query is a
    surface that does not exist. The apparatus for carrying uncertainty can
    be complete and correct while nothing upstream declares anything, and in
    that state every aggregate reports `claimable: false` and no check
    anywhere fails.
    """
    return _run(
        params,
        ctx,
        lambda cur: gq.uncertainty_coverage(
            cur,
            site=str(params["site"]) if params.get("site") else None,
            include_sources=params.get("include_sources", True) is not False,
            site_scope=_site_scope(),
        ),
        verb="data.uncertainty_coverage", cost_class="lookup",
    )

def stats(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Statistics over a window of readings (``data.stats``; the skill is :mod:`.stats`).

    Named here because the node's read door serves a bound install's verb by the gold skill of the
    same name (``read_api``), and this is one of them.
    """
    from . import stats as _stats

    return _stats.run(params, ctx)


__all__ = [
    'aggregate', 'compare', 'describe', 'profile', 'roles', 'series', 'serving_report', 'stats', 'table',
    'tables', 'uncertainty_coverage',
]


# ------------------------------------------------------------------ the table (ADR-217)


def _caller(ctx: SkillContext) -> str:
    from axiom.infra import serving_guard as sgm

    return sgm.caller_class(
        surface=getattr(ctx, "surface", None),
        assured=getattr(getattr(ctx, "principal", None), "assured", False),
    )


def _parse_where(entry: Any) -> dict[str, Any]:
    """A ``where`` predicate from a mapping, or the terminal's ``column op value[,value]``."""
    if isinstance(entry, dict):
        return entry
    parts = str(entry).split(None, 2)
    if len(parts) < 2:
        raise ValueError(f"where {entry!r}: expected 'column op value'")
    column, op = parts[0], parts[1]
    if op in ("is_null", "not_null"):
        return {"column": column, "op": op}
    raw = parts[2] if len(parts) > 2 else ""

    def lit(text: str) -> Any:
        text = text.strip()
        try:
            return int(text)
        except ValueError:
            pass
        try:
            return float(text)
        except ValueError:
            return text.strip("'\"")

    if op in ("between", "in", "not_in"):
        return {"column": column, "op": op, "value": [lit(v) for v in raw.split(",")]}
    return {"column": column, "op": op, "value": lit(raw)}


def _spec_for(params: dict[str, Any], cur=None):
    """The TableSpec to answer: ``spec`` as given, or one built from ``dataset`` and friendly flags.

    The friendly form is what a terminal and an agent can type: every column of
    the gold relation, typed from the catalogue, sortable where the database can
    sort it without sorting the result.
    """
    from axiom.extensions.builtins.scidisplay import table_spec as ts

    from .. import table_door as td

    raw = params.get("spec")
    if raw is not None:
        doc = dict(raw)
    else:
        dataset = params.get("dataset") or params.get("table")
        if not dataset:
            raise ValueError("give `spec` (a TableSpec 2.0 document) or `dataset` (a gold table)")
        rel = td.load_relation(cur, str(dataset))
        columns = []
        for name, info in rel.columns.items():
            kind = "quality" if name == "quality" else "time" if info.temporal else \
                "number" if info.numeric else ""
            # Every column is offered for sorting; the door then answers whether the
            # database can sort by it, and when it cannot, says which index would.
            col = {"id": name, "label": name.replace("_", " ").capitalize(), "sortable": True}
            if kind:
                col["type"] = kind
            columns.append(col)
        sorts = []
        for entry in params.get("sort") or ():
            column, _, direction = str(entry).partition(":")
            sorts.append({"column": column, "direction": direction or "asc"})
        doc = {
            "schema_version": "2.0", "kind": "rows", "title": f"gold.{dataset}",
            "source": {"type": "verb", "verb": "data.table", "args": {"dataset": str(dataset)}},
            "columns": columns,
        }
        if sorts:
            doc["sort"] = sorts
        where = [_parse_where(w) for w in (params.get("where") or ())]
        if where or params.get("search"):
            doc["filter"] = {**({"where": where} if where else {}),
                             **({"search": params["search"]} if params.get("search") else {})}
    window = dict(doc.get("window") or {})
    for key in ("offset", "limit", "cursor"):
        if params.get(key) is not None:
            window[key] = int(params[key]) if key != "cursor" else str(params[key])
    if window:
        doc["window"] = {"offset": 0, "limit": ts.WINDOW_LIMIT_DEFAULT, "cursor": None, **window}
    return ts.parse_document(doc)


def table(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """One window of a TableSpec over gold: keyset-paged, sort and filter pushed down (ADR-217)."""
    from axiom.extensions.builtins.scidisplay import table_spec as ts

    from .. import filed_tables as ft
    from .. import table_door as td

    ref = params.get("dataset") or params.get("table")
    if params.get("spec") is None and ft.is_ref(ref):
        # A table filed in the library (``library:<item id>``): read from gold, under the labels
        # its item carried there, in the same envelope.
        def answer(cur, handle, site):
            env = ft.read(cur, str(ref), params, principal=handle, site_scope=site)
            env["text"] = ft.render_text(env)
            return env

        return _filed(params, ctx, verb="data.table", cost_class="series", answer=answer)

    cell: dict[str, Any] = {}

    def _pre(budget) -> SkillResult | None:
        cell["budget"] = budget
        if params.get("spec") is None and not (params.get("dataset") or params.get("table")):
            return SkillResult(ok=False, errors=["give `spec` (a TableSpec 2.0 document) or `dataset`"])
        return None

    def _fn(cur):
        try:
            spec = _spec_for(params, cur)
        except (ts.TableSpecError, ValueError) as exc:
            raise gq.GoldQueryError(str(exc)) from None
        budget = cell.get("budget")
        out = td.answer(
            cur, spec,
            caller_class=_caller(ctx),
            max_points=budget.max_points if budget is not None else td.ROW_CAP,
            exact_count=str(params.get("count") or "") == "exact",
            access_tiers=_access_tiers(params, ctx),
            restricted_tables=_restricted(params),
            include_synthetic=bool(params.get("include_synthetic")),
            site_scope=_site_read(params),
            max_bytes=budget.max_bytes if budget is not None else None,
        )
        # The terminal's, chat's and MCP's view of the same window: one renderer.
        out["spec"] = spec.to_document()
        out["text"] = ts.render_text(
            spec, out["rows"], count=out.get("count"), notes=out.get("bounded") or (),
            complete=not out.get("next"),
        )
        out["datatable_props"] = spec.to_datatable_props()
        return out

    return _run(params, ctx, _fn, verb="data.table", cost_class="series", pre=_pre)


def profile(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """One column's profile over the table's filtered query; sampled above a threshold, and labelled."""
    from axiom.extensions.builtins.scidisplay import table_spec as ts

    from .. import table_door as td

    column = params.get("column")
    if not column:
        return SkillResult(ok=False, errors=["`column` is required"])

    def _fn(cur):
        try:
            spec = _spec_for(params, cur)
        except (ts.TableSpecError, ValueError) as exc:
            raise gq.GoldQueryError(str(exc)) from None
        return td.profile(
            cur, spec, str(column),
            access_tiers=_access_tiers(params, ctx),
            restricted_tables=_restricted(params),
            include_synthetic=bool(params.get("include_synthetic")),
            site_scope=_site_read(params),
        )

    return _run(params, ctx, _fn, verb="data.profile", cost_class="aggregate")


def serving_report(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Who is using the serving tier, and who met a limit (ADR-157 Phase 4).

    Counts are per serving process since its start — the same lifetime as the
    connections the guard protects. No conversation content and no query text:
    principals, counts and the policy digest, which is what a weekly report
    and a suspension decision need.
    """
    if _site_scope():
        # Other tenants' principals and their usage are not this tenant's to read.
        return SkillResult(
            ok=False,
            errors=["refused: the serving report covers every caller of this node; it is an operator verb"],
        )
    guard = _guard()
    policy = guard.policy
    meter = guard.metering()
    heaviest = sorted(
        meter.items(), key=lambda kv: kv[1].get("admitted", 0), reverse=True
    )
    return SkillResult(
        ok=True,
        value={
            "data": {
                "principals": [
                    {"principal": p, **counts} for p, counts in heaviest
                ],
                "suspended": sorted(policy.suspended_principals),
                "limits": {
                    caller: {
                        "rate_per_second": policy.limits(caller).rate_per_second,
                        "burst": policy.limits(caller).burst,
                        "max_concurrent": policy.limits(caller).max_concurrent,
                    }
                    for caller in ("agent", "interactive", "service", "anonymous")
                },
            },
            "provenance": {
                "source": "serving guard",
                "method": "in-process metering since service start",
            },
        },
    )
