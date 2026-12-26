# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``/api/v1/attest``: logbooks, drafts, confirmation, signing and the live stream.

Every route but ``POST /proposals`` needs a gate session; the person is named the way receipts and
the gate name them (``principal_from_idp_subject(sub, site)``), so a draft,
a grant and a signature all refer to one handle. A person reads and writes
only their own drafts. Signing takes a grant from ``POST /gate/grants``
(ADR-146); there is no other way to sign over HTTP. ``POST /proposals`` is the
reverse: software only, by Bearer API key, and it only drafts (unit L1).

``POST /{logbook}/records/{id}/supplement`` drafts a supplement to a signed record for the
session's person; it is signed through the same present, respond and sign routes (unit L2).
``POST .../records/{id}/ack`` drafts an acknowledgement the same way, and
``GET /{logbook}/records?unacknowledged=1`` lists the entries nobody has acknowledged (L3).
``POST .../records/{id}/cosign`` drafts a co-signature and ``?cosign=pending`` lists what waits
for one (L4). ``GET /{logbook}/seal/preview`` and ``POST /{logbook}/seal`` preview and draft a
close-out of a period; ``/sign`` then also reports the site anchor (L5).

Reads of records are scoped to the sites this node serves and the session's
site claim, through :mod:`axiom.infra.site_scope`. ``GET /{logbook}/records``
takes the filters of :mod:`.filters` (``entry_type``, ``meaning``, ``signer``,
``from``, ``to``, ``interval=kind:number``, ``q``), which narrow the site's own
records and never widen the site; ``GET /{logbook}/intervals`` lists a
logbook's intervals with their counts and the gaps between them (unit W3).

The stream (``GET /{logbook}/stream``, ADR-147) sends one event per signed record,
with ``id`` = the record's sequence number. A client that reconnects with
``Last-Event-ID`` is first sent every record after that number from the
store, so nothing signed while it was away is lost. While the chain is quiet
the stream beats every ``HEARTBEAT_SECONDS``: a comment frame (``: heartbeat``,
which a proxy keeps an idle connection open on) and a named ``heartbeat`` event
carrying the server time, which is the one a browser can see (``EventSource``
never surfaces a comment), so a page can tell a silent link from a quiet chain
(unit W4). A heartbeat has no ``id`` and never moves the resume point.

No ``from __future__ import annotations`` here: FastAPI must resolve the
locally imported ``Request`` annotation at definition time.
"""

import asyncio
import json
import time
from datetime import UTC, datetime
from typing import Any

from axiom.infra.site_scope import deployment_sites

from . import (
    access_requests,
    access_rules,
    approvals,
    changes,
    doors,
    field_index,
    filters,
    intervals,
    reads,
    registry,
    service,
    settings_authority,
    signing,
    versions,
)
from .logbooks import LogbookError
from .roles import roles_for
from .service import AttestRefused, Signatory

HEARTBEAT_SECONDS = 10.0

#: The scope a Bearer key needs to propose. No scope-naming convention exists yet, so it is the
#: skill's name (design note L1, section 2).
PROPOSE_SCOPE = "attest.propose"


def _person(request) -> dict[str, Any] | None:
    """``{handle, site, idp, posture, display}`` for the gate session, or None.

    A session whose sign-in cannot be made a handle is still a session: it
    answers ``{"unnamed": <why>}``, so the door can say what is wrong with the
    email instead of asking a signed-in person to sign in.
    """
    from axiom.extensions.builtins.fleet.api import _session_resolver_factory

    from .naming import SignerNameError, signer_handle, signer_site

    resolver = _session_resolver_factory()
    credential = resolver(request) if resolver is not None else None
    claims = getattr(credential, "claims", None) or {}
    if not claims.get("sub"):
        return None
    # Named by the one rule the grant endpoint also uses (naming.py), so a
    # grant is always for the person a draft is for.
    site = signer_site(claims) or ""
    try:
        handle = signer_handle(claims)
    except SignerNameError as exc:
        return {"unnamed": str(exc)}
    except ValueError:
        return None
    idp = claims.get("idp")
    return {
        "handle": handle,
        "site": site or None,
        "idp": idp,
        "posture": "sso" if idp else "attested",
        "display": str(claims.get("name") or ""),
        # The roles the gate gave this sign-in; they sign only through a site's pair (#1800).
        "gate_roles": tuple(str(r) for r in (claims.get("roles") or ())),
    }


class SiteNotNamed(PermissionError):
    """No site was asked for and none follows from the session or the node. A usage error: the
    caller was not refused a site, they have not yet said which one they mean."""


NAME_THE_SITE = "name the site: this sign-in is not tied to one, and this node serves several"


def _site_for(person: dict[str, Any], requested: str | None) -> str:
    """The one site a request acts on: the session's site, narrowed by what
    this node serves. A request for another site is refused, never widened."""
    served = deployment_sites()
    site = requested or person["site"]
    if not site and served is not None and len(served) == 1:
        site = next(iter(served))
    if not site:
        raise SiteNotNamed(NAME_THE_SITE)
    if person["site"] and site != person["site"]:
        raise PermissionError(f"this session is for {person['site']}, not {site}")
    if served is not None and site not in served:
        raise PermissionError(f"this node does not serve {site}")
    return site


def _presentation_json(p: service.Presentation) -> dict[str, Any]:
    return {
        "presentation_id": p.presentation_id,
        "digest": p.digest,
        "modality": p.modality,
        "presenter": p.presenter,
        "forms": p.forms,
        "speakable": p.speakable,
        "expires_at": p.expires_at.isoformat() if p.expires_at else None,
        # Change since the previous signed value of each entered number (unit L7).
        "changes": p.changes,
    }


def _instruments(f, site: str | None) -> list[dict[str, Any]] | None:
    """A readings field's instruments at ``site``, for the form to render one
    input per instrument. None when the field has no source or no site."""
    if getattr(f, "type", "") != "readings" or not getattr(f, "from_site", "") or not site:
        return None
    from . import field_sources

    try:
        return [
            {"id": i.id, "label": i.label, "unit": i.unit}
            for i in field_sources.resolve(f.from_site, site)
        ]
    except LookupError:
        return None


def _logbook_json(logbook, site: str | None = None, roles: Any = None) -> dict[str, Any]:
    """The declaration as a surface renders it; with ``roles``, what this caller may do in it
    (unit W1-A9): ``can_sign`` per log and per entry type, and ``read_only``."""
    out = _declaration_json(logbook, site)
    if roles is not None:
        signs = access_rules.can_sign(logbook, roles)
        out["can_sign"] = signs
        out["read_only"] = not signs
        for t in out["types"]:
            t["can_sign"] = access_rules.can_sign_type(logbook, t["id"], roles)
    return out


def _declaration_json(logbook, site: str | None = None) -> dict[str, Any]:
    return {
        "id": logbook.id,
        "version": logbook.version,
        "display": logbook.display,
        "not_yet_enforced": list(logbook.not_yet_enforced),
        # False for a plain log, whose entries a person adds in one step (ADR-290): a surface
        # offers "Add entry" there, and review-and-sign everywhere else.
        "signed": logbook.signed,
        # As declared, or None: a surface says "not declared", never a default.
        "retention": logbook.retention,
        # The intervals the log declares, so a surface can offer the Intervals view (unit W3).
        "intervals": [
            {"kind": k, "opens": list(d.opens), "closes": list(d.closes)}
            for k, d in logbook.intervals.items()
        ],
        # The close-out the log declares, or None (unit L5), so a surface offers Close out
        # only where it exists and only to a by_roles holder.
        "seal": None
        if logbook.seal is None
        else {
            "by_roles": list(logbook.seal.by_roles),
            "posture": logbook.seal.posture,
            "fresh_within_seconds": logbook.seal.fresh_within_seconds,
            "boundary": logbook.seal.boundary,
        },
        "readers": list(logbook.readers),
        # The fields a reader may filter by, in declaration order (ADR-268): the Filter panel shows
        # the first three and puts the rest under More filters. Values come from GET /filters.
        "filters": field_index.describe(logbook),
        # The forms the log declares for export (unit L6), so the export panel can offer them.
        "exports": [{"id": e.id, "template": e.template} for e in logbook.exports],
        "types": [
            {
                "id": t.id,
                "meanings": list(t.meanings),
                "roles": list(t.roles),
                "posture": t.posture,
                "fresh_within_seconds": t.fresh_within_seconds,
                "sign_devices": list(t.sign_devices),
                "presence": t.presence,
                "confirm": {
                    "modalities_any": list(t.confirm.modalities_any),
                    "modalities_all": list(t.confirm.modalities_all),
                    "voice_confirm_allowed": t.confirm.voice_confirm_allowed,
                    "timeout_seconds": t.confirm.timeout_seconds,
                    "read_back": t.confirm.read_back,
                },
                "fields": [
                    {
                        "id": f.id,
                        "type": f.type,
                        "label": f.label,
                        "required": f.required,
                        "observe": f.observe,
                        "unit": f.unit,
                        "choices": list(f.choices),
                        "from_site": f.from_site or None,
                        "instruments": _instruments(f, site),
                    }
                    for f in t.fields
                ],
            }
            for t in logbook.types
        ],
    }


def _removed_blob(rec: dict[str, Any], sha256: str) -> dict[str, Any] | None:
    """``{attestation_id, seq}`` of the tombstone that removed this record's blob ``sha256``, or
    None (unit LD-6): only a content-less record, and only a hash its tombstone names."""
    tid = (rec.get("erased") or {}).get("tombstone")
    if not tid:
        return None
    t = service.record(tid)
    body = ((t or {}).get("content") or {}).get("tombstone") or {}
    blobs = body.get("blobs") or {}
    named = set(blobs.get("removed") or ()) | set(blobs.get("kept") or ())
    covered = {e.get("attestation_id") for e in body.get("erased") or ()}
    if t is None or sha256 not in named or rec.get("attestation_id") not in covered:
        return None
    return {"attestation_id": tid, "seq": t.get("seq")}


def _sse(event_id: int | None, event: str, data: dict[str, Any]) -> str:
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


_brief = service.brief


def _page_etag(rows: list[dict[str, Any]]) -> str:
    """A page's identity: the sequences and digests it holds. The same page answers 304."""
    import hashlib

    h = hashlib.sha256()
    for r in rows:
        h.update(f"{r.get('seq')}:{r.get('digest')}\n".encode())
    return f'W/"{h.hexdigest()[:32]}"'


