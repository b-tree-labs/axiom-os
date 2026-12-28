# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The chat extension's slice of ``/api/v1`` — conversation CRUD (C2 ②).

Contributed through the webapp api-surface registry (manifest ``kind = "api"``,
``subpath = "/chat"``), so a client talks to one surface with one auth posture
and ``webapp`` never imports chat. Conversations live in the shared,
site/tenant-scoped ``DatabaseSessionStore``; message streaming is the SSE
sibling (``chat_stream``, C2 ③).

Scope: reads and writes are bounded by :mod:`axiom.infra.site_scope` — a site
this request may not see is 404, never 403 (see that module). appkit's
``account_id`` is the tenant axis; it maps to ``tenant_id`` here at the boundary.
Ownership (the acting principal) narrows within a scope; full principal-grant
enforcement rides the authz seam, and ``site_scope`` is the bound until it lands.
"""

import logging
from typing import Any

# NOTE: no `from __future__ import annotations` here on purpose. FastAPI resolves
# each handler's parameter annotations to decide body-vs-query; stringized
# annotations for the locally-defined Request/Pydantic models resolve to nothing
# and every body silently becomes a query param (422). Real annotation objects
# (evaluated at def time) are what FastAPI needs.

#: Seconds of silence after which the stream sends a keepalive comment.
KEEPALIVE_S = 8.0

#: Test seam: production reads/writes through ``session_for("chat")``; a router
#: test injects a SQLite engine so the surface is exercised without Postgres.
_TEST_ENGINE: Any | None = None


def set_test_engine(engine: Any | None) -> None:
    global _TEST_ENGINE
    _TEST_ENGINE = engine


def _store():
    # Honest backend selection: injected engine (tests) > configured database >
    # zero-config local SQLite. See conversation_store.resolve_conversation_store.
    from axiom.infra.orchestrator.conversation_store import resolve_conversation_store

    return resolve_conversation_store(_TEST_ENGINE)


def _subjects():
    """The conversation subject logs (``chat_subjects``), on the same engine as the conversations."""
    from .subject_log import SubjectStore

    return SubjectStore(engine=_TEST_ENGINE)


def _load_subjects(conversation_id: str):
    """A conversation's subject log; an empty one when it cannot be read (the turn still runs)."""
    from .subject_log import SubjectLog

    try:
        return _subjects().load(conversation_id)
    except Exception as exc:  # noqa: BLE001 - a turn without its log resolves from the screen alone
        log.warning("chat: subject log unavailable: %s", type(exc).__name__)
        return SubjectLog()


#: The one gateway this process's web turns share (routing plan P1.1), built on first use, with the
#: modification time of the providers file it was built from: an edited file is read on the next turn,
#: as it was when every turn built its own gateway.
_PROCESS_GATEWAY: dict[str, Any] = {}
_PROCESS_GATEWAY_LOCK = __import__("threading").Lock()


def _providers_file_stamp() -> float | None:
    try:
        from axiom.llm.gateway import default_providers_dir

        directory = default_providers_dir()
        for name in ("llm-providers.toml", "models.toml"):
            path = directory / name
            if path.exists():
                return path.stat().st_mtime
    except Exception:  # noqa: BLE001 - an unreadable stamp keeps the gateway it has
        return None
    return None


def _process_gateway():
    """This process's web gateway: one for every turn, its per-turn state held by ``Gateway.turn``.

    A gateway per turn re-read the providers file, probed for a local server and asked a bound node
    which model it serves on every message. Sharing one is safe only because the selection state
    (overrides, ``last_selected``, ``last_failure``) is per turn; the runner opens that turn.
    """
    from axiom.llm.gateway import Gateway

    stamp = _providers_file_stamp()
    with _PROCESS_GATEWAY_LOCK:
        held = _PROCESS_GATEWAY.get("gateway")
        if held is not None and _PROCESS_GATEWAY.get("stamp") == stamp:
            return held
        gateway = Gateway()
        # ADR-207: the browser's chat answers with the model the terminal would, the bound node's
        # when this install is bound (the same resolution ``--ask`` makes). Only the bound default: a
        # node serving its own chat keeps the providers it was configured with.
        from axiom.extensions.builtins.chat.bound_model import apply_bound_model

        apply_bound_model(gateway)
        _PROCESS_GATEWAY.update(gateway=gateway, stamp=stamp)
        return gateway


