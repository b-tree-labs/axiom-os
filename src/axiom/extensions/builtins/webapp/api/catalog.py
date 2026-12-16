# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``/api/v1`` catalog surface: what each site feeds, and its points.

Every route here is bounded by :mod:`axiom.infra.site_scope`. One platform
serves several sites, and a partner's deployment must behave as though it is
their site and nothing else exists — so the listing shows only what is in scope,
and a site outside it answers 404 rather than 403, because 403 would confirm
that the site exists. See that module for why the choice has to be uniform.

``/sites`` and ``/channels`` read the serving projection — counts, spans and
units, answered from an indexed table in a millisecond. ``/series`` reads gold
directly, because the projection holds no points.

Routes are registered onto the shared ``/api/v1`` router rather than included as
a sub-router, so every route stays a flat, introspectable object — the mount
test enumerates ``route.path`` to prove nothing escapes the namespace, and a
sub-router would make that check unable to see these.
"""

from __future__ import annotations

from fastapi import APIRouter, Request


def _require_site(site: str) -> None:
    """404 for a site this request may not see.

    Not 403: that would confirm the site exists, telling one partner that
    another is hosted beside them. The omission only works if every surface
    makes it, so this raises the same way everywhere.
    """
    from fastapi import HTTPException

    from axiom.infra import site_scope

    try:
        site_scope.resolve().require(site)
    except site_scope.SiteOutOfScope:
        raise HTTPException(404, _not_found(site)) from None


def _not_found(site: str) -> str:
    """"No such site", and, for a key held to its site, why it sees only that one.

    The same words whichever site was asked for, so it confirms nothing about
    what else is hosted here.
    """
    from axiom.extensions.builtins.data_platform import site_reads

    return site_reads.not_found(site)


def _forwarded(read: str, call, *, key: tuple = ()) -> dict:
    """ADR-207: answer a shared read from the bound node, or fail closed with the node named."""
    from fastapi import HTTPException

    from axiom.extensions.builtins.webapp import bound_web

    try:
        out = bound_web.forward(read, call, key=key)
    except bound_web.ForwardRefused as exc:
        raise HTTPException(exc.status, str(exc)) from None
    return out


def _bound() -> bool:
    from axiom.extensions.builtins.webapp import bound_web

    return bound_web.forwarding()


def _marked(body: dict) -> dict:
    from axiom.extensions.builtins.webapp import bound_web

    return bound_web.mark_test_data(body)


def _health_settings() -> dict:
    """The window and oldest accepted version, from the platform's environment."""
    from axiom.extensions.builtins.data_platform import site_reads

    return site_reads.health_settings()


def _site_read(read: str, site: str, **params) -> dict:
    """One of a site's structural reads: nodes, health, uptime, topology, checklist.

    All five are built from the heartbeats the site's node holds. Bound (ADR-207), the site's
    node answers, through the same forwarder as every other shared read, and the answer says
    so in ``served``; this install's own heartbeat store is not read. Otherwise this node
    answers from its own store, held to the request's scope.
    """
    if _bound():
        from fastapi import HTTPException

        from axiom.extensions.builtins.webapp import bound_web

        try:
            out = bound_web.forward_site_read(read, site, **params)
        except bound_web.ForwardRefused as exc:
            raise HTTPException(exc.status, str(exc)) from None
        return {**out["value"], "served": out["served"]}
    from axiom.extensions.builtins.data_platform import site_reads

    _require_site(site)
    return getattr(site_reads, read)(site, **params)


def _as_of(session) -> dict | None:
    """How current the published catalog is (MVP-11-A5): the page shows ``note`` when ``stale``.

    ``None`` when the ledger cannot be read (an install whose migration has not
    run yet); the catalog still answers, it just cannot say how fresh it is.
    """
    from axiom.extensions.builtins.webapp.catalog import publish

    try:
        out = publish.freshness(session, "site_catalog_channel")
    except Exception:  # noqa: BLE001 - freshness is advice about the answer, never the answer
        try:
            session.rollback()
        except Exception:  # noqa: BLE001
            pass
        return None
    return {k: out[k] for k in ("as_of", "lag_s", "freshness_s", "stale", "note", "gold_object", "gold_version")}