def register_routes(router: Any, *, subpath: str = "/attest") -> None:
    from fastapi import Query, Request
    from fastapi.responses import JSONResponse, Response, StreamingResponse

    approvals.install()
    settings_authority.install()
    # A site that already used acknowledgements keeps them on (switches.keep_acks_on_upgrade).
    from . import switches

    switches.upgrade()

    def refuse(status: int, detail: str, code: str = "refused") -> JSONResponse:
        return JSONResponse({"detail": detail, "code": code}, status_code=status)

    async def body_of(request: Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except ValueError:
            return {}
        return body if isinstance(body, dict) else {}

    def who(request: Request) -> dict[str, Any] | JSONResponse:
        person = _person(request)
        if person is None:
            return refuse(401, "sign in first", "no_session")
        if "unnamed" in person:
            return refuse(403, person["unnamed"], "signer_name")
        return person

    def roles_at(person: dict[str, Any], site: str | None) -> tuple[str, ...]:
        if not site:
            return ()
        return roles_for(person["handle"], site, state_dir=_state_dir(),
                         gate_roles=person.get("gate_roles", ()))  # fmt: skip

    def may_read(person: dict[str, Any], logbook_id: str, site: str | None) -> bool:
        """The one read check (unit W1-A9): a log the person may not read does not exist. Nor
        does a log a site switch turned off (a shift log while shift logs are off)."""
        if registry.switched_off(logbook_id):
            return False
        try:
            book = registry.get(logbook_id)
        except LogbookError:
            return True  # an undeclared log: the routes answer as they always did
        return access_rules.can_read(book, roles_at(person, site))

    def unreadable(person: dict[str, Any], logbook_id: str, site: str | None,
                   record_id: str | None = None) -> JSONResponse:  # fmt: skip
        """A log the person may not read: 404 naming nothing (unit W1-A9), unless they can already
        know of it (it is listed, or they hold a link to one of its entries): then 403 ``no_access``
        with its name, who decides and their own request, and nothing of any entry (#1867)."""
        missing = refuse(404, f"no record {record_id} in {logbook_id}" if record_id else f"no log {logbook_id}",
                         "not_found")  # fmt: skip
        try:
            book = registry.get(logbook_id)
        except LogbookError:
            return missing
        if not site or not access_requests.knowable(person["handle"], site, book, record_id):
            return missing
        return JSONResponse(access_requests.no_access(person["handle"], site, book, _state_dir()), status_code=403)

    def _read(person: dict[str, Any], what: str, site: str | None, logbook: str, *, ids=(),
              count=None, params=None) -> None:  # fmt: skip
        """A read of signed records, recorded at the door (reads.py, unit X2). Never raises."""
        reads.record_access(
            state_dir=_state_dir(), principal=person["handle"], what=what, site=site,
            logbook=logbook, ids=ids, count=count, surface="web", params=params,
        )  # fmt: skip

    def own_draft(person: dict[str, Any], draft_id: str) -> dict[str, Any] | JSONResponse:
        try:
            d = service.draft(draft_id)
        except AttestRefused:
            return refuse(404, f"no draft {draft_id}", "not_found")
        if d["for_principal"] != person["handle"]:
            # Someone else's draft does not exist, as far as this person can tell.
            return refuse(404, f"no draft {draft_id}", "not_found")
        return d

    def admit(request: Request, door_id: str, site: str | None, logbook: str | None = None, *,
              record_id: str | None = None, resolve=None):  # fmt: skip
        """The one check at an HTTP door (unit LD-1): ``(person, site)`` or the one refusal for its
        reason, recorded once. ``resolve(site)`` names the log (and ids) of a record the route was
        asked for by id, or None when there is none to read."""
        from axiom.governance.doors import Reason

        from . import archives

        archives.forget_source()  # a new read: no archived package has been read for it yet
        person = _person(request)
        if person is not None and "unnamed" in person:
            return refuse(403, person["unnamed"], "signer_name")
        caller = doors.caller_from_session(person)
        asked = doors.target(site, logbook)
        if person is None:
            return refused_at(door_id, None, caller, asked,
                              doors.refused(door_id, Reason.UNRESOLVED_CALLER, caller, asked))  # fmt: skip
        try:
            the_site = _site_for(person, site)
        except SiteNotNamed as exc:
            # Nothing was asked for yet, so nothing is refused or recorded: say what is missing.
            return refuse(403, str(exc), "site_scope")
        except PermissionError:
            return refused_at(door_id, person, caller, asked,
                              doors.refused(door_id, Reason.SITE, caller, asked))  # fmt: skip
        ids: tuple[str, ...] = ()
        if resolve is not None:
            got = resolve(the_site)
            if got is None:
                gone = doors.target(the_site, logbook)
                return refused_at(door_id, person, caller, gone,
                                  doors.refused(door_id, Reason.NOT_PERMITTED, caller, gone))  # fmt: skip
            logbook, ids = got
        t = doors.target(the_site, logbook, tuple(ids))
        decision = doors.check(door_id, caller, t, transport="http")
        if not decision.allowed:
            return refused_at(door_id, person, caller, t, decision, record_id=record_id)
        return person, the_site

    def refused_at(door_id: str, person, caller, t, decision, *, record_id: str | None = None):
        """The one refusal for the reason, recorded once at the door with who asked, which door
        and why (#1885). A log the person may not read answers 404 naming nothing, or, when they
        can already know of it, 403 ``no_access`` with how to ask (#1867)."""
        from axiom.governance.doors import Reason

        resp = JSONResponse(decision.body(), status_code=decision.status)
        if (decision.reason in (Reason.NOT_PERMITTED, Reason.REVOKED) and person is not None
                and t.scope and t.site):  # fmt: skip
            resp = unreadable(person, t.scope, t.site, record_id)
        doors.record(door_id, caller, t, decision, transport="http", state_dir=_state_dir(),
                     wire=(resp.status_code, _code_of(resp)))  # fmt: skip
        return resp

    def admit_narrowed(request: Request, door_id: str, site: str | None, logbook: str):
        """:func:`admit`, then the site-role read rule as well (#2243): a door that once answered
        by that rule alone keeps it, so moving it onto the one check only narrows. A person the
        check admits and the rule does not (a reviewer at the log their grant names) is refused as
        a log they may not read, recorded once at the door."""
        from axiom.governance.doors import Reason

        got = admit(request, door_id, site, logbook)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        if may_read(person, logbook, the_site):
            return got
        caller, t = doors.caller_from_session(person), doors.target(the_site, logbook)
        return refused_at(door_id, person, caller, t, doors.refused(door_id, Reason.NOT_PERMITTED, caller, t))

    # -- logbooks --------------------------------------------------------------------

    @router.get(subpath + "/roles/me", tags=["attest"])
    async def my_roles(request: Request, site: str | None = None):
        """The signing roles the signed-in person holds at a site, in their one spelling (O1).
        Their own only; there is no write route and no way to list anyone else."""
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        try:
            the_site = _site_for(person, site)
        except PermissionError as exc:
            return refuse(403, str(exc), "site_scope")
        return {"site": the_site, "principal": person["handle"], "roles": list(roles_at(person, the_site))}

    @router.get(subpath + "/logbooks", tags=["attest"])
    async def list_logbooks(request: Request):
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        try:
            site = _site_for(person, None)
        except PermissionError:
            site = None
        roles = roles_at(person, site)
        # A log the person may read, in full; one declared ``listed`` that they may not, by its
        # name only, so they can ask for access (#1867); any other does not exist for them (W1-A9).
        # A log declared ``shown_in_log = false`` (the approvals log) is not listed here, so every
        # client agrees; it is still read, verified and exported by its own routes.
        out = []
        for b in registry.all_logbooks():
            if not b.shown_in_log:
                continue
            if access_rules.can_read(b, roles):
                out.append({**_logbook_json(b, None, roles), "may_read": True})
            elif b.listed and site:
                out.append({"id": b.id, "display": b.display, "may_read": False})
        return {"logbooks": out}

    @router.get(subpath + "/logbooks/{logbook}", tags=["attest"])
    async def get_logbook(request: Request, logbook: str, site: str | None = None):
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        try:
            the_site = _site_for(person, site)
        except PermissionError:
            the_site = None
        try:
            book = registry.get(logbook)
        except LogbookError as exc:
            return refuse(404, str(exc), "not_found")
        roles = roles_at(person, the_site or person.get("site"))
        if not access_rules.can_read(book, roles):
            return unreadable(person, logbook, the_site)
        try:
            out = _logbook_json(book, the_site, roles)
        except LogbookError as exc:
            return refuse(404, str(exc), "not_found")
        # Whether this person holds the importer role for the log now (#1804): a page offers
        # Import only then. The commit is still checked at the gate.
        from . import imports
        from .roles import holds_log_role

        out["may_import"] = bool(the_site) and holds_log_role(
            person["handle"], the_site, book.id, imports.IMPORTER_ROLE, state_dir=_state_dir(),
            now=imports._now())[0]  # fmt: skip
        return out

    # -- drafts -------------------------------------------------------------------

    @router.post(subpath + "/drafts", tags=["attest"])
    async def create_draft(request: Request):
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        body = await body_of(request)
        try:
            site = _site_for(person, body.get("site"))
            content = {"title": body.get("title") or "", "fields": body.get("fields") or {}}
            if body.get("body"):
                content["body"] = body["body"]
            draft_id = service.create_draft(
                site_id=site,
                logbook=str(body.get("logbook") or ""),
                entry_type=str(body.get("entry_type") or ""),
                meaning=str(body.get("meaning") or ""),
                content=content,
                origin="human",
                for_principal=person["handle"],
                occurred_at=body.get("occurred_at"),
            )
        except PermissionError as exc:
            return refuse(403, str(exc), "site")
        except AttestRefused as exc:
            return refuse(422, str(exc))
        return JSONResponse(service.draft(draft_id), status_code=201)

    @router.get(subpath + "/drafts", tags=["attest"])
    async def list_drafts(
        request: Request,
        origin: str | None = None,
        status: str = "open",
        logbook: str | None = None,
        site: str | None = None,
        limit: int = 50,
    ):
        """The session person's own tray. ``origin`` is a prefix (``agent``, ``agent:x``)."""
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        rows = service.list_drafts(
            for_principal=person["handle"], site_id=site, logbook=logbook,
            origin_prefix=origin, status=status or None, limit=limit,
        )  # fmt: skip
        return {"for_principal": person["handle"], "drafts": rows}

    @router.delete(subpath + "/drafts/{draft_id}", tags=["attest"])
    async def discard_draft(request: Request, draft_id: str):
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        d = own_draft(person, draft_id)
        if isinstance(d, JSONResponse):
            return d
        try:
            service.discard(draft_id, by=person["handle"])
        except AttestRefused as exc:
            return refuse(409, str(exc), "conflict")
        return service.draft(draft_id)

    # -- proposals: software puts a draft in a person's tray (unit L1) ---------------

    @router.post(subpath + "/proposals", tags=["attest"])
    async def propose(request: Request):
        """A Bearer API key only, never a person's session. The key's principal gives the origin
        (an installed extension or a roster agent), its bound site the site, and it must carry
        the scope ``attest.propose``."""
        from axiom.extensions.builtins.fleet.api import _bearer_identity

        from . import proposals

        if _person(request) is not None:
            return refuse(403, "a person's session cannot propose; write a draft with POST /drafts",
                          "session")  # fmt: skip
        identity = _bearer_identity(request)
        if identity is None:
            return refuse(401, "a proposal needs a Bearer API key", "no_key")
        if PROPOSE_SCOPE not in (identity.scopes or ()):
            return refuse(403, f"the key does not carry the scope {PROPOSE_SCOPE!r}", "scope")
        if not identity.site:
            return refuse(403, "the key is not bound to a site", "site")
        served = deployment_sites()
        if served is not None and identity.site not in served:
            return refuse(403, f"this node does not serve {identity.site}", "site")
        body = await body_of(request)
        if "origin" in body:
            return refuse(400, "origin is not accepted: it comes from the key", "origin")
        try:
            origin = proposals.origin_for_key(identity.principal)
        except AttestRefused as exc:
            return refuse(403, str(exc), "not_software")
        content = {"title": body.get("title") or "", "fields": body.get("fields") or {}}
        if body.get("body"):
            content["body"] = body["body"]
        try:
            d = proposals.propose(
                site_id=identity.site,
                logbook=str(body.get("logbook") or ""),
                entry_type=str(body.get("entry_type") or ""),
                meaning=str(body.get("meaning") or ""),
                content=content,
                origin=origin,
                for_principal=str(body.get("for_principal") or ""),
                state_dir=_state_dir(),
            )
        except AttestRefused as exc:
            return refuse(422, str(exc))
        return JSONResponse(d, status_code=201)

    @router.get(subpath + "/drafts/{draft_id}", tags=["attest"])
    async def get_draft(request: Request, draft_id: str):
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        return own_draft(person, draft_id)

    @router.put(subpath + "/drafts/{draft_id}", tags=["attest"])
    async def fill_draft(request: Request, draft_id: str):
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        d = own_draft(person, draft_id)
        if isinstance(d, JSONResponse):
            return d
        body = await body_of(request)
        try:
            service.fill(draft_id, body.get("fields") or {}, by=_signatory(person, ()))
        except AttestRefused as exc:
            return refuse(422, str(exc))
        return service.draft(draft_id)

    @router.post(subpath + "/drafts/{draft_id}/present", tags=["attest"])
    async def present(request: Request, draft_id: str):
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        d = own_draft(person, draft_id)
        if isinstance(d, JSONResponse):
            return d
        body = await body_of(request)
        try:
            p = service.present(draft_id, modality=str(body.get("modality") or "screen"))
        except AttestRefused as exc:
            return refuse(422, str(exc))
        return JSONResponse(_presentation_json(p), status_code=201)

    @router.post(subpath + "/drafts/{draft_id}/attachments", tags=["attest"])
    async def attach(request: Request, draft_id: str, name: str | None = None,
                     rendition: str | None = None, policy_version: str | None = None,
                     loss: str | None = None):  # fmt: skip
        """Attach the request body to the person's own open draft (unit LD-4). The body is the
        file's bytes and ``Content-Type`` its media type; a video names its rendition, the
        lossiness policy version and its loss record (JSON). Answers the reference by hash."""
        from . import attachments

        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        d = own_draft(person, draft_id)
        if isinstance(d, JSONResponse):
            return d
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > attachments._max_bytes():
            return refuse(413, f"an attachment is at most {attachments._max_bytes()} bytes", "too_large")
        try:
            loss_record = json.loads(loss) if loss else None
        except ValueError:
            return refuse(422, "loss is a JSON object")
        try:
            ref = attachments.attach(draft_id, await request.body(),
                                     request.headers.get("content-type") or "", by=person["handle"],
                                     name=name, rendition=rendition, policy_version=policy_version,
                                     loss=loss_record)  # fmt: skip
        except AttestRefused as exc:
            return refuse(422, str(exc))
        return JSONResponse({"attachment": ref}, status_code=201)

    @router.delete(subpath + "/drafts/{draft_id}/attachments/{sha256}", tags=["attest"])
    async def detach(request: Request, draft_id: str, sha256: str):
        from . import attachments

        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        d = own_draft(person, draft_id)
        if isinstance(d, JSONResponse):
            return d
        try:
            attachments.detach(draft_id, sha256, by=person["handle"])
        except AttestRefused as exc:
            return refuse(422, str(exc))
        return {"detached": sha256}

    @router.post(subpath + "/presentations/{presentation_id}/respond", tags=["attest"])
    async def respond(request: Request, presentation_id: str):
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        body = await body_of(request)
        try:
            r = service.respond(
                presentation_id,
                principal=_signatory(person, ()).principal,
                answer=str(body.get("answer") or ""),
                via=str(body.get("via") or "screen"),
                transcript=body.get("transcript"),
                latency_ms=body.get("latency_ms"),
                console_id=body.get("console_id"),
                correction=body.get("correction"),
            )
        except AttestRefused as exc:
            return refuse(422, str(exc))
        out: dict[str, Any] = {"response_id": r.response_id, "answer": r.answer}
        if r.next_presentation is not None:
            out["next_presentation"] = _presentation_json(r.next_presentation)
        return out

    # -- signing ------------------------------------------------------------------

    @router.post(subpath + "/sign", tags=["attest"])
    async def sign(request: Request):
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        body = await body_of(request)
        presentation_id = str(body.get("presentation_id") or "")
        grant = body.get("grant")
        if not grant:
            return refuse(400, "signing over HTTP needs a grant from POST /gate/grants", "no_grant")
        try:
            ctx = service.presentation_context(presentation_id)
            roles = roles_for(person["handle"], ctx["site_id"], state_dir=_state_dir(),
                              gate_roles=person.get("gate_roles", ()))  # fmt: skip
            result = service.sign(
                presentation_id,
                signatory=_signatory(person, roles),
                signer=signing.signer(),
                source="screen",
                grant=str(grant),
                grant_keys=signing.public_keys(),
            )
        except AttestRefused as exc:
            code = getattr(exc, "code", "refused")
            detail = str(exc)
            if "holds no role that may sign" in detail:
                from .roles import GATE_PAIRS_KEY, unpaired

                loose = unpaired(ctx["site_id"], person.get("gate_roles", ()))
                if loose:
                    # Told why and how to fix it (#1800): nothing is inferred from a role's name.
                    detail += (
                        f". Your sign-in's roles {loose} are paired with no signing role at "
                        f"{ctx['site_id']}; a site administrator declares the pair in the site "
                        f"setting {GATE_PAIRS_KEY} (gate role = signing role), or grants a "
                        "signing role with `log role grant`"
                    )
            return refuse(403, detail, code)
        rec = result.record
        out: dict[str, Any] = {"record": rec, "uri": f"axiom://attest/sha256:{rec['digest']}"}
        if result.anchor is not None:
            out["anchor"] = {k: (str(v) if k == "created_at" else v) for k, v in result.anchor.items()}
        return JSONResponse(out, status_code=201)

    # -- approvals (unit X3) --------------------------------------------------------

    def _approver(person: dict[str, Any], site: str) -> bool:
        from axiom.extensions.builtins.attest.logbooks import PLATFORM_ADMIN_ROLES

        held = set(roles_for(person["handle"], site, state_dir=_state_dir())) - set(PLATFORM_ADMIN_ROLES)
        return "approver" in held

    def _held_json(action) -> dict[str, Any]:
        return {
            "action_id": action.action_id,
            "name": action.name,
            "reason": action.reason,
            **service.held_view(action),
            "created_at": action.created_at,
            "requested_by": action.requested_by,
            "decide": approvals.AttestDecisionSigner().card_address(action.action_id),
            # Reject happens at once, at the gate, without the confirm card (held card D1).
            "reject": approvals.reject_address(action.action_id),
        }

    @router.get(subpath + "/approvals/pending", tags=["attest"])
    async def approvals_pending(request: Request, site: str | None = None):
        """The held actions the session's person may decide: all of them for an approver at this
        site, none otherwise. Runs reconcile first, so a decision whose gate step was lost moves."""
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        try:
            the_site = _site_for(person, site)
        except PermissionError as exc:
            return refuse(403, str(exc), "site")
        g = approvals.gate()
        approvals.reconcile(g)
        decides = _approver(person, the_site)
        if decides:
            held = g.pending()[: approvals.RECONCILE_LIMIT]
            return {"site_id": the_site, "signed": approvals.flag_on(),
                    "pending": [{**_held_json(a), "may_decide": True} for a in held]}  # fmt: skip
        # A member of the site (they hold a role there) sees the held actions read-only, who can
        # decide them and their own request for the approver role (held card, no access; #1867).
        # Anyone else sees none.
        from axiom.extensions.builtins.attest.logbooks import PLATFORM_ADMIN_ROLES

        member = set(roles_at(person, the_site)) - set(PLATFORM_ADMIN_ROLES)
        if not member:
            return {"site_id": the_site, "signed": approvals.flag_on(), "pending": []}
        held = g.pending()[: approvals.RECONCILE_LIMIT]
        view = [{k: v for k, v in _held_json(a).items() if k not in ("decide", "reject")} | {"may_decide": False}
                for a in held]  # fmt: skip
        handle = person["handle"]
        return {
            "site_id": the_site, "signed": approvals.flag_on(), "pending": view,
            "approver_access": {
                "deciders": access_requests._named(  # noqa: SLF001
                    access_requests.deciders(the_site, access_requests.ROLE, access_requests.APPROVER, _state_dir()),
                    but=handle),
                "request": access_requests.own_view(handle, access_requests.ROLE, access_requests.APPROVER),
            },
        }  # fmt: skip

    @router.post(subpath + "/approvals/access-request", tags=["attest"])
    async def approvals_access_request(request: Request):
        """Ask for the approver role at the session's site: ``{note?}``. Answers what was sent and to
        whom; a second ask returns the open request (#1867)."""
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        body = await body_of(request)
        try:
            the_site = _site_for(person, body.get("site"))
        except PermissionError as exc:
            return refuse(403, str(exc), "site")
        if _approver(person, the_site):
            return refuse(409, "you already hold the approver role", "already")
        req = access_requests.ask_for_role(person["handle"], the_site, str(body.get("note") or ""), _state_dir())
        return JSONResponse(req, status_code=200 if req.get("already_open") else 201)

    @router.post(subpath + "/approvals/{action_id}/decision", tags=["attest"])
    async def approvals_decision(request: Request, action_id: str):
        """A draft of the session's person's decision on a held action: ``{decision: approved |
        rejected, reason?}``. The existing present, respond and ``/sign`` (with a gate grant)
        complete it; the signature moves the action."""
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        body = await body_of(request)
        decision = body.get("decision")
        if decision not in ("approved", "rejected"):
            return refuse(422, "decision is approved or rejected", "decision")
        try:
            the_site = _site_for(person, body.get("site"))
        except PermissionError as exc:
            return refuse(403, str(exc), "site")
        action = approvals.gate().get(action_id)
        if action is None:
            return refuse(404, f"no held action {action_id}", "not_found")
        if not _approver(person, the_site):
            return refuse(403, "only an approver can decide this", "not_approver")
        if action.status.value != "pending":
            return refuse(409, f"action {action_id} is already {action.status.value}", "settled")
        try:
            draft_id = service.create_decision_draft(
                site_id=the_site, action=action, approving=decision == "approved",
                reason=str(body.get("reason") or ""), origin="human", for_principal=person["handle"],
            )  # fmt: skip
        except AttestRefused as exc:
            return refuse(422, str(exc))
        return JSONResponse(service.draft(draft_id), status_code=201)

    @router.get(subpath + "/decisions/{action_id}", tags=["attest"])
    async def decision(request: Request, action_id: str, site: str | None = None):
        """A decided action's decision in words, for the one drawer (approvals design 2026-11-18):
        who decided, when, and what, then the record one step away, with its verification.

        Readable by anyone who can see the approved thing (Q3): a person who holds a role at the
        session's site. The approvals log itself (its list, verify, export) keeps its own rule. A
        pending action is 409 ``pending``; an unknown one, or a person with no role here, is 404."""
        found: dict[str, Any] = {}

        def the_action(the_site: str):
            found["action"] = approvals.gate().get(action_id)
            if found["action"] is None:
                return None
            view = approvals.decision_view(found["action"])
            found["view"] = view
            rec = (view or {}).get("record") or {}
            return rec.get("logbook") or "approvals", ((rec["attestation_id"],) if rec.get("attestation_id") else ())

        got = admit(request, "attest.http.decision", site, resolve=the_action)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        view = found["view"]
        if view is None:
            return refuse(409, f"action {action_id} is still waiting for a decision", "pending")
        rec = view.get("record")
        if rec and rec.get("seq") is not None and rec.get("site_id") and rec.get("logbook"):
            from axiom.attest import verify as verify_lib

            seq = int(rec["seq"])
            try:
                report = verify_lib.chain(rec["site_id"], rec["logbook"], seq, seq,
                                          public_keys=signing.public_keys())  # fmt: skip
                view["verified"] = {"ok": report.ok, "checked_at": datetime.now(UTC).isoformat()}
            except Exception:  # noqa: BLE001 - a record that cannot be checked says so, never fails the read
                view["verified"] = {"ok": None, "checked_at": None}
            _read(person, "decision", rec["site_id"], rec["logbook"], ids=(rec["attestation_id"],),
                  params={"action_id": action_id})  # fmt: skip
        return view

    # -- asking for access (#1867) ------------------------------------------------------

    def _askable(person: dict[str, Any], logbook: str, site: str | None, record_id: str | None):
        """The log, when the person may not read it and can already know of it; else a refusal
        that names nothing (404), or 409 when they can read it already."""
        try:
            the_site = _site_for(person, site)
        except PermissionError as exc:
            return refuse(403, str(exc), "site")
        try:
            book = registry.get(logbook)
        except LogbookError:
            return refuse(404, f"no log {logbook}", "not_found")
        if access_rules.can_read(book, roles_at(person, the_site)):
            return refuse(409, f"you can already read {book.display}", "already")
        if not access_requests.knowable(person["handle"], the_site, book, record_id):
            return refuse(404, f"no log {logbook}", "not_found")
        return book, the_site

    @router.get(subpath + "/{logbook}/access-request", tags=["attest"])
    async def my_access_request(request: Request, logbook: str, site: str | None = None,
                                record: str | None = None):  # fmt: skip
        """The person's own request for a log they may not read: the open one, and the last refusal."""
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        got = _askable(person, logbook, site, record)
        if isinstance(got, JSONResponse):
            return got
        return access_requests.own_view(person["handle"], access_requests.LOG, got[0].id)

    @router.post(subpath + "/{logbook}/access-request", tags=["attest"])
    async def ask_for_access(request: Request, logbook: str):
        """Ask to read a log: ``{note?, record?, site?}``. ``record`` is the entry whose link the
        person holds. Answers what was sent and to whom; a second ask returns the open request."""
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        body = await body_of(request)
        got = _askable(person, logbook, body.get("site"), body.get("record"))
        if isinstance(got, JSONResponse):
            return got
        book, the_site = got
        req = access_requests.ask_for_log(person["handle"], the_site, book, str(body.get("note") or ""), _state_dir())
        return JSONResponse(req, status_code=200 if req.get("already_open") else 201)

    def _request_act(act):
        from axiom.governance.access.requests import RequestNotFound, RequestRefused

        try:
            return act()
        except RequestNotFound as exc:
            return refuse(404, str(exc), "not_found")
        except RequestRefused as exc:
            return refuse(409, str(exc), "refused")

    @router.post(subpath + "/access-requests/{request_id}/withdraw", tags=["attest"])
    async def withdraw_access_request(request: Request, request_id: str):
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        from axiom.governance.access import requests as reqs

        return _request_act(lambda: access_requests._public(reqs.withdraw(request_id, requester=person["handle"])))  # noqa: SLF001

    @router.post(subpath + "/access-requests/{request_id}/remind", tags=["attest"])
    async def remind_access_request(request: Request, request_id: str):
        """Remind the people who decide, at most once a day."""
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        from axiom.governance.access import requests as reqs

        return _request_act(lambda: access_requests._public(reqs.remind(request_id, requester=person["handle"])))  # noqa: SLF001

    @router.get(subpath + "/access-requests", tags=["attest"])
    async def access_requests_to_answer(request: Request, site: str | None = None):
        """The open requests the session's person decides (they hold a log's ``access_by`` role, or
        are an approver for the approver role)."""
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        try:
            the_site = _site_for(person, site)
        except PermissionError as exc:
            return refuse(403, str(exc), "site")
        return {"site_id": the_site, "requests": access_requests.to_answer(person["handle"], the_site, _state_dir())}

    @router.post(subpath + "/access-requests/{request_id}/answer", tags=["attest"])
    async def answer_access_request(request: Request, request_id: str):
        """Share or decline: ``{approve, reason?}``. Sharing grants the role the request names; a
        refusal needs a reason, which the person who asked reads as written."""
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        body = await body_of(request)
        approve = body.get("approve") is True
        from axiom.governance.access.requests import RequestNotFound, RequestRefused

        try:
            return access_requests.answer(person["handle"], request_id, approve=approve,
                                          reason=str(body.get("reason") or ""), state_dir=_state_dir())  # fmt: skip
        except RequestNotFound as exc:
            return refuse(404, str(exc), "not_found")
        except RequestRefused as exc:
            return refuse(422 if not approve else 409, str(exc), "refused")

    # -- records ------------------------------------------------------------------

    @router.get(subpath + "/{logbook}/records", tags=["attest"])
    async def list_records(
        request: Request,
        logbook: str,
        site: str | None = None,
        limit: int = 50,
        before_seq: int | None = None,
        after_seq: int | None = None,
        unacknowledged: str | None = None,
        cosign: str | None = None,
        entry_type: list[str] | None = Query(None),
        meaning: list[str] | None = Query(None),
        signer: str | None = None,
        from_: str | None = Query(None, alias="from"),
        to: str | None = None,
        interval: str | None = None,
        q: str | None = None,
        order: str = "seq",
        before: str | None = None,
        after: str | None = None,
    ):
        """One page of a logbook's records, newest page by default (unit W3): a keyset on ``seq``
        (``before_seq`` for older rows, ``after_seq`` for newer), ``limit`` capped at
        ``PAGE_LIMIT`` and applied by the database, every filter a WHERE clause, no count. Rows
        are the brief (id, seq, time, type, signer, title, flags); the record is read on open.
        A page answers 304 to ``If-None-Match`` with its own ETag. With ``unacknowledged=1``,
        only the entries nobody has acknowledged (unit L3); with ``cosign=pending``, only those
        waiting for a co-signature (unit L4). With ``order=occurred`` the page is sorted by when
        each entry happened (an import placed by its own time, #1804) and pages by the cursor
        ``before`` / ``after`` = ``<occurred_at>~<seq>``, given back as ``oldest_key`` and
        ``newest_key``."""
        got = admit(request, "attest.http.records", site, logbook)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        # The log's declared field filters (ADR-268 D3), read only after the one check above:
        # ``field.<id>`` and its ``.contains``, ``.gte``, ``.lte`` and ``.unit`` forms.
        asked: dict[str, Any] = {}
        for k, v in request.query_params.multi_items():
            if k.startswith("field."):
                asked.setdefault(k, []).append(v)
        try:
            book = registry.get(logbook) if asked else None
        except LogbookError:
            book = None
        try:
            wanted = filters.parse_filters(
                {"entry_type": entry_type, "meaning": meaning, "signer": signer,
                 "from": from_, "to": to, "interval": interval, "q": q, **asked}, book,
            )  # fmt: skip
        except (ValueError, LogbookError) as exc:
            return refuse(400, str(exc), "filter")
        n = max(1, min(int(limit), service.PAGE_LIMIT))
        if unacknowledged in ("1", "true"):
            rows = service.unacknowledged(the_site, logbook, newest=n)
            has_more = False
        elif cosign == "pending":
            rows = service.pending_cosigns(the_site, logbook, newest=n)
            has_more = False
        elif order == "occurred":
            try:
                before_key, after_key = _cursor(before), _cursor(after)
            except ValueError as exc:
                return refuse(400, str(exc), "filter")
            page = wanted.apply(logbook, the_site, limit=n + 1, order="occurred",
                                before_key=before_key, after_key=after_key)  # fmt: skip
            if after_key is not None:
                has_more, page = len(page) > n, page[:n]
            else:
                has_more, page = len(page) > n, page[-n:]
            rows = service.briefs(page)
        elif order != "seq":
            return refuse(400, "order is seq or occurred", "filter")
        else:
            # One row past the page says whether there is more, without a count.
            page = wanted.apply(
                logbook, the_site, before_seq=before_seq, after_seq=after_seq, limit=n + 1
            )
            if after_seq is not None:
                has_more, page = len(page) > n, page[:n]
            else:
                has_more, page = len(page) > n, page[-n:]
            rows = service.briefs(page)
        body = {
            "site_id": the_site,
            "logbook": logbook,
            "records": rows,
            "page": {
                "limit": n,
                "before_seq": before_seq,
                "after_seq": after_seq,
                "has_more": has_more,
                "oldest_seq": rows[0]["seq"] if rows else None,
                "newest_seq": rows[-1]["seq"] if rows else None,
            },
        }
        if order == "occurred":
            body["page"].update(order="occurred",
                                oldest_key=f"{rows[0]['occurred_at']}~{rows[0]['seq']}" if rows else None,
                                newest_key=f"{rows[-1]['occurred_at']}~{rows[-1]['seq']}" if rows else None)  # fmt: skip
        _read(person, "records", the_site, logbook, count=len(rows),
              params={"logbook": logbook, "limit": n, "before_seq": before_seq, "after_seq": after_seq})  # fmt: skip
        etag = _page_etag(rows)
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag})
        return JSONResponse(body, headers={"ETag": etag})

    @router.get(subpath + "/{logbook}/intervals", tags=["attest"])
    async def list_intervals(
        request: Request, logbook: str, site: str | None = None, kind: str | None = None
    ):
        """Every interval the logbook has run at the site, with its counts, and the gaps between
        them, computed here and never from a browser's clock (unit W3)."""
        got = admit(request, "attest.http.intervals", site, logbook)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        listing = intervals.listing(the_site, logbook, kind=kind)
        # The counts are read from the records, so this is a read of the log and is recorded (X2).
        _read(person, "intervals", the_site, logbook, count=len(listing.get("intervals") or []),
              params={"logbook": logbook, "kind": kind})  # fmt: skip
        return {"site_id": the_site, "logbook": logbook, **listing}

    @router.get(subpath + "/{logbook}/filters", tags=["attest"])
    async def list_filters(request: Request, logbook: str, site: str | None = None,
                           field: str | None = None, prefix: str | None = None):  # fmt: skip
        """The log's declared filters (ADR-268 D5): field, label, field type, control, unit and the
        units a bound may be given in, ``match``, the covered entry types and, for a choice or an
        exact-value text, the values this reader may pick, from entries at their site only (at
        most 50; ``prefix`` looks up more, ``field`` narrows to one filter). The same check and
        refusal as the records door, through the one check (unit LD-1); recorded as
        ``attest.read.filters``."""
        got = admit(request, "attest.http.filters", site, logbook)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        try:
            book = registry.get(logbook)
        except LogbookError as exc:
            return refuse(404, str(exc), "not_found")
        listed = field_index.describe(book, the_site, field=field, prefix=prefix or None)
        _read(person, "filters", the_site, logbook, count=len(listed),
              params={"logbook": logbook, "field": field, "prefix": prefix})  # fmt: skip
        return {"site_id": the_site, "logbook": logbook, "filters": listed}

    @router.get(subpath + "/{logbook}/versions", tags=["attest"])
    async def list_versions(request: Request, logbook: str, site: str | None = None,
                            entry_type: str | None = None, keys: str | None = None):  # fmt: skip
        """The versions of a declared key set (``keys``, comma-separated field ids), derived from
        the log's signed records, newest first, each naming the entry that opened it and, per key,
        its change since the version before, worded here (#1803). The same check and refusal as
        the records door, through the one check (unit LD-1); recorded as
        ``attest.read.versions``. No keys is an empty history, not an error."""
        got = admit(request, "attest.http.versions", site, logbook)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        asked = [k.strip() for k in (keys or "").split(",") if k.strip()]
        try:
            body = versions.derive(the_site, logbook, asked, entry_type=entry_type or None)
        except LogbookError as exc:
            return refuse(404, str(exc), "not_found")
        _read(person, "versions", the_site, logbook, count=len(body["versions"]),
              params={"logbook": logbook, "entry_type": entry_type, "keys": ",".join(asked)})  # fmt: skip
        return body

    @router.get(subpath + "/{logbook}/reviews/coverage", tags=["attest"])
    async def review_coverage(request: Request, logbook: str, site: str | None = None):
        """Review coverage of the log (#1817): the number of reviews, the last one, the records a
        review covers, the ranges never reviewed and the same per month. The same check as the
        records door (unit LD-1); a review counts only from a reviews log the caller may also
        read, so nothing hidden is counted. Recorded as ``attest.read.reviews``."""
        from . import reviews

        got = admit(request, "attest.http.reviews_coverage", site, logbook)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        caller = doors.caller_from_session(person)
        try:
            body = reviews.coverage(the_site, logbook, may_read=lambda b: doors.readable(
                caller, "attest.http.reviews_coverage", the_site, b))  # fmt: skip
        except LogbookError as exc:
            return refuse(404, str(exc), "not_found")
        _read(person, "reviews", the_site, logbook, count=body["reviews"],
              params={"logbook": logbook})  # fmt: skip
        return body

    @router.get(subpath + "/{logbook}/records/{attestation_id}", tags=["attest"])
    async def get_record(request: Request, logbook: str, attestation_id: str, site: str | None = None):
        # One refusal per caller at every door (#1886): a session that belongs to another site
        # is told so (403 site) before anything is looked up; a record that is not at the
        # person's own site, or a log they may not read there, does not exist for them (404).
        found: dict[str, Any] = {}

        def the_record(the_site: str):
            rec = service.record(attestation_id)
            if rec is None or rec["logbook"] != logbook or rec["site_id"] != the_site:
                return None
            found["rec"] = rec
            return logbook, (attestation_id,)

        got = admit(request, "attest.http.record", site, logbook, record_id=attestation_id,
                    resolve=the_record)  # fmt: skip
        if isinstance(got, JSONResponse):
            return got
        person, _site = got
        rec = found["rec"]
        _read(person, "record", rec["site_id"], logbook, ids=[attestation_id],
              params={"logbook": logbook, "id": attestation_id})  # fmt: skip
        return {
            "record": rec,
            "uri": f"axiom://attest/sha256:{rec['digest']}",
            "thread": service.thread(attestation_id),
            # Change since the previous signed value, read now, after corrections (unit L7).
            "changes": changes.for_record(rec),
            # What this record authorised and what it is about (unit X4).
            "links": service.links(attestation_id, state_dir=_state_dir()),
        }

    @router.get(subpath + "/{logbook}/records/{attestation_id}/attachments/{sha256}", tags=["attest"])
    async def get_attachment(request: Request, logbook: str, attestation_id: str, sha256: str,
                             site: str | None = None):  # fmt: skip
        """An attachment's bytes (ADR-251 D6, unit LD-4). The record is admitted by the one check,
        exactly as the record door admits it; the hash is served only when that record names it.
        A hash the record does not name answers as a record that does not exist, and the store is
        never asked about it, so a known hash confirms nothing across the door. The bytes are
        streamed here; no location of them is ever handed out."""
        from axiom.governance.doors import Reason

        from . import attachments

        found: dict[str, Any] = {}

        def the_record(the_site: str):
            rec = service.record(attestation_id)
            if rec is None or rec["logbook"] != logbook or rec["site_id"] != the_site:
                return None
            found["rec"] = rec
            return logbook, (attestation_id,)

        door = "attest.http.attachment"
        got = admit(request, door, site, logbook, record_id=attestation_id, resolve=the_record)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        ref = attachments.named(found["rec"], sha256)
        gone_by = _removed_blob(found["rec"], sha256) if ref is None else None
        if gone_by is not None:
            # The record's content and this blob were removed under the log's retention rule:
            # the hash resolves to the tombstone that names it (unit LD-6), after the same check.
            _read(person, "attachment", the_site, logbook, ids=[attestation_id],
                  params={"logbook": logbook, "sha256": sha256, "removed": True})  # fmt: skip
            return JSONResponse({"error": "removed under the log's retention rule", "code": "removed",
                                 "tombstone": gone_by}, status_code=410)  # fmt: skip
        if ref is None:
            caller = doors.caller_from_session(person)
            gone = doors.target(the_site, logbook)
            return refused_at(door, person, caller, gone,
                              doors.refused(door, Reason.NOT_PERMITTED, caller, gone))  # fmt: skip
        try:
            data = attachments.read(the_site, sha256)
        except attachments.Altered:
            doors.clear()
            return refuse(409, "this attachment's bytes no longer match the hash its record "
                               "signed; verify the log", "attachment_altered")  # fmt: skip
        if data is None:
            doors.clear()
            return refuse(404, "this attachment's bytes are not on this node; restore validation "
                               "names the record", "attachment_missing")  # fmt: skip
        _read(person, "attachment", the_site, logbook, ids=[attestation_id],
              params={"logbook": logbook, "id": attestation_id, "sha256": sha256})  # fmt: skip
        name = str(ref.get("name") or sha256).replace('"', "")
        return Response(data, media_type=str(ref["media_type"]), headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cache-Control": "private, no-store",
            "ETag": f'"sha256:{sha256}"',
        })  # fmt: skip

    @router.post(subpath + "/{logbook}/records/{attestation_id}/ack", tags=["attest"])
    async def acknowledge(request: Request, logbook: str, attestation_id: str):
        """A draft by which the session's person acknowledges a signed record (unit L3). The
        existing present, respond and sign routes complete it."""
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        rec = service.record(attestation_id)
        missing = refuse(404, f"no record {attestation_id} in {logbook}", "not_found")
        if rec is None or rec["logbook"] != logbook:
            return missing
        body = await body_of(request)
        try:
            site = _site_for(person, body.get("site") or rec["site_id"])
        except PermissionError:
            return missing
        if site != rec["site_id"]:
            return missing
        try:
            draft_id = service.create_ack_draft(
                site_id=site, target=attestation_id, origin="human",
                for_principal=person["handle"], logbook=logbook,
            )  # fmt: skip
        except AttestRefused as exc:
            return refuse(422, str(exc))
        return JSONResponse(service.draft(draft_id), status_code=201)

    @router.get(subpath + "/{logbook}/seal/preview", tags=["attest"])
    async def seal_preview(
        request: Request,
        logbook: str,
        boundary: str | None = None,
        from_seq: int | None = None,
        to_seq: int | None = None,
        site: str | None = None,
    ):
        """What a close-out of this log's period would state, computed and not stored (unit L5)."""
        got = admit(request, "attest.http.seal_preview", site, logbook)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        try:
            value = service.seal_preview(the_site, logbook, boundary=boundary, from_seq=from_seq, to_seq=to_seq)
        except service.NothingToClose as exc:
            # Nothing to close (Log views design, change 29): the facts a page says it in.
            return JSONResponse({"detail": str(exc), "code": "nothing_to_close", **exc.facts}, status_code=422)
        except AttestRefused as exc:
            return refuse(422, str(exc))
        _read(person, "seal", the_site, logbook, params={"logbook": logbook, "preview": True})
        return {"site_id": the_site, "logbook": logbook, **value}

    @router.get(subpath + "/{logbook}/seal/due", tags=["attest"])
    async def seal_due(request: Request, logbook: str, site: str | None = None):
        """The log's clock periods that ended and are not closed, with the action that closes
        each (#1806). Only a person who may close the log sees them; anyone else gets none."""
        got = admit(request, "attest.http.seal_due", site, logbook)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        try:
            due = service.unsealed_periods(the_site, logbook, viewer=person["handle"],
                                           state_dir=_state_dir())  # fmt: skip
        except LogbookError as exc:
            return refuse(404, str(exc), "not_found")
        _read(person, "seal", the_site, logbook, count=len(due), params={"logbook": logbook, "due": True})
        return {"site_id": the_site, "logbook": logbook, "periods": due}

    @router.post(subpath + "/{logbook}/seal", tags=["attest"])
    async def seal_logbook(request: Request, logbook: str):
        """A draft that closes out a period of this log for the session's person (unit L5): their
        summary, and the range, chain head and open items the server computed. The existing
        present, respond and sign routes complete it, and ``/sign`` reports the anchor."""
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        try:
            registry.get(logbook)
        except LogbookError as exc:
            return refuse(404, str(exc), "not_found")
        body = await body_of(request)
        try:
            the_site = _site_for(person, body.get("site"))
        except PermissionError as exc:
            return refuse(403, str(exc), "site")
        if not may_read(person, logbook, the_site):
            return unreadable(person, logbook, the_site)
        try:
            draft_id = service.create_seal_draft(
                site_id=the_site, logbook=logbook, summary=str(body.get("summary") or ""),
                origin="human", for_principal=person["handle"], boundary=body.get("boundary") or None,
                from_seq=body.get("from_seq"), to_seq=body.get("to_seq"),
            )  # fmt: skip
        except AttestRefused as exc:
            return refuse(422, str(exc))
        return JSONResponse(service.draft(draft_id), status_code=201)

    @router.post(subpath + "/{logbook}/records/{attestation_id}/cosign", tags=["attest"])
    async def cosign_record(request: Request, logbook: str, attestation_id: str):
        """A draft by which the session's person co-signs a statement whose type requires it
        (unit L4). The existing present, respond and sign routes complete it; a stale sign-in
        is refused at the gate with ``reauth_required`` and ``max_age``."""
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        rec = service.record(attestation_id)
        missing = refuse(404, f"no record {attestation_id} in {logbook}", "not_found")
        if rec is None or rec["logbook"] != logbook:
            return missing
        body = await body_of(request)
        try:
            site = _site_for(person, body.get("site") or rec["site_id"])
        except PermissionError:
            return missing
        if site != rec["site_id"]:
            return missing
        try:
            draft_id = service.create_cosign_draft(
                site_id=site, target=attestation_id, origin="human",
                for_principal=person["handle"], logbook=logbook,
            )  # fmt: skip
        except AttestRefused as exc:
            return refuse(422, str(exc))
        return JSONResponse(service.draft(draft_id), status_code=201)

    @router.post(subpath + "/{logbook}/records/{attestation_id}/supplement", tags=["attest"])
    async def supplement(request: Request, logbook: str, attestation_id: str):
        """A draft that corrects, clarifies or adds to a signed record, for the session's person
        (unit L2). The existing present, respond and sign routes complete it."""
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        rec = service.record(attestation_id)
        missing = refuse(404, f"no record {attestation_id} in {logbook}", "not_found")
        if rec is None or rec["logbook"] != logbook:
            return missing
        body = await body_of(request)
        try:
            site = _site_for(person, body.get("site") or rec["site_id"])
        except PermissionError:
            return missing
        if site != rec["site_id"]:
            return missing
        content: dict[str, Any] = {"fields": body.get("fields") or {}}
        for key in ("title", "body"):
            if body.get(key):
                content[key] = body[key]
        from axiom.vega.identity.node_key import NodeKeyUnavailable

        from .logbooks import LogbookError

        try:
            if not registry.get(logbook).signed:
                # A plain log's edit is a correcting entry, appended at once (ADR-290 D7).
                roles = roles_for(person["handle"], site, state_dir=_state_dir(),
                                  gate_roles=person.get("gate_roles", ()))  # fmt: skip
                rec = service.record_supplement(
                    site_id=site, logbook=logbook, target=attestation_id, reason=body.get("reason"),
                    content=content, by=_signatory(person, roles), source="screen",
                )  # fmt: skip
                return JSONResponse({"record": rec, "uri": f"axiom://attest/sha256:{rec['digest']}"},
                                    status_code=201)  # fmt: skip
            draft_id = service.create_supplement_draft(
                site_id=site, target=attestation_id, reason=body.get("reason"),
                content=content, origin="human", for_principal=person["handle"], logbook=logbook,
            )  # fmt: skip
        except LogbookError as exc:
            return refuse(404, str(exc), "not_found")
        except NodeKeyUnavailable as exc:
            return refuse(503, f"the node key is not available: {exc}; nothing was written", "node_key")
        except AttestRefused as exc:
            detail = str(exc)
            denied = "holds no role" in detail or detail.startswith("posture ")
            return refuse(403 if denied else 422, detail)
        return JSONResponse(service.draft(draft_id), status_code=201)

    # -- plain logs (ADR-290): one step, by the session's person ---------------------------------

    @router.post(subpath + "/{logbook}/entries", tags=["attest"])
    async def write_entry(request: Request, logbook: str):
        """One entry to a plain log, written by the session's person (unit PL). A signed log
        refuses it: its entries go through drafts, presentation and signing."""
        person = who(request)
        if isinstance(person, JSONResponse):
            return person
        body = await body_of(request)
        from axiom.vega.identity.node_key import NodeKeyUnavailable

        from .logbooks import LogbookError

        try:
            site = _site_for(person, body.get("site"))
            roles = roles_for(person["handle"], site, state_dir=_state_dir(),
                              gate_roles=person.get("gate_roles", ()))  # fmt: skip
            content: dict[str, Any] = {"title": body.get("title") or "", "fields": body.get("fields") or {}}
            if body.get("body"):
                content["body"] = body["body"]
            rec = service.record_entry(
                site_id=site, logbook=logbook, entry_type=str(body.get("entry_type") or ""),
                content=content, by=_signatory(person, roles), meaning=body.get("meaning"),
                occurred_at=body.get("occurred_at"), source="screen",
            )  # fmt: skip
        except PermissionError as exc:
            return refuse(403, str(exc), "site")
        except LogbookError as exc:
            return refuse(404, str(exc), "not_found")
        except NodeKeyUnavailable as exc:
            return refuse(503, f"the node key is not available: {exc}; nothing was written", "node_key")
        except AttestRefused as exc:
            detail = str(exc)
            denied = "holds no role" in detail or detail.startswith("posture ")
            return refuse(403 if denied else 422, detail, getattr(exc, "code", "refused"))
        return JSONResponse({"record": rec, "uri": f"axiom://attest/sha256:{rec['digest']}"}, status_code=201)

    # -- imports (#1804): a dry run here; the commit is at the gate, never on this API ----------

    @router.post(subpath + "/{logbook}/imports/dry-run", tags=["attest"])
    async def import_dry_run(request: Request, logbook: str):
        """What importing the history in ``content`` (mapped JSON Lines) would write: counts,
        every mapping decision, warnings and the digest. Writes nothing to the chain. For a person
        holding the importer role for the log, the dry run is kept and ``commit_url`` names the
        page at the node's gate where they commit it with their own sign-in; there is no HTTP
        route that commits an import (ADR-262)."""
        from . import imports

        body = await body_of(request)
        # The one check (unit LD-1, #2243), with the site the body or the query names.
        got = admit_narrowed(request, "attest.http.import_dry_run",
                             body.get("site") or request.query_params.get("site"), logbook)  # fmt: skip
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        content = body.get("content")
        if not isinstance(content, str) or not content.strip():
            return refuse(400, "send the mapped history as content, JSON Lines text", "no_content")
        from .roles import holds_log_role

        held, _why = holds_log_role(person["handle"], the_site, logbook, imports.IMPORTER_ROLE,
                                    state_dir=_state_dir(), now=imports._now())  # fmt: skip
        try:
            if held:
                out = imports.prepare(the_site, logbook, content.encode("utf-8"), by=person["handle"],
                                      source=body.get("source"), return_to=body.get("return_to"),
                                      state_dir=_state_dir())  # fmt: skip
                out["commit_url"] = f"/gate/import/commit?prepared_id={out['prepared_id']}"
            else:
                out = imports.dry_run(the_site, logbook, content.encode("utf-8"), source=body.get("source"))
                out.update(prepared_id=None, commit_url=None)
        except AttestRefused as exc:
            return refuse(422, str(exc))
        out["may_commit"] = held
        _read(person, "imports", the_site, logbook, params={"logbook": logbook, "dry_run": True})
        return JSONResponse(out)

    @router.get(subpath + "/{logbook}/imports", tags=["attest"])
    async def import_batches(request: Request, logbook: str, site: str | None = None):
        """The log's import batches: when, by whom, how many entries, and any withdrawal."""
        from . import imports

        got = admit(request, "attest.http.imports", site, logbook)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        batches = imports.batches(the_site, logbook)
        _read(person, "imports", the_site, logbook, count=len(batches), params={"logbook": logbook})
        return JSONResponse({"site_id": the_site, "logbook": logbook, "batches": batches})

    @router.get(subpath + "/{logbook}/retention", tags=["attest"])
    async def retention_report(request: Request, logbook: str, site: str | None = None):
        """The log's retention, declared, in force and next due (unit LD-6): what the Log page
        shows, by the one check; no record content."""
        from . import retention

        got = admit(request, "attest.http.retention", site, logbook)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        body = retention.report(the_site, logbook)
        _read(person, "retention", the_site, logbook, params={"logbook": logbook})
        return JSONResponse(body)

    @router.get(subpath + "/{logbook}/archives", tags=["attest"])
    async def archived_periods(request: Request, logbook: str, site: str | None = None):
        """The log's sealed periods archived as packages (unit LD-5): metadata only, by the one
        check; a log the person may not read has none they can learn of."""
        from . import archives

        got = admit(request, "attest.http.archives", site, logbook)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        rows = archives.listed(the_site, logbook)
        _read(person, "archive", the_site, logbook, count=len(rows), params={"logbook": logbook})
        return JSONResponse({"site_id": the_site, "logbook": logbook, "archives": rows})

    @router.get(subpath + "/{logbook}/obligations", tags=["attest"])
    async def obligation_state(request: Request, logbook: str, site: str | None = None):
        """What is due, when, and whether it is ok, due soon or missed."""
        from datetime import UTC, datetime

        from . import obligations

        got = admit(request, "attest.http.obligations", site, logbook)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        try:
            states = obligations.evaluate(the_site, logbook, now=datetime.now(UTC))
        except LogbookError as exc:
            return refuse(404, str(exc), "not_found")
        _read(person, "obligations", the_site, logbook, count=len(states), params={"logbook": logbook})
        return {
            "site_id": the_site,
            "logbook": logbook,
            "obligations": [
                {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in st.items()}
                for st in states
            ],
            # The misses, with the id an explaining entry names (#1810).
            "misses": obligations.misses(the_site, logbook),
        }

    @router.get(subpath + "/{logbook}/crosschecks", tags=["attest"])
    async def crosscheck_facts(request: Request, logbook: str, site: str | None = None,
                               result: str | None = None, attestation_id: str | None = None):  # fmt: skip
        """Cross-check facts beside the records, filterable to one ``result`` or one record, and
        each predicate's latest state, worded (#1816). The same check and refusal as the records
        door (unit LD-1); recorded as ``attest.read.crosschecks``."""
        from . import crosscheck

        got = admit(request, "attest.http.crosschecks", site, logbook)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        try:
            body = crosscheck.view(the_site, logbook, result=result or None,
                                   attestation_id=attestation_id or None)  # fmt: skip
        except crosscheck.FilterError as exc:
            return refuse(400, str(exc), "filter")
        except LogbookError as exc:
            return refuse(404, str(exc), "not_found")
        _read(person, "crosschecks", the_site, logbook, count=len(body["crosschecks"]),
              params={"logbook": logbook, "result": result, "attestation_id": attestation_id})  # fmt: skip
        return body

    @router.post(subpath + "/{logbook}/verify", tags=["attest"])
    async def verify(
        request: Request,
        logbook: str,
        site: str | None = None,
        from_seq: int | None = None,
        to_seq: int | None = None,
    ):
        """Verify the chain, whole or a slice (``from_seq``, ``to_seq``; unit W3, ADR-241 D7): a
        page verifies the records it holds, starting after the stored digest of ``from_seq - 1``,
        and never walks the whole chain for a surface."""
        got = admit(request, "attest.http.verify", site, logbook)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        keys = signing.public_keys()
        if from_seq is None and to_seq is None:
            report = service.verify_logbook(the_site, logbook, keys)
        else:
            from axiom.attest import verify as verify_lib

            try:
                report = verify_lib.chain(the_site, logbook, from_seq, to_seq, public_keys=keys)
            except ValueError as exc:
                return refuse(400, str(exc), "slice")
        _read(person, "verify", the_site, logbook, count=report.checked,
              params={"logbook": logbook, "from_seq": from_seq, "to_seq": to_seq})  # fmt: skip
        return {
            "site_id": the_site,
            "logbook": logbook,
            "from_seq": from_seq,
            "to_seq": to_seq,
            "ok": report.ok,
            "checked": report.checked,
            "head_seq": report.head_seq,
            "head_digest": report.head_digest,
            "first_bad_seq": report.first_bad_seq,
            "reason": report.reason,
        }

    # -- exports (unit L6) -----------------------------------------------------------
    # A person who cannot read the log's site gets 404: the export does not exist for them.

    def _export_site(person: dict[str, Any], site: str | None) -> str | JSONResponse:
        """The person's site, or the one refusal every door gives a session that belongs to
        another site (#1886): 403 ``site``. A log they may not read at their own site is 404."""
        try:
            return _site_for(person, site)
        except PermissionError as exc:
            return refuse(403, str(exc), "site")

    @router.post(subpath + "/{logbook}/exports", tags=["attest"])
    async def create_export(request: Request, logbook: str, site: str | None = None):
        """Create an evidence package: the body names ``formats`` (``jsonl``, ``text``, ``csv``),
        ``forms`` (declared ``[[export]]`` ids) and the filters (W3's, plus
        ``include_supplements``). Returns the export's metadata, with its id."""
        from . import exports

        body = await body_of(request)
        got = admit(request, "attest.http.export_create", site or body.get("site"), logbook,
                    resolve=lambda s: (logbook, ()) if filters.RecordFilters().apply(logbook, s, limit=1) else None)  # fmt: skip
        if isinstance(got, JSONResponse):
            # Not this person's site, or a log with no chain here: nothing to export, as far as
            # they can tell.
            return got
        person, the_site = got
        params = {k: v for k, v in body.items() if k not in ("formats", "forms", "site")}
        try:
            f = exports.parse_filter(params, logbook=logbook)
            row, pkg = exports.create(
                the_site, logbook, f, formats=body.get("formats") or [],
                templates=body.get("forms") or [], requested_by=person["handle"],
            )  # fmt: skip
        except exports.ExportRefused as exc:
            return refuse(400, str(exc), "export")
        except AttestRefused as exc:
            return refuse(400, str(exc), "export")
        _read(person, "export", the_site, logbook, count=pkg.selected,
              params={"logbook": logbook, "export_id": row["export_id"]})  # fmt: skip
        return {**row, "head": pkg.manifest["head"], "counts": pkg.manifest["counts"],
                "files": sorted(pkg.manifest["files"])}  # fmt: skip

    @router.post(subpath + "/{logbook}/exports/preview", tags=["attest"])
    async def preview_export(request: Request, logbook: str, site: str | None = None):
        """How many entries an export of this selection would hold, before it is made (Axiom
        #1970): the body is ``POST /{logbook}/exports``'s (its formats and forms are ignored).
        Returns ``selected``, ``total`` and ``supplements``; writes nothing; refuses as that route
        does."""
        from . import exports

        body = await body_of(request)
        got = admit(request, "attest.http.export_preview", site or body.get("site"), logbook,
                    resolve=lambda s: (logbook, ()) if filters.RecordFilters().apply(logbook, s, limit=1) else None)  # fmt: skip
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        params = {k: v for k, v in body.items() if k not in ("formats", "forms", "site")}
        try:
            out = exports.counted(the_site, logbook, exports.parse_filter(params, logbook=logbook))
        except (exports.ExportRefused, AttestRefused) as exc:
            return refuse(400, str(exc), "export")
        _read(person, "export", the_site, logbook, count=out["selected"] + out["supplements"],
              params={"logbook": logbook, "preview": True})  # fmt: skip
        return out

    @router.get(subpath + "/{logbook}/exports/stream", tags=["attest"])
    async def stream_export(request: Request, logbook: str, site: str | None = None,
                            format: str = "jsonl"):  # noqa: A002 - the query parameter's name
        """One view of a selection (``format``: ``jsonl``, ``text`` or ``csv``) streamed as the chain
        is read (#2182): the same bytes as that view in a package, with no package stored. The
        filters are ``POST /{logbook}/exports``'s, as query parameters. Recorded as one read."""
        from . import exports

        got = admit(request, "attest.http.export_stream", site, logbook,
                    resolve=lambda s: (logbook, ()) if filters.RecordFilters().apply(logbook, s, limit=1) else None)  # fmt: skip
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        params: dict[str, Any] = {}
        for k, v in request.query_params.multi_items():
            if k not in ("site", "format"):
                params.setdefault(k, []).append(v)
        params = {k: v[0] if len(v) == 1 else v for k, v in params.items()}
        try:
            f = exports.parse_filter(params, logbook=logbook)
            chunks = exports.stream_view(the_site, logbook, f, fmt=format)
        except (exports.ExportRefused, AttestRefused) as exc:
            return refuse(400, str(exc), "filter" if getattr(exc, "code", None) == "filter" else "export")
        _read(person, "export", the_site, logbook,
              params={"logbook": logbook, "stream": True, "format": format})  # fmt: skip
        ext = {"jsonl": "jsonl", "text": "txt", "csv": "csv"}[format]
        return StreamingResponse(chunks, media_type=exports.MEDIA_TYPES[format],
                                 headers={"Content-Disposition": f'attachment; filename="{logbook}-records.{ext}"'})  # fmt: skip

    @router.get(subpath + "/{logbook}/exports", tags=["attest"])
    async def list_exports(request: Request, logbook: str, site: str | None = None, limit: int = 50):
        """The exports of a log at the person's site, newest first."""
        from . import exports

        got = admit(request, "attest.http.export_list", site, logbook)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        listed = exports.listed(the_site, logbook, limit=limit)
        _read(person, "export", the_site, logbook, count=len(listed), params={"logbook": logbook, "list": True})
        return {"site_id": the_site, "logbook": logbook, "exports": listed}

    @router.get(subpath + "/{logbook}/forms/{form}/blank", tags=["attest"])
    async def blank_form(request: Request, logbook: str, form: str, site: str | None = None,
                         format: str = "text"):  # noqa: A002 - the query parameter's name
        """A declared form printed blank, with page numbers, for a backup binder (#1805)."""
        from . import exports

        got = admit_narrowed(request, "attest.http.form_blank", site, logbook)  # LD-1 (#2243)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        try:
            book = registry.get(logbook)
            name = exports.template_filename(the_site, book, form)
            if format == "pdf":
                pdf = exports.render_blank_pdf(the_site, book, form)
                _read(person, "form", the_site, logbook, params={"logbook": logbook, "form": form})
                stem = name.rsplit(".", 1)[0]
                return Response(pdf, media_type="application/pdf",
                                headers={"Content-Disposition": f'inline; filename="{stem}.pdf"'})  # fmt: skip
            text = exports.render_blank(the_site, book, form)
        except (exports.ExportRefused, LogbookError) as exc:
            return refuse(404, str(exc), "not_found")
        _read(person, "form", the_site, logbook, params={"logbook": logbook, "form": form})
        return Response(text, media_type="text/plain; charset=utf-8",
                        headers={"Content-Disposition": f'inline; filename="{name}"'})  # fmt: skip

    @router.get(subpath + "/exports/{export_id}", tags=["attest"])
    async def export_meta(request: Request, export_id: str, site: str | None = None):
        from . import exports

        found: dict[str, Any] = {}

        def the_export(the_site: str):
            found["row"] = exports.get(export_id, site=the_site)
            return (found["row"]["logbook"], (export_id,)) if found["row"] else None

        got = admit(request, "attest.http.export_meta", site, resolve=the_export)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        row = found["row"]
        _read(person, "export", the_site, row["logbook"], params={"export_id": export_id})
        return row

    @router.get(subpath + "/exports/{export_id}/download", tags=["attest"])
    async def export_download(request: Request, export_id: str, site: str | None = None):
        from . import exports

        found: dict[str, Any] = {}

        def the_export(the_site: str):
            found["row"] = exports.get(export_id, site=the_site)
            return (found["row"]["logbook"], (export_id,)) if found["row"] else None

        got = admit(request, "attest.http.export_download", site, resolve=the_export)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        row = found["row"]
        # Streamed from storage a chunk at a time (#2182): never the whole package in memory.
        data = exports.download_chunks(export_id, site=the_site)
        if data is None:
            return refuse(404, f"no export {export_id}", "not_found")
        _read(person, "export", the_site, row["logbook"],
              params={"logbook": row["logbook"], "export_id": export_id, "download": True})  # fmt: skip
        name = f"evidence-{row['logbook']}-{export_id[:8]}.zip"
        return StreamingResponse(data, media_type="application/zip",
                                 headers={"Content-Disposition": f'attachment; filename="{name}"'})  # fmt: skip

    # -- the live stream (ADR-147) ---------------------------------------------------

    @router.get(subpath + "/{logbook}/stream", tags=["attest"])
    async def stream(request: Request, logbook: str, site: str | None = None):
        got = admit(request, "attest.http.stream", site, logbook)
        if isinstance(got, JSONResponse):
            return got
        person, the_site = got
        last = request.headers.get("last-event-id") or request.query_params.get("last_event_id")
        try:
            after = int(last) if last else None
        except ValueError:
            after = None
        once = request.query_params.get("once") in ("1", "true")
        # Opening the stream is one read, recorded once; the events it carries are not.
        _read(person, "stream", the_site, logbook, params={"logbook": logbook, "after": after})

        async def events():
            loop = asyncio.get_running_loop()
            queue: asyncio.Queue = asyncio.Queue()
            from axiom.infra.bus import get_default_eventbus

            bus = get_default_eventbus()

            def on_event(subject: str, payload: dict[str, Any]) -> None:
                if payload.get("site_id") == the_site:
                    kind = subject.rsplit(".", 1)[-1]
                    loop.call_soon_threadsafe(queue.put_nowait, (kind, payload))

            # One token after the logbook: `signed`, `obligation_warn|missed|met`,
            # `crosscheck_disagrees` and `predicate_<state>` (#1816).
            sub = bus.subscribe(f"attest.{logbook}.*", on_event, source="attest.stream")
            try:
                sent = after or 0
                yield _sse(None, "ready", {"logbook": logbook, "site_id": the_site, "after": after})
                if after is not None:
                    for rec in service.records(the_site, logbook, from_seq=after + 1):
                        sent = rec["seq"]
                        yield _sse(rec["seq"], "signed", _brief(rec))
                if once:
                    return
                last_beat = time.monotonic()
                while True:
                    if await request.is_disconnected():
                        return
                    try:
                        kind, payload = await asyncio.wait_for(
                            queue.get(), timeout=min(1.0, HEARTBEAT_SECONDS)
                        )
                    except TimeoutError:
                        if time.monotonic() - last_beat >= HEARTBEAT_SECONDS:
                            last_beat = time.monotonic()
                            # Two frames, one beat. The comment keeps proxies from closing an
                            # idle connection; the named event is what a browser can see, so
                            # the Log page can tell a silent link from a quiet chain. No id:
                            # a heartbeat never moves the resume point.
                            yield ": heartbeat\n\n"
                            yield _sse(None, "heartbeat", {"at": datetime.now(UTC).isoformat()})
                        continue
                    fact = stream_event(kind)
                    if fact is not None:
                        # Not a record: no id, so it never moves the resume point.
                        yield _sse(None, fact, payload)
                        continue
                    if kind != "signed" or payload["seq"] <= sent:
                        continue  # already replayed from the store
                    sent = payload["seq"]
                    yield _sse(payload["seq"], "signed", payload)
            finally:
                bus.unsubscribe(sub)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )


#: Bus subjects after the logbook that are facts beside the records, and the event each is on the
#: live stream: never a record, so never an id.
_FACT_EVENTS = (("obligation_", "obligation"), ("crosscheck_", "crosscheck"), ("predicate_", "predicate"))


def stream_event(kind: str) -> str | None:
    """The live stream's event for a bus subject's last token, when it is a fact (#1816)."""
    for prefix, event in _FACT_EVENTS:
        if kind.startswith(prefix):
            return event
    return None


def _code_of(resp) -> str | None:
    try:
        return json.loads(bytes(resp.body)).get("code")
    except (ValueError, AttributeError):
        return None


def _cursor(value: str | None) -> tuple[datetime, int] | None:
    """``<occurred_at>~<seq>`` to the keyset a page sorted by time reads (#1804)."""
    if not value:
        return None
    when, sep, seq = value.rpartition("~")
    try:
        if not sep:
            raise ValueError
        return datetime.fromisoformat(when.replace("Z", "+00:00")), int(seq)
    except ValueError:
        raise ValueError(f"cursor {value!r} is <occurred_at>~<seq>") from None


def _signatory(person: dict[str, Any], roles) -> Signatory:
    from axiom.infra.principal import PrincipalContext

    return Signatory(
        principal=PrincipalContext(
            handle=person["handle"], posture=person["posture"], assured=True, idp=person["idp"]
        ),
        roles=tuple(roles),
        display=person["display"],
    )


def _state_dir():
    from axiom.infra.paths import get_user_state_dir

    return get_user_state_dir()


__all__ = ["HEARTBEAT_SECONDS", "PROPOSE_SCOPE", "register_routes"]