def _reset_process_gateway() -> None:
    """Test seam: forget the process gateway, so the next turn builds one."""
    with _PROCESS_GATEWAY_LOCK:
        _PROCESS_GATEWAY.clear()


def _default_turn_runner(session, user_input: str, render, *, tenant_id: str | None = None) -> str:
    """Run one turn of the real agent, streaming through ``render``.

    Uses HeadlessChat — the serving surface's own construction — so this request
    gets a properly-guarded scope (no operator-local prompts, no transcript
    indexing, shared corpora, a turn deadline) that turn() will accept. The SSE
    render is set on the agent so text AND tool/action/approval events all flow
    onto the wire; turn() appends the user + assistant (+ tool) messages to the
    scope's session, which is the same object the caller persists.
    """
    import os

    from axiom.extensions.builtins.chat import headless as _headless

    # A browser-held turn gets a seconds-scale bound (HeadlessChat refuses
    # to default this — the surface owns it). Env-tunable for slow local
    # models; the SSE stream carries an in-band error if it trips.
    from .turn_timings import step

    deadline = float(os.environ.get("AXIOM_CHAT_TURN_DEADLINE", "120"))
    with step("gateway"):
        gateway = _process_gateway()
    # One gateway per process, one turn per request: an override, the reply's stamp and a failure
    # sentence stay with this request (routing plan P1.1).
    with gateway.turn(surface="app"):
        with step("setup"):
            headless = _headless.HeadlessChat(gateway=gateway, turn_deadline=deadline)
            headless.agent.set_render_provider(render)
            scope = headless.new_scope(session=session, tenant_id=tenant_id)
            # The person's screen, for this turn's prompt only (dual drive). Read from the request's
            # context rather than passed, so a runner swapped in through ``set_turn_runner`` keeps
            # its signature; it never reaches the session's messages.
            from axiom.extensions.builtins.chat.view_drive import REQUEST_VIEW, parse_view_context

            scope.view_context = parse_view_context(REQUEST_VIEW.get())
            # The conversation's subject log, loaded by the route for this turn and saved after it.
            from axiom.extensions.builtins.chat.subject_log import REQUEST_LOG

            scope.subject_log = REQUEST_LOG.get()
        return headless.turn(user_input, scope=scope)


#: Test seam: a fake runner drives ``render`` with canned frames + appends to the
#: session, so the endpoint is exercised without a live LLM gateway.
_turn_runner = _default_turn_runner


def set_turn_runner(runner) -> None:
    global _turn_runner
    _turn_runner = runner


def reset_turn_runner() -> None:
    global _turn_runner
    _turn_runner = _default_turn_runner


log = logging.getLogger(__name__)

_ADOPTED: set[tuple[str, str]] = set()


def _principal(request) -> str:
    """The acting principal: the ADR-020 handle of the browser gate session.

    The handle the authz layer verified wins; otherwise it is derived from the
    session cookie exactly as the authz layer derives it. Never the raw ``sub``:
    an email is not a handle, and the tool authority denies a call it cannot
    parse. Conversations filed under the raw ``sub`` by earlier releases are
    re-owned to the handle the first time that person is seen.

    Empty means "no ownership narrowing" (the store treats it as the CLI does),
    which is safe because ``site_scope`` still bounds every read by site.
    """
    state = getattr(request, "state", None)
    verified = getattr(state, "principal", "") if state is not None else ""
    verified = verified if isinstance(verified, str) and verified.startswith("@") else ""
    try:
        from axiom.webauth import session_from_cookies

        claims = session_from_cookies(dict(request.cookies)) or {}
    except Exception:  # noqa: BLE001 - auth is best-effort here; scope is the bound
        return verified
    sub = str(claims.get("sub") or "")
    if not sub:
        return verified
    from axiom.extensions.builtins.http.authz_hook import session_handle

    handle = verified or session_handle(sub)
    _adopt_legacy_owner(sub, handle)
    return handle


def _verified(request) -> str:
    """The handle the authz seam verified for this request, or "" when no seam ran.

    The seam binds ``request.state.principal`` as a principal object (or, in some mounts, its
    handle); either way its handle is what the Library files a table under and what gold keys a
    filed table's site by (#2685). The turn's reads act as it. ``_principal`` stays the key the
    conversation is stored under, so nobody's history moves.
    """
    state = getattr(request, "state", None)
    verified = getattr(state, "principal", None) if state is not None else None
    if verified is not None and not isinstance(verified, str):
        verified = getattr(verified, "handle", None)
    verified = str(verified or "")
    return verified if verified.startswith("@") else ""


