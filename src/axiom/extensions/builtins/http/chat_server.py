# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""HTTP API server for the Axiom chat agent.

Zero external dependencies — uses only stdlib http.server.
Exposes ChatAgent over HTTP with CORS, so any web page can embed a live agent.

Endpoints:
    POST /chat                         Send a message, get a response
    POST /v1/chat/completions          OpenAI-compatible endpoint (RAG-grounded
                                       by default; pass ``?raw=1`` or
                                       ``{"raw": true}`` to bypass the wrapper
                                       for benchmarking)
    GET  /v1/info                      Active model identifier + endpoint map
                                       (used by benchmark runners to record
                                       which model produced each completion)
    GET  /v1/models                    OpenAI-compatible model list
    GET  /health                       Health check
    GET  /context                      Available context summary
    OPTIONS /*                         CORS preflight

Usage:
    axi serve [--port 8766] [--host 127.0.0.1] [--origins "*"]

Security:
    - Optional API key via --api-key or AXIOM_API_KEY env var
    - CORS origin allowlist via --origins (default: localhost only)
    - Read-only tool execution (write tools require explicit opt-in)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import threading
import time
import traceback
from collections import OrderedDict
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse, urlsplit

# FastAPI symbols imported at module scope so the chat router's string
# annotations (PEP 563 / `from __future__ import annotations`) resolve via
# get_type_hints against the module globals — see build_chat_router below.
from fastapi import APIRouter, Query, Request  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

from axiom.infra.state import locked_append_jsonl

logger = logging.getLogger(__name__)

# Lazy-loaded to avoid import overhead at module level
# One agent per caller, not one agent per process.
#
# This surface used to memoize a single ChatAgent holding a single Session,
# and set `session.context["user_identity"]` per request on that shared
# object. Two consequences, both demonstrated in tests/chaos: every caller
# shared one conversation history — which is what goes into the next prompt —
# and two concurrent requests raced on the identity field, so a turn could run
# under the wrong person's identity.
#
# Bounded on purpose. An unbounded per-caller cache is a memory-exhaustion
# vector on a surface that accepts identities from its clients.
_agents: OrderedDict[str, object] = OrderedDict()
_agent_lock = threading.Lock()
MAX_CACHED_AGENTS = 64
_chat_log_path: Path | None = None
_chat_log_lock = threading.Lock()


def _log_chat(user: str, message: str, response: str, elapsed_ms: int):
    """Append a chat exchange to the JSONL log file."""
    if not _chat_log_path:
        return
    entry = {
        "ts": datetime.now(UTC).isoformat(),
        "user": user,
        "prompt": message,
        "response": response,
        "elapsed_ms": elapsed_ms,
    }
    with _chat_log_lock:
        locked_append_jsonl(_chat_log_path, entry)


_RAW_TRUTHY = {"1", "true", "yes", "on"}
_RAW_FALSY = {"0", "false", "no", "off", ""}


# `raw` policy lives in axiom.infra.raw_mode so every path — HTTP, in-process,
# and whatever comes next — reads one definition. The HTTP layer keeps only the
# job of turning a refusal into a 403.
from axiom.infra.raw_mode import RAW_ENV as RAW_BYPASS_ENV  # noqa: E402,F401
from axiom.infra.raw_mode import raw_allowed as raw_bypass_allowed  # noqa: E402
from axiom.infra.raw_mode import refusal_message as _raw_refusal_message  # noqa: E402


def raw_bypass_refusal() -> dict:
    """The error body for a raw request a deployment does not allow."""
    return {
        "error": {
            "message": _raw_refusal_message(),
            "type": "permission_error",
            "param": "raw",
        }
    }


def _audit_raw_turn(principal: str) -> None:
    """Record that a turn ran unwrapped, and for whom.

    "We benchmarked" should be answerable afterwards from the record rather
    than from memory.
    """
    logger.warning(
        "raw=1 answered straight from the model — no retrieval, system prompt "
        "or tools — for principal=%s",
        principal or "(unidentified)",
    )


def _parse_raw_query(path: str) -> bool | None:
    """Parse the ``raw`` query parameter from *path*.

    Returns ``True`` / ``False`` if a recognized value was present, or
    ``None`` if the parameter was absent. Recognized truthy values:
    ``1, true, yes, on`` (case-insensitive). Anything else is treated
    as ``False``.
    """
    query = urlsplit(path).query
    if not query:
        return None
    params = parse_qs(query, keep_blank_values=True)
    if "raw" not in params:
        return None
    val = (params["raw"][0] or "").strip().lower()
    if val in _RAW_TRUTHY:
        return True
    if val in _RAW_FALSY:
        return False
    return False


def _resolve_axiom_version() -> str:
    """Best-effort lookup of the installed axi-platform version.

    Falls back to ``"unknown"`` when the metadata is unavailable (some
    test environments install the package as a source layout without a
    real dist). Never raises — the ``/v1/info`` endpoint must not fail
    over a version lookup.
    """
    try:
        from importlib.metadata import version as _pkg_version

        return _pkg_version("axi-platform")
    except Exception:
        logger.debug("axi-platform version lookup failed", exc_info=True)
        return "unknown"


_rag_store = None
_rag_store_lock = threading.Lock()


def _get_rag_store():
    """Lazy-init RAG store for federation search."""
    global _rag_store
    if _rag_store is not None:
        return _rag_store
    with _rag_store_lock:
        if _rag_store is not None:
            return _rag_store
        import os

        url = os.environ.get("DATABASE_URL", "")
        if not url:
            try:
                from axiom.setup.secrets import get_secret

                pg_pass = get_secret("AXIOM_PG_PASSWORD")
                if pg_pass:
                    url = f"postgresql://axiom:{pg_pass}@localhost:5432/axiom_db"
            except Exception:
                pass
        if not url:
            raise RuntimeError("No DATABASE_URL configured")
        from axiom.rag.store import RAGStore

        store = RAGStore(url)
        store.connect()
        _rag_store = store
        return _rag_store


def open_to_anyone(api_key: str, bind: str) -> str:
    """A warning for a server that will accept any caller, or ``""``.

    An unauthenticated server on loopback is a reasonable local default. The
    same server on `0.0.0.0` answers the network, and the difference is one
    flag nobody re-reads. Returning the sentence rather than logging it lets
    the caller decide where it belongs, and lets a test assert on it.
    """
    if api_key:
        return ""
    reachable = bind not in ("127.0.0.1", "localhost", "::1")
    if reachable:
        return (
            f"SECURITY: chat is bound to {bind} with no API key — every "
            "caller on the network can use this assistant, read what it "
            "retrieves, and spend its tokens. Set AXIOM_API_KEY, or bind to "
            "127.0.0.1."
        )
    return (
        "chat has no API key set; it accepts any caller on this machine. "
        "Set AXIOM_API_KEY before binding anywhere but loopback."
    )


def openai_user_context(data, auth_header: str = ""):
    """Identity for an OpenAI-protocol client, or ``None``.

    OpenWebUI, LibreChat and the OpenAI SDKs send no ``user_context`` — that
    is our own field. But the protocol does carry identity: the standard
    ``user`` body field, and the bearer credential the caller presents.

    Without this every OpenAI-protocol client is unidentified, and since an
    unidentified caller deliberately gets no continuity, a conversation would
    lose its history between turns. Isolation must not be bought with amnesia
    on the clients that matter most for a second surface.

    The token is keyed by DIGEST, never held as the key itself — a cache key
    is not a place to keep a credential.
    """
    if isinstance(data, dict):
        user = data.get("user")
        if isinstance(user, str) and user.strip():
            return {"principal": user.strip(), "name": user.strip()}
    token = ""
    if isinstance(auth_header, str) and auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    if token:
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
        return {"principal": f"@client-{digest}", "name": "api-client"}
    return None


_backend_model_cache: dict[str, str] = {}


def backend_model_name() -> str:
    """The served model's name, without building a ChatAgent.

    `/v1/models` and `/v1/info` are polled by clients on a timer; constructing
    an agent and its Session to read one string made every poll pay for a
    conversation it then threw away.
    """
    cached = _backend_model_cache.get("name")
    if cached:
        return cached
    try:
        from axiom.infra.gateway import Gateway

        gateway = Gateway()
        name = gateway.providers[0].model if gateway.providers else ""
    except Exception:  # noqa: BLE001
        name = "unknown"
    _backend_model_cache["name"] = name
    return name


def _build_agent(principal: str = ""):
    """A fresh agent with its own Session, stamped with whose it is.

    The principal is recorded ON the session rather than only in the registry
    key, so a persisted conversation still says who it belongs to once it has
    left this process — which is what lets another surface find it.
    """
    from axiom.extensions.builtins.chat.agent import ChatAgent, set_default_scope
    from axiom.extensions.builtins.chat.scope import serving_scope
    from axiom.infra.bus import EventBus
    from axiom.infra.gateway import Gateway
    from axiom.infra.orchestrator.session import Session

    gateway = Gateway()
    gateway.surface = "openai-shim"  # the trace contract names the surface (Open WebUI reaches us here)
    agent = ChatAgent(
        gateway=gateway, bus=EventBus(), session=Session(principal_id=principal)
    )

    # This surface answers somebody other than the operator, so its turns run
    # under the SERVING posture, not the default scope where
    # `index_transcript` is True.
    #
    # That default was harmless here only because this surface never saved a
    # session file, and the indexer reads the FILE. A protection made of an
    # omission — and it stopped holding the moment this surface began
    # persisting conversations, three commits ago on this branch. Every turn
    # would then have been indexed into the corpus later turns retrieve from,
    # putting one caller's conversation in another caller's prompt.
    set_default_scope(agent, serving_scope(session=agent.session))
    logger.info(
        "ChatAgent initialized (provider: %s, model: %s)",
        gateway.active_provider.name if gateway.active_provider else "stub",
        gateway.active_provider.model if gateway.active_provider else "none",
    )
    return agent


#: Prefix for an identity the caller merely CLAIMED. Never a valid handle, so
#: a claimed key can never equal a verified one however it is spelled.
UNVERIFIED_PREFIX = "unverified:"


def claimed_identity(user_context) -> str:
    """The identity a caller says it has. Untrusted."""
    if not isinstance(user_context, dict):
        return ""
    for field in ("principal", "principal_id", "eid", "email", "upn", "id"):
        value = user_context.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return ""


def agent_key(user_context=None, verified_principal: str = "") -> str:
    """Cache key for a caller, or ``""`` when we cannot identify one.

    THE VERIFIED PRINCIPAL WINS, ALWAYS. It comes from the credential the
    authz layer checked; `user_context` comes from the request BODY, which the
    caller writes. Keying on the body alone meant any caller could ask for
    another caller's conversation by naming them — the isolation this registry
    provides would have been decoration, since the key it isolates on was
    attacker-chosen.

    A claimed identity is still useful where no credential resolves to a
    person — a single shared API key, or the legacy handler, where every
    caller presents the same token and would otherwise share one conversation.
    So it is honoured, but NAMESPACED: a claimed key carries
    :data:`UNVERIFIED_PREFIX`, which is not a valid handle, so it can never
    collide with a verified one however it is spelled. Someone claiming to be
    `@alice:example` gets their own conversation; they do not get Alice's.

    An unidentified caller gets no key and therefore no continuity: without an
    identity we cannot keep callers apart, and sharing one anonymous history
    between strangers is the failure this registry exists to prevent.
    """
    verified = (verified_principal or "").strip().lower()
    if verified:
        return verified
    claimed = claimed_identity(user_context)
    return f"{UNVERIFIED_PREFIX}{claimed}" if claimed else ""


def verified_principal_of(request) -> str:
    """The principal the authz layer resolved for *request*, or ``""``.

    Set only on a decision that ALLOWED, so reading it means reading a
    credential that was checked. Absent on the legacy handler, which has no
    per-caller credential at all — one shared API key identifies nobody.
    """
    state = getattr(request, "state", None)
    value = getattr(state, "principal", "") if state is not None else ""
    return value if isinstance(value, str) else ""


def _get_agent(user_context=None, verified_principal: str = ""):
    """The agent for this caller.

    Keyed callers get a durable agent; unidentified callers get a fresh,
    uncached one so no two of them ever share a Session.
    """
    key = agent_key(user_context, verified_principal)
    if not key:
        return _build_agent()  # anonymous: no key, no continuity, no principal

    with _agent_lock:
        existing = _agents.get(key)
        if existing is not None:
            _agents.move_to_end(key)  # LRU
            return existing

    agent = _build_agent(principal=key)

    with _agent_lock:
        # Another thread may have built one for this key while we were
        # outside the lock; keep whichever landed first so a caller never
        # loses the history it just wrote.
        winner = _agents.setdefault(key, agent)
        _agents.move_to_end(key)
        while len(_agents) > MAX_CACHED_AGENTS:
            _agents.popitem(last=False)
        return winner


def persist_session(agent) -> bool:
    """Write this caller's conversation to the session store.

    The served surface did not persist AT ALL: it built a Session in memory
    and never wrote it, so a conversation vanished on restart and was
    invisible to every other surface. "One chat, many surfaces" cannot be true
    of a conversation that only one process can see.

    Failure to save must never fail the turn — the person already has their
    answer, and losing the transcript is worse repaid by losing the reply too.
    Reported by return value and logged, not raised.
    """
    if not getattr(agent.session, "principal_id", ""):
        # An unidentified caller's conversation belongs to nobody, so nobody
        # could ever resume it — writing it would only grow the disk, and
        # unidentified traffic is exactly what an attacker controls. Same
        # rule as the agent registry: no identity means no memory.
        return False
    try:
        from axiom.infra.orchestrator.session import SessionStore

        return SessionStore().save(agent.session) is not None
    except Exception:  # noqa: BLE001
        logger.warning("could not persist session", exc_info=True)
        return False


def reset_agent(user_context=None, verified_principal: str = "") -> bool:
    """Drop one caller's agent. Returns whether there was one to drop.

    Scoped deliberately: dropping the process-wide agent let any caller wipe
    every other caller's conversation.
    """
    key = agent_key(user_context, verified_principal)
    if not key:
        return False  # unidentified callers hold no cached agent to reset
    with _agent_lock:
        return _agents.pop(key, None) is not None


def _get_context_summary() -> dict:
    """Return a summary of what institutional knowledge the agent has access to."""
    from axiom import REPO_ROOT  # pylint: disable=import-outside-toplevel
    from axiom.infra.branding import get_branding  # pylint: disable=import-outside-toplevel

    context = {
        "project": get_branding().product_name,
        "description": "Modular digital platform for facilities",
        "knowledge_sources": [],
    }

    # Check for CLAUDE.md
    claude_md = REPO_ROOT / "CLAUDE.md"
    if claude_md.exists():
        context["knowledge_sources"].append(
            {
                "type": "project_context",
                "name": "CLAUDE.md",
                "description": "Project conventions, architecture, and institutional knowledge",
            }
        )

    # Check for docs
    docs_dir = REPO_ROOT / "docs"
    if docs_dir.exists():
        doc_count = sum(1 for _ in docs_dir.rglob("*.md"))
        context["knowledge_sources"].append(
            {
                "type": "documentation",
                "name": "docs/",
                "count": doc_count,
                "description": "PRDs, tech specs, analysis, stakeholder inputs",
            }
        )

    # Check for runtime/config
    runtime_dir = REPO_ROOT / "runtime"
    if runtime_dir.exists():
        context["knowledge_sources"].append(
            {
                "type": "runtime_config",
                "name": "runtime/",
                "description": "Model configuration, facility settings",
            }
        )

    # Check sense inbox
    inbox = REPO_ROOT / "runtime" / "inbox" / "processed"
    if inbox.exists():
        processed = sum(1 for _ in inbox.rglob("*") if _.is_file())
        context["knowledge_sources"].append(
            {
                "type": "signals",
                "name": "sense inbox",
                "count": processed,
                "description": "Processed signals from GitLab, Teams, meetings",
            }
        )

    return context



def assistant_message(response_text: str, scope: Any) -> dict[str, Any]:
    """The assistant message for a completed turn, with its reasoning where this deployment shows it.

    ``reasoning_content`` is where OpenAI-compatible clients read reasoning (Open WebUI folds it into a collapsed
    section); a client that does not know the field ignores it, so the answer is the same either way. When the model
    stopped while reasoning, the answer says so instead of repeating the reasoning. Off unless the deployment sets
    ``AXIOM_SHOW_REASONING``.
    """
    from axiom.llm.reasoning import NO_ANSWER_NOTE, reasoning_shown

    message: dict[str, Any] = {"role": "assistant", "content": response_text}
    reasoning = getattr(scope, "last_reasoning", "")
    if not reasoning_shown() or not isinstance(reasoning, str) or not reasoning:
        return message
    message["reasoning_content"] = reasoning
    if getattr(scope, "last_reasoning_only", False) is True:
        message["content"] = NO_ANSWER_NOTE
    return message


def user_message_text(content: Any) -> tuple[str, str | None]:
    """The text of an OpenAI-style user message, or an error naming what this endpoint cannot accept.

    ``content`` is a string or a list of content parts. A list of text parts is joined. Any other part
    (an image, audio, a file) is refused with a 400 rather than passed on: the agent's turn takes text,
    and before this a list reached a regex in the per-prompt override parser and failed as a 500.
    """
    if isinstance(content, str):
        return content, None
    if isinstance(content, list):
        texts: list[str] = []
        other: set[str] = set()
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                texts.append(str(part.get("text", "")))
            else:
                other.add(str(part.get("type", "unknown")) if isinstance(part, dict) else type(part).__name__)
        if other:
            return "", (
                "this endpoint accepts text content only; the message has content parts of type: "
                + ", ".join(sorted(other))
            )
        return "\n".join(t for t in texts if t), None
    return "", f"message content must be a string or a list of text parts, not {type(content).__name__}"


class NeutAPIHandler(BaseHTTPRequestHandler):
    """HTTP handler for the Axiom chat API."""

    # Set by the server
    allowed_origins: list[str] = ["http://localhost:*"]
    api_key: str | None = None
    read_only: bool = True
    static_dir: str | None = None  # Path to serve static files from

    def log_message(self, format, *args):
        logger.info(format, *args)

    def _set_cors_headers(self):
        origin = self.headers.get("Origin", "")
        if self._origin_allowed(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
        elif "*" in self.allowed_origins:
            self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Max-Age", "86400")

    def _origin_allowed(self, origin: str) -> bool:
        if not origin:
            return False
        if "*" in self.allowed_origins:
            return True
        parsed = urlparse(origin)
        for allowed in self.allowed_origins:
            if "*" in allowed:
                # Simple wildcard: http://localhost:* matches any port
                pattern = allowed.replace("*", "")
                if origin.startswith(pattern) or (parsed.hostname and parsed.hostname in allowed):
                    return True
            elif origin == allowed:
                return True
        return False

    def _check_auth(self) -> bool:
        """Whether this request presented the server's API key.

        `compare_digest`, not `==`: a plain comparison returns as soon as two
        bytes differ, so the time it takes reveals how much of the token was
        right, and a token can be recovered a character at a time.

        With no key configured this returns True — the server is open. That is
        deliberate for a loopback bind, and dangerous anywhere else, so
        `open_to_anyone()` reports it and startup says so out loud rather than
        leaving it to be discovered.
        """
        if not self.api_key:
            return True
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return False
        return hmac.compare_digest(auth[7:], self.api_key)

    def _send_json(self, status: int, data: dict):
        body = json.dumps(data, indent=2).encode("utf-8")
        self.send_response(status)
        self._set_cors_headers()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._set_cors_headers()
        self.end_headers()

    def do_GET(self):
        # Strip query string for routing decisions.
        route = self.path.split("?", 1)[0]
        if route == "/health":
            self._send_json(200, {"status": "ok", "service": "neut-api"})
        elif route == "/v1/models":
            self._handle_openai_models()
        elif route == "/v1/info":
            self._handle_info()
        elif route == "/context":
            self._send_json(200, _get_context_summary())
        elif self.static_dir:
            self._serve_static()
        else:
            self._send_json(404, {"error": "Not found"})

    def _serve_static(self):
        """Serve static files from the configured directory."""
        import mimetypes
        from pathlib import Path

        # Map / to /index.html
        req_path = self.path.split("?")[0]
        if req_path == "/":
            req_path = "/index.html"

        # Resolve and prevent directory traversal
        assert self.static_dir is not None
        static_root = Path(self.static_dir).resolve()
        file_path = (static_root / req_path.lstrip("/")).resolve()
        if not str(file_path).startswith(str(static_root)):
            self._send_json(403, {"error": "Forbidden"})
            return

        if not file_path.is_file():
            self._send_json(404, {"error": "Not found"})
            return

        content_type, _ = mimetypes.guess_type(str(file_path))
        content_type = content_type or "application/octet-stream"
        body = file_path.read_bytes()

        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        # Strip query string for routing decisions; specific handlers
        # parse query params themselves (e.g. ``?raw=1``).
        route = self.path.split("?", 1)[0]

        # Federation endpoint uses its own auth (Ed25519 signatures),
        # not the server's API key — check it before the API key gate.
        if route == "/api/v1/rag/search":
            self._handle_federation_search()
            return

        if not self._check_auth():
            self._send_json(401, {"error": "Unauthorized"})
            return

        if route == "/chat":
            self._handle_chat()
        elif route == "/v1/chat/completions":
            self._handle_openai_chat()
        elif route == "/reset":
            self._handle_reset()
        else:
            self._send_json(404, {"error": "Not found"})

    def _handle_chat(self):
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length)
            data = json.loads(body)
        except (json.JSONDecodeError, ValueError):
            self._send_json(400, {"error": "Invalid JSON"})
            return

        message = data.get("message", "").strip()
        if not message:
            self._send_json(400, {"error": "Empty message"})
            return

        if len(message) > 4000:
            self._send_json(400, {"error": "Message too long (max 4000 chars)"})
            return

        # Optional user context from client (EID-based identity)
        user_context = data.get("user_context")

        try:
            agent = _get_agent(user_context)
            if user_context and isinstance(user_context, dict):
                # Safe now: this agent belongs to this caller, so the write
                # is not visible to anyone else's turn.
                agent.session.context["user_identity"] = user_context

            t0 = time.monotonic()
            response = agent.turn(message, stream=False)
            elapsed_ms = round((time.monotonic() - t0) * 1000)

            user_name = (user_context or {}).get("name", "anonymous")
            _log_chat(user_name, message, response, elapsed_ms)
            persist_session(agent)

            self._send_json(
                200,
                {
                    "response": response,
                    "elapsed_ms": elapsed_ms,
                },
            )
        except Exception as e:
            logger.error("Chat error: %s", traceback.format_exc())
            self._send_json(500, {"error": str(e)})

    def _handle_reset(self):
        """Reset THIS caller's session.

        This used to drop the process-wide agent, so any caller could wipe
        every other caller's conversation.
        """
        user_context = None
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length:
                user_context = json.loads(
                    self.rfile.read(length).decode("utf-8")
                ).get("user_context")
        except Exception:  # noqa: BLE001
            user_context = None
        reset_agent(user_context)
        self._send_json(200, {"status": "session reset"})

    def _handle_openai_chat(self):
        """OpenAI-compatible /v1/chat/completions endpoint.

        Drop-in replacement for direct LLM access. Users change only
        the base URL — same API key, same request format, same response
        format — but get RAG-grounded answers automatically.

        Migration: change ``base_url`` from Qwen's port to axi serve's port.

        Raw bypass (raw-model benchmark support): pass ``?raw=1`` in
        the query string OR ``"raw": true`` in the JSON body to skip the
        RAG / system-prompt / tool-routing wrapper and forward the user
        message straight to the model. Intended for benchmarking only —
        production traffic should NOT set the flag. If both query and body
        specify ``raw`` and disagree, the body field wins (it's the
        explicit JSON contract).
        """
        # Parse the raw flag from the query string before consuming the
        # body — query parsing is platform-independent (stdlib only).
        query_raw = _parse_raw_query(self.path)

        try:
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length)
            data = json.loads(body)
        except (json.JSONDecodeError, ValueError):
            self._send_json(
                400, {"error": {"message": "Invalid JSON", "type": "invalid_request_error"}}
            )
            return

        messages = data.get("messages", [])
        if not messages:
            self._send_json(
                400, {"error": {"message": "messages is required", "type": "invalid_request_error"}}
            )
            return

        # Body field wins over query param on disagreement.
        body_raw = data.get("raw")
        if isinstance(body_raw, bool):
            raw_mode = body_raw
        elif query_raw is not None:
            raw_mode = query_raw
        else:
            raw_mode = False

        # Refused unless the DEPLOYMENT enabled it — never because of who is
        # asking. A 403 rather than silently answering wrapped, so a benchmark
        # harness cannot mistake governed output for naked model output and
        # publish the comparison.
        if raw_mode and not raw_bypass_allowed():
            self._send_json(403, raw_bypass_refusal())
            return

        # Extract the last user message
        user_content: Any = ""
        for m in messages:
            if m.get("role") == "user":
                user_content = m.get("content", "")
            elif m.get("role") == "system":
                pass  # System messages handled by agent's built-in system prompt

        user_msg, content_error = user_message_text(user_content)
        if content_error:
            self._send_json(
                400,
                {"error": {"message": content_error, "type": "invalid_request_error"}},
            )
            return
        if not user_msg:
            self._send_json(
                400,
                {"error": {"message": "No user message found", "type": "invalid_request_error"}},
            )
            return
        from axiom.llm.reasoning import reasoning_effort_of

        effort, effort_error = reasoning_effort_of(data.get("reasoning_effort"))
        if effort_error:
            self._send_json(400, {"error": {"message": effort_error, "type": "invalid_request_error",
                                            "param": "reasoning_effort"}})
            return

        try:
            agent = _get_agent(
                openai_user_context(data, self.headers.get("Authorization", ""))
            )
            # Every request sets it: a caller's agent is cached, and must not keep the last request's effort.
            agent.scope.reasoning_effort = effort
            t0 = time.monotonic()

            # raw_mode=True bypasses RAG, system prompt, and tool routing.
            # raw_mode=False (the default) keeps the full augmented pipeline.
            response_text = agent.turn(user_msg, stream=False, raw=raw_mode)
            elapsed_ms = round((time.monotonic() - t0) * 1000)

            log_user = "openai-api-raw" if raw_mode else "openai-api"
            if raw_mode:
                _audit_raw_turn(agent.session.principal_id)
            _log_chat(log_user, user_msg, response_text, elapsed_ms)
            persist_session(agent)

            # Return OpenAI-compatible response
            import uuid

            self._send_json(
                200,
                {
                    "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": data.get("model", "axiom-rag"),
                    "choices": [
                        {
                            "index": 0,
                            "message": assistant_message(response_text, agent.scope),
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": len(user_msg.split()),
                        "completion_tokens": len(response_text.split()),
                        "total_tokens": len(user_msg.split()) + len(response_text.split()),
                    },
                },
            )
        except Exception as e:
            logger.error("OpenAI chat error: %s", traceback.format_exc())
            self._send_json(500, {"error": {"message": str(e), "type": "server_error"}})

    def _handle_info(self):
        """GET /v1/info — report the active model identifier + endpoint map.

        Used by benchmark runners to record which model
        produced each completion. Cheap (no agent spin-up): reads the
        model id straight from :mod:`axiom.setup.llamafile` and the
        package version from ``importlib.metadata`` with a soft fallback
        to ``"unknown"`` so that a missing dist record never breaks the
        endpoint.
        """
        from axiom.setup.llamafile import DEFAULT_LOCAL_MODEL_ID

        self._send_json(
            200,
            {
                "model": DEFAULT_LOCAL_MODEL_ID,
                "raw_supported": True,
                "version": _resolve_axiom_version(),
                "endpoints": {
                    "chat": "/v1/chat/completions",
                    "info": "/v1/info",
                    "models": "/v1/models",
                },
            },
        )

    def _handle_openai_models(self):
        """OpenAI-compatible /v1/models endpoint.

        Returns the available models. Clients that call this to discover
        models will see 'axiom-rag' — indicating this is a RAG-enhanced endpoint.
        """
        backend_model = backend_model_name()

        self._send_json(
            200,
            {
                "object": "list",
                "data": [
                    {
                        "id": "axiom-rag",
                        "object": "model",
                        "created": 1700000000,
                        "owned_by": "axiom",
                        "description": f"RAG-grounded responses via {backend_model}. "
                        "Same as direct LLM but with knowledge base context injection.",
                    }
                ],
            },
        )

    def _handle_federation_search(self):
        """Handle POST /api/v1/rag/search from federation peers.

        Auth is handled by the federation endpoint module — NOT by
        the server's API key (peers use Ed25519 signatures, not shared keys).
        """
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length).decode("utf-8")
        except Exception:
            self._send_json(400, {"error": "Could not read body"})
            return

        try:
            from axiom.extensions.builtins.http.federation_endpoint import (
                handle_federation_search,
            )
        except ImportError:
            self._send_json(501, {"error": "Federation endpoint not available"})
            return

        # Build a request-like object for the handler
        class _Req:
            pass

        req = _Req()
        req.headers = dict(self.headers)
        req.body = body

        # Get the RAG store
        try:
            store = _get_rag_store()
        except Exception:
            self._send_json(503, {"error": "RAG store not available"})
            return

        status, response_body = handle_federation_search(req, store=store)
        self._send_json(status, json.loads(response_body))


class NeutAPIServer:
    """Configurable HTTP API server for the Axiom chat agent."""

    def __init__(
        self,
        host: str = "127.0.0.1",  # loopback by default; opt into 0.0.0.0 explicitly
        port: int = 8766,
        origins: list[str] | None = None,
        api_key: str | None = None,
        read_only: bool = True,
        static_dir: str | None = None,
    ):
        self.host = host
        self.port = port
        self.origins = origins or ["http://localhost:*", "http://127.0.0.1:*"]
        self.api_key = api_key or os.environ.get("AXIOM_API_KEY")
        self.read_only = read_only
        self.static_dir = static_dir

    def serve(self):
        # Configure handler class attributes
        NeutAPIHandler.allowed_origins = self.origins
        NeutAPIHandler.api_key = self.api_key
        NeutAPIHandler.read_only = self.read_only
        NeutAPIHandler.static_dir = self.static_dir

        # Set up chat log
        global _chat_log_path
        from axiom import REPO_ROOT

        log_dir = REPO_ROOT / "runtime" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        _chat_log_path = log_dir / "chat.jsonl"

        server = HTTPServer((self.host, self.port), NeutAPIHandler)

        auth_status = "enabled" if self.api_key else "disabled"
        origins_str = ", ".join(self.origins)

        # Said at startup, not left to be discovered. "Auth: disabled" below
        # is a status line among five; this is a sentence about consequence,
        # and it is louder when the bind reaches the network.
        exposure = open_to_anyone(self.api_key or "", self.host)
        if exposure:
            logger.warning("%s", exposure)

        print("Axiom API server")
        print(f"  Listening:  http://{self.host}:{self.port}")
        print(f"  Auth:       {auth_status}")
        if exposure:
            print(f"  ⚠️  {exposure}")
        print(f"  CORS:       {origins_str}")
        print(f"  Read-only:  {self.read_only}")
        print()
        print("Endpoints:")
        print("  POST /chat     Send a message")
        print("  POST /reset    Reset session")
        print("  GET  /health   Health check")
        print("  GET  /context  Knowledge sources")
        print()

        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down.")
            server.shutdown()


# ---------------------------------------------------------------------------
# FastAPI router — the chat HTTP API as a composable mount (spec-serve §14).
#
# Ben's 2026-06-26 decision folds all Axiom HTTP serving under the one
# `serve` engine. This router exposes the same chat endpoints the stdlib
# ``NeutAPIServer`` serves, reusing the module-level handler logic
# (``_get_agent`` / ``agent.turn`` / ``_log_chat`` / ``_get_context_summary``
# / ``_resolve_axiom_version`` / federation search). The stdlib server stays
# intact for any caller that imports it directly — this is an additional
# surface, not a replacement.
# ---------------------------------------------------------------------------


def build_chat_router(prefix: str = "/chat"):
    """Build the chat HTTP API as a FastAPI ``APIRouter`` (spec-serve §14).

    *prefix* controls the path each route carries. With the default
    ``"/chat"`` the router mounts at the app root under ``/chat/…``
    (matching the ingest/classroom/herald convention — see :mod:`.mounts`).
    With ``prefix=""`` the routes are exposed at the top level
    (``/v1/chat/completions``, ``/v1/models``, …) — the public serving
    contract the live gateway deployment expects. Handler bodies reuse the
    same module-level helpers the stdlib :class:`NeutAPIHandler` uses, so
    chat logic is shared, not duplicated.
    """
    import uuid

    router = APIRouter()

    @router.get(f"{prefix}/health")
    def health() -> dict:
        return {"status": "ok", "service": "neut-api"}

    @router.get(f"{prefix}/context")
    def context() -> dict:
        return _get_context_summary()

    @router.get(f"{prefix}/v1/info")
    def v1_info() -> dict:
        from axiom.setup.llamafile import DEFAULT_LOCAL_MODEL_ID

        return {
            "model": DEFAULT_LOCAL_MODEL_ID,
            "raw_supported": True,
            "version": _resolve_axiom_version(),
            "endpoints": {
                "chat": f"{prefix}/v1/chat/completions",
                "info": f"{prefix}/v1/info",
                "models": f"{prefix}/v1/models",
            },
        }

    @router.get(f"{prefix}/v1/models")
    def v1_models() -> dict:
        backend_model = backend_model_name()
        return {
            "object": "list",
            "data": [
                {
                    "id": "axiom-rag",
                    "object": "model",
                    "created": 1700000000,
                    "owned_by": "axiom",
                    "description": f"RAG-grounded responses via {backend_model}. "
                    "Same as direct LLM but with knowledge base context injection.",
                }
            ],
        }

    @router.post(f"{prefix}/chat")
    async def chat(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content={"error": "Invalid JSON"})
        message = (payload.get("message") or "").strip()
        if not message:
            return JSONResponse(status_code=400, content={"error": "Empty message"})
        if len(message) > 4000:
            return JSONResponse(
                status_code=400,
                content={"error": "Message too long (max 4000 chars)"},
            )

        user_context = payload.get("user_context")
        try:
            agent = _get_agent(user_context, verified_principal_of(request))
            if user_context and isinstance(user_context, dict):
                agent.session.context["user_identity"] = user_context

            t0 = time.monotonic()
            response = agent.turn(message, stream=False)
            elapsed_ms = round((time.monotonic() - t0) * 1000)

            user_name = (user_context or {}).get("name", "anonymous")
            _log_chat(user_name, message, response, elapsed_ms)
            persist_session(agent)
            return JSONResponse(
                status_code=200,
                content={"response": response, "elapsed_ms": elapsed_ms},
            )
        except Exception as e:
            logger.error("Chat error: %s", traceback.format_exc())
            return JSONResponse(status_code=500, content={"error": str(e)})

    @router.post(f"{prefix}/reset")
    async def reset(request: Request) -> dict:
        """Reset THIS caller's session, not everyone's."""
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            payload = {}
        reset_agent(
            (payload or {}).get("user_context"), verified_principal_of(request)
        )
        return {"status": "session reset"}

    @router.post(f"{prefix}/v1/chat/completions")
    async def v1_chat_completions(
        request: Request,
        raw: str | None = Query(default=None),
    ) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "message": "Invalid JSON",
                        "type": "invalid_request_error",
                    }
                },
            )
        messages = payload.get("messages", [])
        if not messages:
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "message": "messages is required",
                        "type": "invalid_request_error",
                    }
                },
            )

        # Body field wins over query param on disagreement (matches the
        # stdlib handler contract).
        query_raw = None
        if raw is not None:
            val = raw.strip().lower()
            if val in _RAW_TRUTHY:
                query_raw = True
            elif val in _RAW_FALSY:
                query_raw = False
            else:
                query_raw = False
        body_raw = payload.get("raw")
        if isinstance(body_raw, bool):
            raw_mode = body_raw
        elif query_raw is not None:
            raw_mode = query_raw
        else:
            raw_mode = False

        # Same gate on this implementation. Two implementations of one
        # contract is how a control comes to exist on only one of them.
        if raw_mode and not raw_bypass_allowed():
            return JSONResponse(status_code=403, content=raw_bypass_refusal())

        user_content: Any = ""
        for m in messages:
            if m.get("role") == "user":
                user_content = m.get("content", "")
        user_msg, content_error = user_message_text(user_content)
        if content_error:
            return JSONResponse(
                status_code=400,
                content={"error": {"message": content_error, "type": "invalid_request_error"}},
            )
        if not user_msg:
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "message": "No user message found",
                        "type": "invalid_request_error",
                    }
                },
            )
        from axiom.llm.reasoning import reasoning_effort_of

        effort, effort_error = reasoning_effort_of(payload.get("reasoning_effort"))
        if effort_error:
            return JSONResponse(
                status_code=400,
                content={"error": {"message": effort_error, "type": "invalid_request_error",
                                   "param": "reasoning_effort"}},
            )

        try:
            agent = _get_agent(
                openai_user_context(payload, request.headers.get("authorization", "")),
                verified_principal_of(request),
            )
            # Every request sets it: a caller's agent is cached, and must not keep the last request's effort.
            agent.scope.reasoning_effort = effort
            t0 = time.monotonic()
            response_text = agent.turn(user_msg, stream=False, raw=raw_mode)
            elapsed_ms = round((time.monotonic() - t0) * 1000)

            log_user = "openai-api-raw" if raw_mode else "openai-api"
            if raw_mode:
                _audit_raw_turn(agent.session.principal_id)
            _log_chat(log_user, user_msg, response_text, elapsed_ms)
            persist_session(agent)

            return JSONResponse(
                status_code=200,
                content={
                    "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": payload.get("model", "axiom-rag"),
                    "choices": [
                        {
                            "index": 0,
                            "message": assistant_message(response_text, agent.scope),
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": len(user_msg.split()),
                        "completion_tokens": len(response_text.split()),
                        "total_tokens": len(user_msg.split())
                        + len(response_text.split()),
                    },
                },
            )
        except Exception as e:
            logger.error("OpenAI chat error: %s", traceback.format_exc())
            return JSONResponse(
                status_code=500,
                content={"error": {"message": str(e), "type": "server_error"}},
            )

    return router


#: The search path, served by its own mount so the gate can know it is a read.
RAG_SEARCH_PATH = "/api/v1/rag/search"


def build_rag_search_router(store_fn=None, *, embed_fn=None):
    """``POST /api/v1/rag/search`` for federation peers and gate-verified callers.

    Its own router (and its own mount, ``mounts.rag_search_mount_spec``) rather than a route inside
    the chat router: the gate resolves a request to the mount whose prefix it falls under, and only a
    mount that owns the path can declare it a read. ``store_fn`` and ``embed_fn`` are seams for tests.
    """
    router = APIRouter()
    get_store = store_fn or _get_rag_store

    @router.post(RAG_SEARCH_PATH)
    async def rag_search(request: Request) -> JSONResponse:
        body = (await request.body()).decode("utf-8")
        from axiom.extensions.builtins.http.federation_endpoint import handle_federation_search
        from axiom.infra.site_authority import SiteNotAuthorized, is_home_site, tenant_scope

        class _Req:
            pass

        req = _Req()
        req.headers = dict(request.headers)
        req.body = body
        # Set by the authz middleware only from a decision that allowed this request.
        principal = getattr(request.state, "principal", None) or None

        try:
            store = get_store()
        except Exception:
            return JSONResponse(status_code=503, content={"error": "RAG store not available"})
        try:
            tenant = tenant_scope()
            # Documents, not readings: a credential of the operating organisation's own
            # site reads that organisation's corpus (``rag-org``), which holds no other
            # tenant's material. Its data reads stay held to its site.
            if tenant is not None and is_home_site(tenant):
                tenant = None
        except SiteNotAuthorized as exc:  # a key with no site: the reason, said plainly
            return JSONResponse(status_code=403, content={"error": str(exc)})
        except Exception:  # noqa: BLE001 — an unresolvable site is a refusal, never a wider read
            return JSONResponse(status_code=403, content={"error": "caller site unresolved"})

        status, response_body = handle_federation_search(
            req, store=store, principal=principal, tenant=tenant, embed_fn=embed_fn
        )
        return JSONResponse(status_code=status, content=json.loads(response_body))

    return router