def register_catalog_routes(router: APIRouter) -> None:
    """Attach the catalog endpoints to the versioned router."""

    @router.get("/sites", tags=["catalog"])
    def sites() -> dict:
        from axiom.infra import tenants

        if _bound():
            # The node holds the listing to the key's site; nothing here widens it.
            out = _forwarded("sites", lambda lane: lane.sites())
            rows = []
            for r in out["value"]:
                site = r.get("id") or r.get("site")
                # The node's own name wins; without one, the name this deployment declares.
                rows.append({"site": site, "label": r.get("label") or tenants.label(site),
                             "rows": r.get("rows", 0)})
            return {"sites": rows, "served": out["served"]}
        from axiom.extensions.builtins.webapp.catalog import store
        from axiom.infra import site_scope

        scope = site_scope.resolve()
        with store.session_scope() as s:
            summaries = store.read_site_summaries(s)
            as_of = _as_of(s)
        # Filter the listing rather than the query: the projection is shared,
        # and a name shown here that would be refused on open discloses exactly
        # what the refusal is meant to withhold.
        permitted = set(scope.filter([row["site"] for row in summaries]))
        # Each site under the name the deployment declares (its tenant registry), else its id.
        rows = [{**row, "label": tenants.label(row["site"])} for row in summaries if row["site"] in permitted]
        return _marked({"sites": rows, "as_of": as_of})

    @router.get("/sites/{site}/channels", tags=["catalog"])
    def channels(site: str) -> dict:
        if _bound():
            out = _forwarded("channels", lambda lane: lane.channels(site), key=(site,))
            return {"site": site, "channels": out["value"], "served": out["served"]}
        from axiom.extensions.builtins.webapp.catalog import store

        _require_site(site)
        with store.session_scope() as s:
            return _marked({"site": site, "channels": store.read_channels(s, site), "as_of": _as_of(s)})

    @router.get("/sites/{site}/nodes", tags=["catalog"])
    def nodes(site: str) -> dict:
        """The nodes that send this site's data, and whether they are alive.

        From each node's heartbeat (ADR-164): proof of life that does not depend
        on there being data to send.
        """
        return _site_read("nodes", site)

    @router.get("/sites/{site}/health", tags=["catalog"])
    def site_health(site: str) -> dict:
        """The site's health from its nodes' heartbeats: heard, fresh, lanes, version, disk."""
        return _site_read("health", site)

    @router.get("/sites/{site}/uptime", tags=["catalog"])
    def site_uptime(site: str, days: float = 7) -> dict:
        """Downtime per installation, each interval attributed to a cause (ADR-182 D5a)."""
        return _site_read("uptime", site, days=days)

    @router.get("/health/sites", tags=["catalog"])
    def every_site_health() -> dict:
        """Every site this request may see, worst first. A partner sees their own."""
        if _bound():
            # A bound install sees one site, the binding's, and its health is the node's.
            from axiom.infra.serving_mode import resolve_mode

            one = _site_read("health", resolve_mode().site)
            return {"sites": [{k: v for k, v in one.items() if k != "served"}],
                    "served": one["served"]}
        from axiom.extensions.builtins.data_platform import partner_health
        from axiom.extensions.builtins.data_platform.ingest_sink.heartbeat import HeartbeatStore
        from axiom.infra import site_scope

        store = HeartbeatStore.from_env()
        names = sorted(p.name for p in store.root.iterdir() if p.is_dir()) if store.root.is_dir() else []
        permitted = site_scope.resolve().filter(names)
        rank = {"fail": 0, "warn": 1, "info": 2, "ok": 3}
        out = [partner_health.site_health(n, store=store, **_health_settings()) for n in permitted]
        out.sort(key=lambda h: (rank.get(h["state"], 2), h["site"]))
        return {"sites": out}

    @router.get("/sites/{site}/topology", tags=["catalog"])
    def topology_view(site: str) -> dict:
        """Every hop from this site's sending nodes to the node that serves it."""
        return _site_read("topology", site)

    @router.get("/sites/{site}/checklist", tags=["catalog"])
    def site_checklist(site: str) -> dict:
        """ADR-178 D4: every readiness check, each ok, waiting, failing or not applicable."""
        return _site_read("checklist", site)

    @router.get("/sites/{site}/series", tags=["catalog"])
    def series(
        site: str,
        channels: str,
        feed: str = "",
        bucket_s: int | None = None,
        bucket: str = "",
        t_from: str | None = None,
        t_to: str | None = None,
        stream: str = "",
    ) -> dict:
        """Bucketed points for a chart, flat and channel-tagged.

        Reads gold directly rather than the catalog. A bad bucket, a window that ends before
        it begins or too many channels is a 422 the caller can act on, never a quietly
        narrowed answer, which would render as sparse data and be indistinguishable from a
        genuinely quiet channel. ``bucket`` takes the spec grammar (``10s``, ``5m``, ``1h``);
        ``bucket_s`` whole seconds; neither is one minute. ``stream`` is ``feed``'s old name.
        """
        feed = feed or stream
        wanted = [c for c in channels.split(",") if c]
        step = _bucket_seconds(bucket, bucket_s)
        t_from, t_to = _ordered_window(t_from, t_to)
        if _bound():
            body = _bound_series(site, feed, wanted, step, t_from, t_to)
        else:
            body = _local_series(site, feed, wanted, step, t_from, t_to)
        # The DATA EXTENT of these channels together: the first and last reading of any of
        # them inside the window asked for, at this bucket. A client running a group sets its
        # run window to exactly this; nothing is cut, and a quiet stretch inside the window is
        # still drawn as a gap. None when nothing was read.
        stamps = [p.get("ts") for p in body.get("series") or [] if p.get("ts")]
        body["extent"] = {"first": min(stamps), "last": max(stamps)} if stamps else None
        return body

    @router.get("/sites/{site}/series.csv", tags=["catalog"])
    def series_csv(
        site: str,
        channels: str,
        t_from: str,
        t_to: str,
        feed: str = "",
        bucket: str = "",
        stream: str = "",
    ):
        """Exactly the readings the figure drew, as a table somebody can paste or read.

        One row per moment, one column per channel. Each heading names the QUANTITY: every
        value is a mean over the bucket, so the heading says so, with the bucket and the unit
        ("unit not declared" when there is none), and the time column is the first reading in
        each bucket. A moment where a channel has no reading is empty, never zero and never
        carried forward: in a file that outlives its page, either would be an invisible
        fabrication.
        """
        import csv
        import io
        from datetime import UTC, datetime

        from fastapi import Response

        feed = feed or stream
        wanted = [c for c in channels.split(",") if c]
        label = (bucket or "1m").strip()
        step = _bucket_seconds(label, None)
        t_from, t_to = _ordered_window(t_from, t_to)
        body, units = _series_with_units(site, feed, wanted, step, t_from, t_to)
        names: list[str] = []
        moments: dict[str, dict[str, float]] = {}
        for p in body.get("series", []):
            if p["channel"] not in names:
                names.append(p["channel"])
            moments.setdefault(p["ts"], {})[p["channel"]] = p["avg"]
        for name in units:
            if name not in names:
                names.append(name)
        rows = io.StringIO()
        out = csv.writer(rows, lineterminator="\n")
        out.writerow([f"time (first reading in each {label} bucket)"] + [
            f"{n} mean over {label} ({units[n]})" if units.get(n)
            else f"{n} mean over {label} (unit not declared)" for n in names])
        for moment in sorted(moments):
            out.writerow([moment] + [moments[moment].get(n, "") for n in names])
        stem = f"{site}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
        return Response(rows.getvalue().encode("utf-8"), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{stem}.csv"'})

    _register_lane_reads(router)


def _parse_instant(value: str | None):
    from datetime import UTC, datetime

    from fastapi import HTTPException

    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(422, f"not an ISO 8601 instant: {value!r}") from None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _bucket_seconds(bucket: str, bucket_s: int | None) -> int:
    """A bucket in whole seconds: the spec grammar (``5m``) or whole seconds; one minute if neither."""
    from fastapi import HTTPException

    if bucket:
        from axiom.extensions.builtins.scidisplay.chart_window import WindowError, bucket_seconds

        try:
            return max(1, int(bucket_seconds(bucket.strip())))
        except (ValueError, WindowError):
            raise HTTPException(
                422, f"bucket {bucket!r} does not match the spec grammar (say 10s, 5m or 1h)") from None
    if bucket_s is None:
        return 60
    if bucket_s <= 0:
        raise HTTPException(422, f"bucket_s must be positive, got {bucket_s}")
    return int(bucket_s)


def _ordered_window(t_from: str | None, t_to: str | None) -> tuple[str | None, str | None]:
    """The two ends, readable and in order, or a 422 naming the end that is not.

    A ``+`` in a query string arrives as a space, and an offset-bearing timestamp is full of
    them; a hand-written link loses it, so a space where the offset sign belongs is read as one.
    """
    from fastapi import HTTPException

    t_from = t_from.replace(" ", "+") if t_from else t_from
    t_to = t_to.replace(" ", "+") if t_to else t_to
    for end, value in (("t_from", t_from), ("t_to", t_to)):
        try:
            _parse_instant(value)
        except HTTPException:
            raise HTTPException(422, f"{end} is not a timestamp this lane can read: {value!r}") from None
    lo, hi = _parse_instant(t_from), _parse_instant(t_to)
    if lo and hi and hi <= lo:
        raise HTTPException(
            422, f"the window ends before it begins: t_from {t_from} is not before t_to {t_to}")
    return t_from, t_to


def _local_series(site, feed, wanted, step, t_from, t_to) -> dict:
    from fastapi import HTTPException

    from axiom.extensions.builtins.webapp.catalog import series as series_mod
    from axiom.extensions.builtins.webapp.catalog import store

    _require_site(site)
    try:
        with store.session_scope() as s:
            return _marked(series_mod.bucketed_series(
                s, site=site, feed=feed, channels=wanted, bucket_s=step, t_from=t_from, t_to=t_to))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def _series_with_units(site, feed, wanted, step, t_from, t_to) -> tuple[dict, dict[str, str]]:
    """The series and each drawn channel's unit, from whichever lane answers."""
    if _bound():
        out = _forwarded("channels",
                         lambda lane: {c.channel: c.unit or "" for c in lane.resolve(site, wanted, feed)},
                         key=(site, feed, tuple(wanted), "units"))
        return _bound_series(site, feed, wanted, step, t_from, t_to), dict(out["value"])
    from axiom.extensions.builtins.webapp.catalog import store

    body = _local_series(site, feed, wanted, step, t_from, t_to)
    with store.session_scope() as s:
        listed = store.read_channels(s, site)
    named = {c.split(":")[-1] for c in wanted}
    return body, {r.get("channel", ""): r.get("unit") or "" for r in listed
                  if r.get("channel") in named and (not feed or r.get("feed") == feed)}


def _opened_on(value: str | None):
    """``activity:2026-09-29`` or ``range:2026-09-24..2026-09-30`` as ``(start, end)``, or None.

    The opening instructions the Charts page sends when a day or a range of days is picked:
    the days themselves (whole UTC days, the range's last day included), which the figure then
    draws. They are not spans, so :func:`_span` never sees them. Plain ``activity`` names no
    day and leaves the lane to open on the channels' last one.
    """
    from datetime import UTC, date, datetime, timedelta

    from fastapi import HTTPException

    text = (value or "").strip()
    word, _, rest = text.partition(":")
    word = word.lower()
    if word not in ("activity", "range") or not rest:
        return None

    def _day(raw: str) -> datetime:
        try:
            d = date.fromisoformat(raw.strip())
        except ValueError:
            raise HTTPException(422, f"not a day: {raw!r} (say 2026-09-29)") from None
        return datetime(d.year, d.month, d.day, tzinfo=UTC)

    if word == "activity":
        start = _day(rest)
        return start, start + timedelta(days=1)
    first, sep, last = rest.partition("..")
    if not sep:
        raise HTTPException(422, f"not a range: {text!r} (say range:2026-09-24..2026-09-30)")
    a, b = _day(first), _day(last)
    a, b = min(a, b), max(a, b)
    return a, b + timedelta(days=1)


def _span(value: str | None):
    """``24h`` / ``7d`` / ``30m`` as a timedelta, or None. Day and range openings are not spans."""
    from datetime import timedelta

    from fastapi import HTTPException

    if not value or value.strip().lower().partition(":")[0] in ("activity", "range"):
        return None
    unit = value[-1:].lower()
    try:
        n = float(value[:-1])
    except ValueError:
        raise HTTPException(422, f"not a span: {value!r} (say 24h, 7d or 30m)") from None
    scale = {"m": 60, "h": 3600, "d": 86400}.get(unit)
    if scale is None or n <= 0:
        raise HTTPException(422, f"not a span: {value!r} (say 24h, 7d or 30m)")
    return timedelta(seconds=n * scale)


def _bound_series(site, feed, wanted, bucket_s, t_from, t_to) -> dict:
    """``/series`` on a bound install: the node's bucketed means, in the local route's shape."""
    from datetime import UTC, datetime, timedelta

    from fastapi import HTTPException

    if not wanted:
        raise HTTPException(422, "channels is required (comma-separated)")
    try:
        step = int(bucket_s)
    except (TypeError, ValueError):
        raise HTTPException(422, f"bucket_s must be whole seconds, got {bucket_s!r}") from None
    if step <= 0:
        raise HTTPException(422, f"bucket_s must be positive, got {step}")
    end = _parse_instant(t_to) or datetime.now(UTC)
    start = _parse_instant(t_from) or end - timedelta(days=1)

    def call(lane):
        chans = lane.resolve(site, wanted, feed)
        got = lane.read(site, chans, start, end, step) if chans else {}
        points = []
        for c in chans:
            for t, v in got.get((c.feed, c.channel), []):
                if v is not None:
                    points.append({"channel": c.channel,
                                   "ts": t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                   "avg": round(float(v), 6)})
        return points

    out = _forwarded("series", call, key=(site, feed, tuple(wanted), step, t_from, t_to))
    from axiom.extensions.builtins.data_platform.marks import bucket_marks

    # The same additive marks as the local route: the lane drops empty buckets, so a long
    # run of them is a gap the chart hatches (MVP-18).
    marks = bucket_marks([{**p, "n": 1} for p in out["value"]], step_s=step)
    body = {"series": out["value"], "served": out["served"]}
    if marks:
        body["marks"] = marks
    return body


def _register_lane_reads(router: APIRouter) -> None:
    """``dates``, ``revision`` and ``figure``: answered by the node figure lane on a bound install.

    An install that is not bound has no lane in this release; it says so (501) rather than
    drawing from wherever this machine's database happens to point.
    """
    from fastapi import HTTPException

    def _need_bound(read: str) -> None:
        if not _bound():
            from axiom.extensions.builtins.webapp.bound_web import TEST_DATA_NOTE
            from axiom.infra.serving_mode import resolve_mode

            detail = (f"`{read}` is served on a bound install (ADR-207); this install is not "
                      "bound to a site node")
            if resolve_mode().test_data:
                detail = f"{TEST_DATA_NOTE}. {detail}"
            raise HTTPException(501, detail)

    @router.get("/sites/{site}/revision", tags=["catalog"])
    def revision(site: str) -> dict:
        _need_bound("revision")
        out = _forwarded("revision", lambda lane: lane.revision(site), key=(site,))
        return {"site": site, "revision": out["value"], "served": out["served"]}

    @router.get("/sites/{site}/dates", tags=["catalog"])
    def dates(site: str, channels: str, feed: str = "") -> dict:
        _need_bound("dates")
        wanted = [c for c in channels.split(",") if c]
        out = _forwarded("dates", lambda lane: lane.dates(site, wanted, feed),
                         key=(site, feed, tuple(wanted)))
        return {"site": site, "dates": out["value"], "served": out["served"]}

    @router.get("/palettes", tags=["catalog"])
    def palettes_served() -> dict:
        """Every named palette and its colours, from the one registry.

        ``palettes`` holds the categorical ones, the shape a palette picker draws swatches
        from; the sequential and diverging scales ride beside it. One table, so a name picked
        in a browser draws the colours the renderer will use, in every serving mode.
        """
        from axiom.extensions.builtins.scidisplay import palettes

        table = palettes.registry()
        return {"palettes": table["categorical"], "sequential": table["sequential"],
                "diverging": table["diverging"]}

    @router.get("/sites/{site}/labels", tags=["catalog"])
    def labels_of(site: str) -> dict:
        """What each channel is called on this site, over what it was acquired as.

        ``{"feed:channel": label}``. A label store that cannot be read (an install whose
        migration has not run) answers no names: the chart still draws, under acquired names.
        """
        from axiom.extensions.builtins.webapp import views

        _require_site(site)
        try:
            named = views.read_labels(site)
        except Exception:  # noqa: BLE001 - no names is an answer; an outage of names is not
            named = {}
        return {"site": site, "labels": named}

    @router.put("/sites/{site}/labels/{feed}/{channel:path}", tags=["catalog"])
    async def name_channel(site: str, feed: str, channel: str, request: Request) -> dict:
        """Name a channel, or clear its name with an empty one.

        A serving-time overlay: the acquired name is never touched, and figure keys, queries
        and exports keep it. The caller is recorded as who named it, so naming needs one.
        """
        from fastapi import HTTPException

        from axiom.extensions.builtins.webapp import views
        from axiom.extensions.builtins.webapp.api import views as views_api

        _require_site(site)
        who = views_api.principal_of(request)
        if not who:
            raise HTTPException(401, "naming a channel is recorded against somebody, and this "
                                     "request is not signed in. Sign in, or use an API key.")
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - a malformed body is the caller's to fix
            raise HTTPException(422, "body must be JSON with a 'label' field") from None
        if not isinstance(body, dict) or not isinstance(body.get("label", ""), str):
            raise HTTPException(422, "body must be JSON with a 'label' field")
        try:
            views.write_label(site, feed, channel, body.get("label", ""), set_by=who)
        except views.store.LabelRefused as exc:
            raise HTTPException(422, str(exc)) from None
        return {"site": site, "feed": feed, "channel": channel, "saved": True}

    @router.post("/sites/{site}/ask", tags=["catalog"])
    async def ask(site: str, request: Request) -> dict:
        """Answer a question about the chart the person is looking at.

        Through the platform's own model (the same headless turn the browser's chat runs),
        on a session that belongs to this site. The site is checked first, so nothing about a
        site the caller may not see reaches a model. Body: ``question`` (required), and what
        the chart shows: ``context`` (text), ``channels`` (``feed:channel``), ``t_from`` and
        ``t_to``. A model fault, or no model configured, is an answer that says so.
        """
        from fastapi import HTTPException
        from starlette.concurrency import run_in_threadpool

        from axiom.extensions.builtins.webapp.api import views as views_api
        from axiom.extensions.builtins.webapp.catalog import figure_ask

        _require_site(site)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - a malformed body is the caller's to fix
            raise HTTPException(422, "body must be JSON with a 'question' field") from None
        if not isinstance(body, dict) or not isinstance(body.get("question"), str):
            raise HTTPException(422, "body must be JSON with a 'question' field")
        question = body["question"].strip()
        if not question:
            raise HTTPException(422, "question is empty")
        channels = body.get("channels") or []
        if not isinstance(channels, list):
            raise HTTPException(422, "'channels' must be a list of feed:channel names")
        window = {"t_from": str(body.get("t_from") or ""), "t_to": str(body.get("t_to") or "")}
        return await run_in_threadpool(
            figure_ask.answer, site, question, channels=channels, window=window,
            context=str(body.get("context") or ""), principal=views_api.principal_of(request) or "",
        )

    @router.get("/sites/{site}/figure", tags=["catalog"])
    def figure(site: str, request: Request):
        """The Figure document the appkit ``FigureSource`` draws, from the bound node's gold.

        Every view parameter is read here and computed in the figure source
        (:meth:`NodeFigureSource.figure`): the window and its zoom and pan, the bucket, the
        axes, rebasing, the held sweep, palette, names, title and fixtures. A parameter the
        lane does not take is refused by name. ``accept=svg`` answers the picture itself, so a
        link to a figure works anywhere. A plain ``def`` on purpose, like every route here:
        the read blocks, so it runs on a worker thread rather than holding the event loop.
        """
        from fastapi import Response

        _need_bound("figure")
        asked = _figure_request(request)
        body = _drawn(site, asked)
        if "svg" in (request.query_params.get("accept") or "").lower():
            return Response(body["svg"], media_type="image/svg+xml")
        return body

    @router.get("/sites/{site}/figure.{kind}", tags=["catalog"])
    def figure_file(site: str, kind: str, request: Request):
        """The same figure as a file for a paper or a deck: svg, pdf or png.

        Flattened first: a figure for a browser carries its colours as theme variables so it
        can follow a dark page, and nothing outside a browser resolves them. The provenance
        line is inside the picture, so it travels with it.
        """
        from datetime import UTC, datetime

        from fastapi import HTTPException, Response

        from axiom.extensions.builtins.scidisplay.chart_svg import flatten_theme

        kind = kind.lower()
        if kind not in ("svg", "pdf", "png"):
            raise HTTPException(404, f"no figure format {kind!r}; have: svg, pdf, png")
        _need_bound("figure")
        svg = flatten_theme(_drawn(site, _figure_request(request))["svg"])
        stem = f"{site}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
        if kind == "svg":
            out, media = svg.encode("utf-8"), "image/svg+xml"
        else:
            try:
                import cairosvg
            except ImportError:
                raise HTTPException(
                    503, f"this install cannot render {kind}: it has no SVG converter. The SVG at "
                         "the same address carries the same figure.") from None
            if kind == "pdf":
                out, media = cairosvg.svg2pdf(bytestring=svg.encode()), "application/pdf"
            else:
                out, media = cairosvg.svg2png(bytestring=svg.encode(), scale=2.0), "image/png"
        return Response(out, media_type=media,
                        headers={"Content-Disposition": f'attachment; filename="{stem}.{kind}"'})

    def _drawn(site: str, asked: dict) -> dict:
        key = (site, *sorted((k, repr(v)) for k, v in asked.items()))
        out = _forwarded("figure", lambda lane: lane.figure(site, **asked), key=key)
        body = dict(out["value"])
        body["served"] = {**(body.get("served") or {}), **out["served"]}
        return body


#: Every parameter the figure lane takes. Anything else is refused by name: a figure drawn
#: for a window nobody asked for looks exactly like one drawn for the window they did.
FIGURE_PARAMS = frozenset({
    "channels", "feed", "stream", "t_from", "t_to", "last", "exact", "nudge", "factor", "at",
    "bucket", "log", "secondary", "rebase_to", "base", "hold", "pin", "width", "height",
    "reserve", "palette", "labels", "labels_given", "title", "fixtures", "accept",
})

_TRUE = ("1", "true", "yes", "on")


def _refuse_unknown(params, allowed=FIGURE_PARAMS) -> None:
    """Name the parameter the lane does not take and the nearest one it does."""
    import difflib

    from fastapi import HTTPException

    unknown = sorted(set(params) - set(allowed))
    if not unknown:
        return
    said = []
    for name in unknown:
        near = difflib.get_close_matches(name, sorted(allowed), n=1, cutoff=0.6)
        if not near and name in ("from", "to"):
            near = [f"t_{name}"]
        said.append(repr(name) + (f" (did you mean {near[0]!r}?)" if near else ""))
    raise HTTPException(
        422, f"this lane does not take {', '.join(said)}. It takes: {', '.join(sorted(allowed))}. "
             "Refused rather than ignored: a figure drawn for a window you did not ask for looks "
             "exactly like one drawn for the window you did")


def _pairs(text: str, sep: str, kv: str) -> list[tuple[str, str]]:
    out = []
    for piece in (text or "").split(sep):
        key, found, value = piece.partition(kv) if kv != "=" else piece.rpartition(kv)
        if found and key.strip() and value.strip():
            out.append((key.strip(), value.strip()))
    return out


def _figure_request(request: Request) -> dict:
    """The figure lane's query parameters, read and checked, as the figure source's arguments."""
    from fastapi import HTTPException

    from axiom.extensions.builtins.scidisplay import figure_fixtures, palettes

    q = request.query_params
    _refuse_unknown(q.keys())
    wanted = [c for c in (q.get("channels") or "").split(",") if c.strip()]
    if not wanted:
        raise HTTPException(422, "name at least one channel to draw")
    t_from, t_to = _ordered_window(q.get("t_from") or None, q.get("t_to") or None)
    start, end = _parse_instant(t_from), _parse_instant(t_to)
    last = (q.get("last") or "").strip()
    word, _, rest = last.partition(":")
    word = word.lower()
    opening, on_day, said = "", None, []
    # A `last` that is neither a span nor an opening (a stale link, a hand-typed value) must
    # not take the page down: it opens as if none was asked, on the default window, and says so.
    if word == "all" and not rest:
        span = None
        opening = "all"
    elif word == "activity":
        # One parameter carries the day, so a clicked day is a link and cannot disagree with a
        # second one. The lane opens on that day's ACTIVITY, not its midnight.
        span, opening = None, "activity"
        if rest.strip():
            try:
                on_day = _opened_on(last)[0].date()
            except HTTPException:
                said.append(f"{rest.strip()!r} is not a day, so this is the default window; "
                            "`last=activity:YYYY-MM-DD` opens on that day's activity")
                opening = ""
    else:
        try:
            span, day = _span(last or None), _opened_on(last or None)
        except HTTPException:
            span, day = None, None
        if day and start is None and end is None:
            start, end = day

    def number(name: str, default: float = 0.0) -> float:
        raw = q.get(name)
        if raw in (None, ""):
            return default
        try:
            return float(raw)
        except ValueError:
            raise HTTPException(422, f"{name} must be a number, got {raw!r}") from None

    palette_name = (q.get("palette") or "").strip()
    colours = None
    if palette_name:
        table = palettes.registry()["categorical"]
        if palette_name not in table:
            raise HTTPException(422, f"no palette {palette_name!r}; there is: {', '.join(sorted(table))}")
        colours = list(table[palette_name])

    hold_text = (q.get("hold") or "").strip()
    held: dict[str, tuple[float, float]] = {}
    for unit, span_text in _pairs(hold_text, ",", ":"):
        lo, _, hi = span_text.partition("/")
        try:
            held[unit] = (float(lo), float(hi))
        except ValueError:
            continue
    pins: dict[int, float] = {}
    for index, value in _pairs(q.get("pin") or "", ",", ":"):
        try:
            pins[int(index)] = float(value)
        except ValueError:
            continue
    bases: dict[str, float] = {}
    for name, value in _pairs(q.get("base") or "", ",", "="):
        try:
            bases[name] = float(value)
        except ValueError:
            continue
    names = dict(_pairs(q.get("labels") or q.get("labels_given") or "", "|", "="))
    bucket_text = (q.get("bucket") or "").strip()
    return {
        "tokens": wanted,
        "feed": q.get("feed") or q.get("stream") or "",
        "t_from": start, "t_to": end, "last": span,
        "exact": (q.get("exact") or "").strip().lower() in _TRUE,
        "nudge": (q.get("nudge") or "").strip().lower(),
        "factor": number("factor"),
        "at": _parse_instant((q.get("at") or "").replace(" ", "+") or None),
        "bucket": _bucket_seconds(bucket_text, None) if bucket_text else None,
        "log": (q.get("log") or "").strip(),
        "secondary": (q.get("secondary") or "").strip(),
        "rebase_to": (q.get("rebase_to") or "").strip(),
        "bases": bases or None,
        "hold": bool(hold_text) and hold_text.lower() not in ("0", "false", "no", "off"),
        "held_extent": held or None,
        "pins": pins or None,
        "width": max(0, min(int(number("width")), 4000)),
        "height": max(0, min(int(number("height")), 4000)),
        "reserve": number("reserve"),
        "palette": colours,
        "names": names or None,
        "title": (q.get("title") or "").strip(),
        "fixtures": (q.get("fixtures") or "exclude").strip().lower(),
        "fixture_patterns": figure_fixtures.declared_patterns(),
        "opening": opening,
        "on_day": on_day,
        "said": said,
    }


__all__ = ["register_catalog_routes"]