def _adopt_legacy_owner(sub: str, handle: str) -> None:
    """Move conversations owned by the bare ``sub`` to ``handle``, once per process."""
    if (sub, handle) in _ADOPTED:
        return
    try:
        moved = _store().reown(sub, handle)
        if moved:
            log.info("chat: re-owned %d conversation(s) to the session handle", moved)
        _ADOPTED.add((sub, handle))
    except Exception as exc:  # noqa: BLE001 - history follows on the next request
        log.warning("chat: could not re-own conversations to the session handle: %s", exc)


def _conv(meta: dict) -> dict:
    """Store metadata → the appkit Conversation shape (tenant_id → account_id)."""
    return {
        "id": meta["id"],
        "title": meta["title"],
        "starred": meta["starred"],
        "archived": meta["archived"],
        "created_at": meta["created_at"],
        "updated_at": meta["updated_at"],
        "site_id": meta["site_id"],
        "account_id": meta["tenant_id"],
    }


#: What a resume needs to put the screen back: where the person was and what was open. Not the
#: prompt's description of it (``summary``, ``stable``, ``title``) and not what the page offered
#: (``actions``, ``flags``, ``binding``): the page declares those again when it opens.
RESUME_VIEW_KEYS = (
    "schema",
    "app",
    "route",
    "screen",
    "site",
    "focus",
    "groups",
    "selection",
    "views",
    "truncated",
)


def remember_view(session, view_context) -> None:
    """Keep where the turn was asked from on the session, so a resume restores it (MVP-05-A2).

    Session-level state (``Session.context``, the payload column), never a message: the
    transcript stays what the person said, and the prompt still reads the full view per
    request. Only the restore keys are kept (:data:`RESUME_VIEW_KEYS`), only the newest, and a
    turn that sent none leaves the last one standing.
    """
    from .view_drive import parse_view_context

    view = parse_view_context(view_context)
    if view is None:
        return
    keep = {k: view[k] for k in RESUME_VIEW_KEYS if k in view}
    session.context = {**(session.context or {}), "view_context": keep}


def _history(params: dict) -> dict:
    import logging

    from fastapi import HTTPException

    from axiom.infra.paths import get_user_state_dir
    from axiom.infra.skill_dispatch import WEB_SURFACE, invoke_capability
    from axiom.infra.skills import SkillContext, SkillRegistry

    from .skills.history import NAME, SPEC

    registry = SkillRegistry()
    registry.register_skill(SPEC, mutating=False)
    ctx = SkillContext(
        registry=registry, state_dir=get_user_state_dir(), logger=logging.getLogger("axi.chat")
    )
    result = invoke_capability(registry, NAME, params, ctx, surface=WEB_SURFACE)
    if not result.ok:
        raise HTTPException(401, "; ".join(result.errors))
    return result.value


