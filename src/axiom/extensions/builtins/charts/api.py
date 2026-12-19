# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``/api/v1/charts`` — the web face of ``charts.suggest`` and ``charts.render``.

``GET /charts/saved`` lists Chart's catalog and ``GET /charts/saved/{id}`` draws one
saved chart by its catalog id (``charts.saved``). ``POST /charts/render`` is the route appkit's ``specFigureSource`` draws
through, so a chart in a chat answer, in its expanded view and on the Charts
page is drawn by one renderer. ``GET /charts/data/{ref}`` hands back data an
answer was too large to carry inline (see ``block``). ``GET /charts/events`` answers a site's
timeline events from at most two event families (``charts.events``).

No ``from __future__ import annotations``: FastAPI resolves handler
annotations at registration, and they are imported inside ``register_routes``.
"""

import logging
from typing import Any


def _render_body() -> Any:
    """The body ``POST /charts/render`` takes."""
    from pydantic import BaseModel

    class RenderBody(BaseModel):
        spec: dict
        state: dict | None = None
        width: int | None = None
        height: int | None = None
        #: Series ids a reader turned off, or asked for alone (see ``render_spec``).
        hide: list[str] | None = None
        only: list[str] | None = None
        #: Series to lay over the chart, each ``{ref, label?, unit?, scale?, axis?}``; what is
        #: not added is answered in ``refused`` with the reason.
        add: list[dict] | None = None
        #: The box a reader zoomed a scatter to, ``{x: [lo, hi], y: [lo, hi]}``: drawn again over
        #: it, a view of the chart and not another chart (see ``render_spec``).
        view: dict | None = None
        #: The range a reader chose for a unit's value axis, ``{unit: [low, high]}``: honoured for
        #: a chart that carries its own points as for a group's chart (see ``render_spec``).
        value_range: dict | None = None

    return RenderBody


def render_fields() -> list[str]:
    """The names ``POST /charts/render`` takes in its body."""
    return list(_render_body().model_fields)


def register_routes(router: Any, *, subpath: str = "/charts") -> None:
    from fastapi import HTTPException, Query, Request
    from fastapi.responses import JSONResponse
    from pydantic import BaseModel

    from axiom.infra.paths import get_user_state_dir
    from axiom.infra.skill_dispatch import WEB_SURFACE, invoke_capability
    from axiom.infra.skills import SkillContext, SkillRegistry

    from . import block
    from .skills import bind

    def _call(name: str, params: dict[str, Any], principal: str = "") -> Any:
        registry = SkillRegistry()
        bind(registry)
        extra: dict[str, Any] = {}
        if principal:
            from axiom.infra.principal import PrincipalContext

            # The signed-in person, so a saved chart is read from their catalog only.
            extra["principal"] = PrincipalContext(handle=principal)
        ctx = SkillContext(registry=registry, state_dir=get_user_state_dir(),
                           logger=logging.getLogger("axi.charts"), **extra)
        # Through the dispatch chokepoint: the gate, audit and telemetry apply
        # to a browser as to the CLI and MCP.
        result = invoke_capability(registry, name, params, ctx, surface=WEB_SURFACE)
        if not result.ok:
            # appkit's renderSpec reads {detail, problems} off a 422 and shows
            # the reasons as a quiet note, not an alarm.
            return JSONResponse({"detail": f"{name} refused", "problems": list(result.errors)}, status_code=422)
        return result.value

    class SuggestBody(BaseModel):
        result: Any = None
        data_ref: str | None = None
        question: str = ""
        prefer: list[str] = []
        reference: dict | None = None
        title: str = ""
        width: int | None = None

    RenderBody = _render_body()

    @router.post(f"{subpath}/suggest", tags=["charts"])
    def suggest(body: SuggestBody) -> Any:
        return _call("charts.suggest", body.model_dump(exclude_none=True))

    def _reader(request: Request) -> str:
        """The signed-in person, or nobody: a chart that reads a filed table reads it as them.

        As the principal the authz seam verified (``request.state.principal``), the handle the
        Library files a table under and gold keys its site by; the session's own principal only
        when no seam ran. ``principal_of`` is the raw session subject, which names no site, so
        reading as it matches no filed table (#2685).
        """
        from axiom.extensions.builtins.webapp.api.views import principal_of

        verified = getattr(getattr(request, "state", None), "principal", None)
        if verified is not None and not isinstance(verified, str):
            verified = getattr(verified, "handle", None)
        return str(verified or principal_of(request) or "")

    @router.post(f"{subpath}/render", tags=["charts"])
    def render(body: RenderBody, request: Request) -> Any:  # type: ignore[valid-type]
        return _call("charts.render", body.model_dump(exclude_none=True), _reader(request))

    def _who(request: Request) -> str:
        from axiom.extensions.builtins.webapp.api.views import principal_of

        who = principal_of(request)
        if not who:
            raise HTTPException(status_code=401, detail="saved charts belong to somebody; sign in")
        return who

    @router.get(f"{subpath}/saved", tags=["charts"])
    def saved_list(request: Request) -> Any:
        """Chart's catalog: this person's saved charts, by catalog id (MVP-03-A2)."""
        return _call("charts.saved", {}, _who(request))

    @router.get(f"{subpath}/saved/{{chart_id}}", tags=["charts"])
    def saved_one(chart_id: str, request: Request, width: int | None = None) -> Any:
        """One saved chart drawn by id: the same document the CLI and MCP return.

        Found under the session's key (``_who``, where saved charts live) and drawn as the
        verified reader (``_reader``), so a saved chart of a filed table reads it as gold keys it.
        """
        found = _call("charts.saved", {"id": chart_id, "draw": False}, _who(request))
        if isinstance(found, JSONResponse):
            return found
        params: dict[str, Any] = {"spec": found["spec"]}
        if width:
            params["width"] = width
        drawn = _call("charts.render", params, _reader(request))
        if isinstance(drawn, JSONResponse):
            return drawn
        return {"id": found["id"], "spec": found["spec"], **drawn}

    class KindsBody(BaseModel):
        site: str
        replay: str | None = None
        dry_run: bool = False
        save_copy: bool = False

    @router.get(f"{subpath}/groups", tags=["charts"])
    def groups(request: Request) -> Any:
        """The groups this node provides to the caller: ``{"prebuilt": [...]}``.

        The groups of the sites the caller may read and the node's demo (``site_bound``), the
        same list for every account with the same scope (nothing is copied per account); an
        account's own groups are its saved view (``/views/groups/last``).
        """
        return _call("charts.prebuilt_groups", {}, _who(request))

    @router.get(f"{subpath}/channels", tags=["charts"])
    def channels(request: Request, site: str, q: str = "", group: str = "", limit: int | None = None) -> Any:
        """A site's channels matching ``q``, best first: ``{"site", "channels": [...], "total"}``.

        Each is ``{ref, feed, channel, label, short, unit, kind, last_seen, days?}``. ``group``
        narrows to what that group's own source serves, which is what its charts can add.
        """
        params: dict[str, Any] = {"site": site, "q": q, "group": group}
        if limit is not None:
            params["limit"] = limit
        return _call("charts.channels", params, _who(request))

    @router.get(f"{subpath}/events", tags=["charts"])
    def events(request: Request, site: str, to: str, families: list[str] = Query(default=[]),
               start: str = Query(alias="from")) -> Any:
        """A site's timeline events over ``[from, to)`` from at most two families (``charts.events``).

        ``families`` repeats or is comma-separated, in layer order. Always ``{families, items,
        refused}``; a third family is refused with the reason. Read as the verified reader, so a
        family read from a gold view is read with that reader's labels.
        """
        ids = [p.strip() for raw in families for p in raw.split(",") if p.strip()]
        return _call("charts.events", {"site": site, "from": start, "to": to, "families": ids}, _reader(request))

    class VisibilityBody(BaseModel):
        id: str
        visibility: str

    @router.post(f"{subpath}/groups/visibility", tags=["charts"])
    def group_visibility(body: VisibilityBody, request: Request) -> Any:
        """Show or hide one group in the Charts navigation, written where that group lives."""
        return _call("charts.group_visibility", body.model_dump(), _who(request))

    @router.post(f"{subpath}/kinds-group", tags=["charts"])
    def kinds_group(body: KindsBody, request: Request) -> Any:
        """The chart-kinds group for a site whose config is registered (it is prebuilt, shared: see GET /groups).

        ``save_copy`` also saves a personal copy on the caller's page. A browser never names a file.
        """
        params = body.model_dump(exclude_none=True)
        if params.pop("save_copy", False):
            params["copy"] = True
        return _call("charts.kinds_group", params, _who(request))

    class TableGroupBody(BaseModel):
        #: The site's table-group TOML, a path on this node.
        config: str
        dry_run: bool = False

    @router.post(f"{subpath}/table-group", tags=["charts"])
    def table_group(body: TableGroupBody, request: Request) -> Any:
        """Register a group of charts drawn from filed tables, its table names resolved as the caller.

        The caller is the verified reader (``_reader``), as for a draw: names resolve against the
        tables gold lets that handle read.
        """
        who = _reader(request)
        if not who:
            raise HTTPException(status_code=401, detail="registering resolves table names as somebody; sign in")
        return _call("charts.table_group", body.model_dump(), who)

    @router.get(f"{subpath}/data/{{ref}}", tags=["charts"])
    def data(ref: str) -> dict:
        held = block.fetch(ref)
        if held is None:
            raise HTTPException(status_code=404, detail="no data held under that reference; it may have expired")
        return {"datasets": held}