def register_routes(router: Any, *, subpath: str = "/chat") -> None:
    """Attach the chat conversation endpoints under ``/api/v1<subpath>``."""
    import asyncio
    import contextvars
    import json

    from fastapi import HTTPException, Query, Request, Response
    from fastapi.responses import StreamingResponse
    from pydantic import BaseModel

    from axiom.infra import site_scope
    from axiom.infra.orchestrator import conversation_site

    class CreateBody(BaseModel):
        account_id: str | None = None
        title: str | None = None

    class UpdateBody(BaseModel):
        title: str | None = None
        starred: bool | None = None
        account_id: str | None = None
        #: False restores a soft-deleted (archived) conversation.
        archived: bool | None = None

    class SendBody(BaseModel):
        content: str = ""
        view_context: Any | None = None
        document_ids: list[str] | None = None
        compose_session_id: str | None = None
        #: Make this subject current before the turn (the chip, or a clarifying choice).
        subject_id: str | None = None
        #: Clear the current subject before the turn.
        clear_subject: bool = False

    class SubjectBody(BaseModel):
        id: str

    class GuestBody(BaseModel):
        message: str = ""
        region: str | None = None
        conversation_id: str | None = None
        account_id: str | None = None

    class FeedbackBody(BaseModel):
        message_id: str
        rating: str = ""
        comment: str | None = None

    def _sse(frame: dict) -> str:
        return f"data: {json.dumps(frame)}\n\n"

    def _stream_turn(
        session, content, conversation_id, store, *, persist, actor, tenant_id=None,
        view_context=None, subject_id=None, clear_subject=False,
    ):
        """Drive one turn in a worker thread, streaming its frames as SSE.

        The turn is CPU/IO-heavy and blocking, so it runs in the executor; the
        SseRenderProvider emits frames from that thread onto an asyncio.Queue via
        call_soon_threadsafe, and the generator drains them. conversation_id is
        sent first so the client can adopt/keep the thread; an exception becomes
        a single error frame rather than a mid-stream 500; the turn is persisted
        (append-only) on success when `persist`.

        The turn acts for ``actor``, the request's signed-in principal ("" or None
        for nobody), for its whole duration and in every thread it hands work to,
        and never for the node's process identity (#2676). The worker runs in a copy
        of the request's context, so the caller's site bindings travel with it."""
        from .providers.sse_render import SseRenderProvider

        loop = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue()
        done = object()

        def emit(frame):
            loop.call_soon_threadsafe(q.put_nowait, frame)

        def work():
            from axiom.governance.simple import acting_for

            from . import turn_timings
            from .subject_log import REQUEST_LOG, SubjectLog
            from .view_drive import REQUEST_VIEW

            # Set in the worker thread, where the turn runs, inside its own copy of the context.
            REQUEST_VIEW.set(view_context)
            subjects = _load_subjects(conversation_id) if persist else SubjectLog()
            if clear_subject:
                subjects.clear_current()
            if subject_id:
                subjects.set_current(subject_id, pinned=True)
            REQUEST_LOG.set(subjects)
            try:
                # The route owns the turn's timings (ST-3), so setup before the agent and the
                # save after it are counted; the agent's own turn joins. One line per turn.
                with turn_timings.turn(session) as timings:
                    with acting_for(actor):
                        _turn_runner(session, content, SseRenderProvider(emit), tenant_id=tenant_id)
                    if persist:
                        remember_view(session, view_context)
                        # The saved record carries the steps so far; the log line has them all.
                        turn_timings.note(session, timings)
                        with turn_timings.step("persist"):
                            store.save(session)
                            try:
                                _subjects().save(conversation_id, subjects)
                            except Exception as exc:  # noqa: BLE001 - the answer is saved; its log follows next turn
                                log.warning("chat: subject log not saved: %s", type(exc).__name__)
            except Exception as exc:  # noqa: BLE001 - surfaced as an error frame
                emit({"error": str(exc)})
            finally:
                loop.call_soon_threadsafe(q.put_nowait, done)

        async def gen():
            yield _sse({"conversation_id": conversation_id})
            # An executor does not carry context: run the turn in a copy of the request's.
            fut = loop.run_in_executor(None, contextvars.copy_context().run, work)
            while True:
                # A node's model answers in one block after its own tool
                # rounds, so a turn can be silent for longer than a browser's
                # idle timeout. A comment line every few seconds says the turn
                # is alive without being a frame anybody renders.
                try:
                    frame = await asyncio.wait_for(q.get(), KEEPALIVE_S)
                except TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if frame is done:
                    break
                yield _sse(frame)
            await fut

        # Unbuffered and uncached, so a reverse proxy passes each frame and
        # keepalive on as it is sent, with no per-site configuration (#1710).
        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    def _require_visible(request, conversation_id: str, stored, scope) -> None:
        """404 unless the conversation exists and ``scope`` may see it.

        ``stored`` is the conversation's stored site, or ``None`` when there is no such
        conversation for this reader. Uniform 404 for both, so a hidden conversation is never
        disclosed (site_scope's 404-not-403 rule). A refusal by site scope is logged, because
        the browser shows a 404 as a connection problem and nobody else sees it.
        """
        if stored is None:
            raise HTTPException(404, "conversation not found")
        reason = conversation_site.refusal(stored, scope)
        if reason is not None:
            route = request.scope.get("route")
            log.warning(
                "chat: refused by site scope: route=%s %s reason=%s conversation=%s "
                "conversation_site=%s own_site=%s scope=%s principal=%s",
                request.method,
                getattr(route, "path", request.url.path).removeprefix("/api/v1" + subpath),
                reason, conversation_id, stored or "(none)",
                conversation_site.own_site() or "(none)", scope.describe(),
                _principal(request) or "(none)",
            )
            raise HTTPException(404, "conversation not found")

    def _stored_site(meta: dict | None):
        return None if meta is None else (meta.get("site_id") or "")

    @router.get(subpath + "/conversations", tags=["chat"])
    def list_conversations(
        request: Request,
        account_id: str | None = Query(None),
        search: str | None = Query(None),
        archived: str | None = Query(None, pattern="^(only|include)$"),
    ) -> dict:
        # `archived=only` is the Settings archive (what a soft delete put
        # away, to restore); `include` lists both. Default: active only.
        scope = site_scope.resolve()
        metas = _store().list_meta(
            site_id=conversation_site.stored_sites(scope),
            tenant_id=account_id,
            principal=_principal(request),
            search=search,
            include_archived=archived == "include",
            archived_only=archived == "only",
        )
        convs = [_conv(m) for m in metas if conversation_site.visible(m["site_id"], scope)]
        return {"conversations": convs}

    @router.post(subpath + "/conversations", tags=["chat"], status_code=201)
    def create_conversation(request: Request, body: CreateBody) -> dict:
        scope = site_scope.resolve()
        store = _store()
        # An isolated variant's conversation belongs to its tenant, as its turns
        # already do (HeadlessChat.new_scope), so its History lists it (MVP-05-A1).
        from axiom.infra.variants import variant_tenant

        session = store.create(
            site_id=conversation_site.site_for_new(scope),
            tenant_id=variant_tenant() or body.account_id or "",
            principal_id=_principal(request),
        )
        # A title chosen up front is a person's name for it and is kept. The
        # client's placeholder ("New Chat") is not a choice: renaming to it
        # would lock every new chat under the placeholder forever.
        from axiom.infra.orchestrator.titling import DEFAULT_TITLE

        if body.title and body.title.strip() and body.title.strip() != DEFAULT_TITLE:
            store.rename(session.session_id, body.title)
        meta = store.conversation(session.session_id, _principal(request))
        return _conv(meta) if meta else {"id": session.session_id}

    @router.get(subpath + "/conversations/{conversation_id}", tags=["chat"])
    def get_conversation(
        request: Request,
        conversation_id: str,
        message_limit: int | None = Query(None),
        messages_before: str | None = Query(None),
    ) -> dict:
        scope = site_scope.resolve()
        detail = _store().get_detail(
            conversation_id,
            principal=_principal(request),
            message_limit=message_limit,
            messages_before=messages_before,
        )
        _require_visible(request, conversation_id,
                         _stored_site(detail["conversation"] if detail else None), scope)
        detail["conversation"] = _conv(detail["conversation"])
        current = _load_subjects(conversation_id).current()
        detail["subject"] = current.chip() if current is not None else None
        return detail

    def _subject_payload(conversation_id: str) -> dict:
        subjects = _load_subjects(conversation_id)
        current = subjects.current()
        return {"subject": current.chip() if current is not None else None,
                "subjects": [s.chip() for s in subjects.entries]}

    @router.get(subpath + "/conversations/{conversation_id}/subject", tags=["chat"])
    def get_subject(request: Request, conversation_id: str) -> dict:
        """The conversation's current subject (the chip) and its subject log, oldest first."""
        _require_visible(request, conversation_id,
                         _stored_site(_store().conversation(conversation_id, _principal(request))),
                         site_scope.resolve())
        return _subject_payload(conversation_id)

    @router.put(subpath + "/conversations/{conversation_id}/subject", tags=["chat"])
    def set_subject(request: Request, conversation_id: str, body: SubjectBody) -> dict:
        """Make one of the log's subjects current: the person chose it (a chip, a clarifying choice)."""
        _require_visible(request, conversation_id,
                         _stored_site(_store().conversation(conversation_id, _principal(request))),
                         site_scope.resolve())
        subjects = _load_subjects(conversation_id)
        if subjects.set_current(body.id, pinned=True) is None:
            raise HTTPException(404, "subject not found")
        _subjects().save(conversation_id, subjects)
        return _subject_payload(conversation_id)

    @router.delete(subpath + "/conversations/{conversation_id}/subject", tags=["chat"], status_code=204)
    def clear_current_subject(request: Request, conversation_id: str):
        """Clear the current subject; the log stays. The next turn resolves from the screen and the log."""
        _require_visible(request, conversation_id,
                         _stored_site(_store().conversation(conversation_id, _principal(request))),
                         site_scope.resolve())
        subjects = _load_subjects(conversation_id)
        subjects.clear_current()
        _subjects().save(conversation_id, subjects)
        return Response(status_code=204)

    @router.get(subpath + "/history", tags=["chat"])
    def history(
        request: Request,
        q: str = Query("", max_length=200),
        limit: int = Query(50, ge=1, le=200),
        archived: bool = Query(False),
    ) -> dict:
        # The History page: the ``chat.history`` skill through the dispatch
        # chokepoint, the same list the CLI and the MCP tool return.
        return _history(
            {
                "q": q,
                "limit": limit,
                "include_archived": archived,
                "_principal": _principal(request),
            }
        )

    @router.patch(subpath + "/conversations/{conversation_id}", tags=["chat"])
    def update_conversation(request: Request, conversation_id: str, body: UpdateBody) -> dict:
        scope = site_scope.resolve()
        principal = _principal(request)
        store = _store()
        _require_visible(request, conversation_id,
                         _stored_site(store.conversation(conversation_id, principal)), scope)
        if body.title is not None:
            store.rename(conversation_id, body.title)
        if body.starred is not None:
            store.set_starred(conversation_id, body.starred)
        if body.account_id is not None:
            store.set_scope(conversation_id, tenant_id=body.account_id)
        if body.archived is not None:
            # `archived: false` is RESTORE — the way back from a soft delete.
            store.set_archived(conversation_id, body.archived)
        meta = store.conversation(conversation_id, principal)
        _require_visible(request, conversation_id, _stored_site(meta), scope)
        return _conv(meta)

    @router.delete(subpath + "/conversations/{conversation_id}", tags=["chat"], status_code=204)
    def delete_conversation(request: Request, conversation_id: str):
        scope = site_scope.resolve()
        principal = _principal(request)
        store = _store()
        _require_visible(request, conversation_id,
                         _stored_site(store.conversation(conversation_id, principal)), scope)
        from axiom.governance import retention as gr

        # MVP-05-A3: a conversation is an operational record. Deleting it
        # archives it (the content stays, inside its floor, and "restore from
        # Settings" brings it back), and the deletion is recorded in the
        # tamper-evident chain first. There is no delete-forever here; one
        # would go through ``retention.check_deletion`` like the Library's.
        gr.record_deletion(
            kind="chat.conversation", subject=conversation_id, principal=principal,
            site=getattr(scope, "site", None) or None, retention_class=gr.RetentionClass.OPERATIONAL,
            forever=False,
        )
        store.archive(conversation_id)
        # The subject log is working state, not the record: it goes with the conversation.
        try:
            _subjects().delete(conversation_id)
        except Exception as exc:  # noqa: BLE001 - the archive stands; the log is content-free
            log.warning("chat: subject log not deleted: %s", type(exc).__name__)
        return Response(status_code=204)

    @router.get(subpath + "/commands", tags=["chat"])
    def chat_commands(
        request: Request,
        surface: str = Query("web"),
        view: str | None = Query(None),
        conversation_id: str | None = Query(None),  # noqa: ARG001 - conversation entities: SC-2.3
    ) -> dict:
        """The "/" menu's catalog for this reader (spec-chat-command-catalog-and-predicted-cards.md).

        503 with the reason when it cannot be built: the client then shows no menu. Never a
        cached list from another reader and never a hand-written fallback.
        """
        from .command_catalog import build_catalog

        try:
            parsed_view = json.loads(view) if view else None
        except ValueError:
            parsed_view = None
        try:
            return build_catalog(_verified(request) or _principal(request),
                                 view=parsed_view if isinstance(parsed_view, dict) else None,
                                 surface=surface or "web")
        except Exception as exc:  # noqa: BLE001 - the menu is absent, said why
            log.warning("chat: command catalog unavailable: %s", exc)
            raise HTTPException(503, f"the command catalog could not be built: {exc}") from exc

    #: A draft is never kept by a browser or a proxy, whichever verb carried it.
    _no_store = {"Cache-Control": "no-store"}

    def _too_large() -> HTTPException:
        """The refusal for a draft over the cap: its size limit, never what it held."""
        from .command_catalog import GHOST_DRAFT_MAX_CHARS

        return HTTPException(
            413, f"the draft is longer than autocomplete reads ({GHOST_DRAFT_MAX_CHARS} characters)",
            headers=_no_store)

    async def _bounded_body(request: Request) -> bytes:
        """The request's body, or a 413 once it passes ``GHOST_BODY_MAX_BYTES``: no more is read."""
        from .command_catalog import GHOST_BODY_MAX_BYTES

        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > GHOST_BODY_MAX_BYTES:
            raise _too_large()
        held = bytearray()
        async for chunk in request.stream():
            held += chunk
            if len(held) > GHOST_BODY_MAX_BYTES:
                raise _too_large()
        return bytes(held)

    def _suggestion(request: Request, prefix: str, conversation_id: str | None, view: Any) -> dict:
        """Ghost text for one draft: the one body of both verbs, so they answer and refuse alike.

        The draft is never logged and never repeated in an error: a failure names the error's
        kind, not its message, which may quote what was typed.
        """
        from .command_catalog import GHOST_DRAFT_MAX_CHARS, GHOST_LINE_MAX, ghost, ghost_tail

        if len(prefix) > GHOST_DRAFT_MAX_CHARS:
            raise _too_large()
        prefix = ghost_tail(prefix)
        follow_ups: list = []
        if conversation_id and len(prefix) <= GHOST_LINE_MAX:
            scope = site_scope.resolve()
            session = _store().load(conversation_id, principal=_principal(request))
            if session is not None and conversation_site.visible(session.site_id, scope):
                follow_ups = list((session.context or {}).get("follow_ups") or [])
        if isinstance(view, str):
            try:
                view = json.loads(view) if view else None
            except ValueError:
                view = None
        try:
            return ghost(prefix, _verified(request) or _principal(request), follow_ups=follow_ups,
                         view=view if isinstance(view, dict) else None)
        except Exception as exc:  # noqa: BLE001 - no ghost text, said why
            kind = type(exc).__name__
            log.warning("chat: suggestion unavailable: %s", kind)
            raise HTTPException(503, f"no suggestion could be made: {kind}", headers=_no_store) from None

    @router.post(subpath + "/suggest", tags=["chat"], openapi_extra={"requestBody": {
        "required": True,
        "content": {"application/json": {"schema": {
            "type": "object",
            "properties": {
                "prefix": {"type": "string", "description": "What is typed so far, or its tail.", "maxLength": 100000},
                "conversation_id": {"type": "string", "nullable": True},
                "view": {"type": "object", "nullable": True,
                         "description": "What the reader is looking at."},
            },
        }}},
    }})
    async def chat_suggest(request: Request, response: Response) -> dict:
        """Ghost text for the web composer, from the terminal's completion engine over this reader's
        catalog (``command_catalog.ghost``). An empty prefix offers the follow-up the conversation's
        last command result named; another reader's conversation offers nothing.

        The draft travels in the body, ``{prefix, conversation_id?, view?}``, so it is in no URL
        and no access log. A draft up to ``command_catalog.GHOST_DRAFT_MAX_CHARS`` is accepted: the
        node keeps its tail (``GHOST_TAIL_CHARS``) and reads no more. A longer one, or a body over
        ``GHOST_BODY_MAX_BYTES``, is a 413. The body is read by hand, so a malformed or oversized
        one is refused without repeating what it held.
        """
        raw = await _bounded_body(request)
        try:
            body = json.loads(raw)
        except ValueError:  # not JSON; what it held is not repeated
            body = None
        if not isinstance(body, dict):
            raise HTTPException(422, "the body must be a JSON object: {prefix, conversation_id?, view?}",
                                headers=_no_store)
        prefix, conversation_id = body.get("prefix"), body.get("conversation_id")
        if not isinstance(prefix, str | None) or not isinstance(conversation_id, str | None):
            raise HTTPException(422, "`prefix` and `conversation_id` must be text", headers=_no_store)
        response.headers.update(_no_store)
        # The catalog and the conversation are blocking reads: off the event loop, in this
        # request's context (the caller's site), as a plain ``def`` route runs.
        return await asyncio.to_thread(_suggestion, request, prefix or "", conversation_id, body.get("view"))

    @router.get(subpath + "/suggest", tags=["chat"], deprecated=True)
    def chat_suggest_in_the_url(
        request: Request,
        response: Response,
        prefix: str = Query(""),
        conversation_id: str | None = Query(None),
        view: str | None = Query(None),
    ) -> dict:
        """Deprecated: use ``POST``, which carries the draft in the body. A URL is written to
        access logs, browser history and referrers, and what a person is typing does not belong
        there. Kept for web apps released before the ``POST``; answers the same, takes a draft of
        length up to ``GHOST_DRAFT_MAX_CHARS`` (trimmed, never a validation error; beyond it a 413 that
        does not repeat it) and is never stored."""
        response.headers.update(_no_store)
        return _suggestion(request, prefix, conversation_id, view)

    def _run_command(session, content, conversation_id, store, *, actor):
        """A ``/name args`` message: run it here, deterministically, and send its result (SC-3.1).

        The model never sees it. The reply is the result as a ``command_result`` frame (structured,
        PRD S3) and its text rendering as a ``chunk``; both turns are kept in the conversation.
        """
        from axiom.governance.simple import acting_for

        from .command_catalog import dispatch

        def work():
            with acting_for(actor):
                result = dispatch(content, actor or "", surface="web")
            session.add_message("user", content)
            session.add_message("assistant", result.get("text") or "")
            # What an empty prompt ghosts next (``/chat/suggest``); a result with none clears it.
            session.context = {**(session.context or {}), "follow_ups": list(result.get("follow_ups") or [])}
            store.save(session)
            return result

        async def gen():
            yield _sse({"conversation_id": conversation_id})
            try:
                result = await asyncio.to_thread(work)
            except Exception as exc:  # noqa: BLE001 - surfaced as an error frame
                yield _sse({"error": str(exc)})
                return
            yield _sse({"command_result": result})
            if result.get("text"):
                yield _sse({"chunk": result["text"]})

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @router.post(subpath + "/conversations/{conversation_id}/messages", tags=["chat"])
    async def send_message(request: Request, conversation_id: str, body: SendBody):
        scope = site_scope.resolve()
        principal = _principal(request)
        store = _store()
        session = store.load(conversation_id, principal=principal)
        # Uniform 404 (missing or out of scope) — appkit self-heals by
        # opening a fresh conversation and resending.
        _require_visible(request, conversation_id,
                         None if session is None else (session.site_id or ""), scope)
        session.principal_id = principal or session.principal_id
        # Retrieval is scoped to the conversation's tenant, not to whichever
        # node served the request. An absent tenant is the single-tenant
        # install; it is never a wider read (see scope.shared_corpora_for).
        from .command_catalog import parse as _parse_command
        from .command_catalog import passes_to_turn

        # A command with its own chat handler (the registry says it changes the conversation) runs
        # in the turn below; every other ``/name`` message is the catalog's.
        if _parse_command(body.content) is not None and not passes_to_turn(body.content):
            return _run_command(session, body.content, conversation_id, store,
                                actor=_verified(request) or principal)
        meta = store.conversation(conversation_id, principal)
        tenant_id = (meta or {}).get("tenant_id") or None
        return _stream_turn(
            session,
            body.content,
            conversation_id,
            store,
            persist=True,
            # The turn's reads act as the verified handle; the conversation's key is unchanged.
            actor=_verified(request) or principal,
            tenant_id=tenant_id,
            view_context=body.view_context,
            subject_id=body.subject_id,
            clear_subject=body.clear_subject,
        )

    @router.post(subpath + "/guest/message", tags=["chat"])
    async def guest_message(request: Request, body: GuestBody):
        # Guest history stays client-side (appkit keeps it local); the server
        # streams a reply from an ephemeral session it does not persist.
        from axiom.infra.orchestrator.session import Session

        session = Session()
        cid = body.conversation_id or session.session_id
        return _stream_turn(
            session,
            body.message,
            cid,
            _store(),
            persist=False,
            actor=None,  # a guest is nobody: a controlled turn is refused, never borrowed
            tenant_id=body.account_id or None,
        )

    @router.post(subpath + "/messages/feedback", tags=["chat"], status_code=204)
    def submit_feedback(request: Request, body: FeedbackBody):
        # message_id is "<session_id>:<seq>" (as get_detail emits it).
        sid, sep, seq_s = body.message_id.rpartition(":")
        if not sep or not seq_s.isdigit():
            raise HTTPException(404, "message not found")
        scope = site_scope.resolve()
        principal = _principal(request)
        store = _store()
        # You can only rate a conversation you can see (readable + in scope).
        _require_visible(request, sid, _stored_site(store.conversation(sid, principal)), scope)
        store.record_feedback(
            sid, int(seq_s), rating=body.rating, comment=body.comment or "", principal=principal
        )
        return Response(status_code=204)


__all__ = ["register_routes", "set_test_engine", "set_turn_runner", "reset_turn_runner"]
