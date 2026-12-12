<!--
Copyright (c) 2026 The University of Texas at Austin
SPDX-License-Identifier: Apache-2.0
-->

# Spec: `serve` — Axiom HTTP Serving Substrate

> **Implementation Status (2026-06-25):** 🟡 Seed exists. The `http`
> extension ships `create_app` / `ThreadedServer` / `run_server` with a
> uvicorn signal-handler guard, and three consumers each build their own app
> on it. This spec promotes `http` → `serve` and adds the router registry,
> composed app, `axi serve`, and shared middleware. Federation A2A mount,
> peer-signature middleware, LLM HTTP front, and runtime profile gating are
> **seams** (defined here, built later).

**Status:** Draft (2026-06-25)
**Owner:** Ben Booth
**Layer:** Axiom core (`serve` extension)
**Related PRD:** [prd-serve.md](../prds/prd-serve.md)
**Related:** [spec-federation.md](spec-federation.md), [spec-aeos-0.1.md](spec-aeos-0.1.md), [prd-axiom-authz.md](../prds/prd-axiom-authz.md)

---

## 1. Purpose & Scope

This spec covers the **mechanics** of Axiom's HTTP serving substrate: the
router registry, the composed-app build, the middleware chain, the `axi serve`
command, the federation substrate seam, and the deployment/install model. The
"what" and "why" are in `prd-serve.md`.

**In scope:** router registration API; `create_app` and middleware signatures;
the composed-app build; `axi serve`; the federation mount + verifier seam;
deployment profiles/tiers; dependency/install + diagnose; migration of the two
legacy stdlib servers; testing.

**Out of scope:** authorization policy (`authz` extension); federation A2A
handler implementations (`spec-federation.md §7`); the in-process LLM gateway
internals (`src/axiom/llm/gateway.py`); MCP transports (stdio).

---

## 2. Architecture

```mermaid
%%{init: {"theme": "base", "themeVariables": {"primaryColor": "#e3f2fd", "primaryTextColor": "#000000", "primaryBorderColor": "#1565c0", "lineColor": "#1565c0", "textColor": "#000000", "edgeLabelBackground": "#ffffff"}}}%%
flowchart TD
    cli["axi serve (cmd)"] --> compose["compose_app()"]
    reg["RouterRegistry"] --> compose
    disc["AEOS service<br/>manifest discovery"] --> reg
    compose --> app["create_app() + middleware chain"]
    app --> run["ThreadedServer / run_server<br/>(uvicorn, signal-guard)"]

    ingest["ingest_sink → /ingest"] --> reg
    classroom["classroom → /classroom"] --> reg
    herald["notifications → /herald"] --> reg
    fed["federation → /a2a, /.well-known<br/>(SEAM)"] -.-> reg
    llm["llm gateway → /llm<br/>(SEAM)"] -.-> reg

    app --> mwlog["request logging"]
    app --> mwerr["error normalization"]
    app --> mwsig["peer-sig verify (SEAM)"]
    app --> mwauthz["authz_decide seam"]

    style cli fill:#fff3e0,color:#000000,stroke:#e65100,stroke-width:2px
    style reg fill:#e3f2fd,color:#000000,stroke:#1565c0,stroke-width:2px
    style compose fill:#e3f2fd,color:#000000,stroke:#1565c0,stroke-width:2px
    style app fill:#c8e6c9,color:#000000,stroke:#2e7d32,stroke-width:2px
    style fed fill:#f3e5f5,color:#000000,stroke:#6a1b9a
    style llm fill:#f3e5f5,color:#000000,stroke:#6a1b9a
    style mwsig fill:#f3e5f5,color:#000000,stroke:#6a1b9a
    linkStyle default stroke:#1565c0,stroke-width:2px
```

The substrate has three pieces:

1. **Router registry** — extensions register a router under a path prefix.
2. **Compose** — `compose_app()` calls `create_app`, installs the middleware
   chain, and mounts every registered router in deterministic order.
3. **Runner** — `axi serve` runs the composed app via the existing
   `run_server` (blocking) / `ThreadedServer` (tests), keeping the
   uvicorn signal-handler guard.

The **path-prefix mount fabric is the internal routing/proxy**: a request to
`/classroom/...` is dispatched to the classroom router in-process. No nginx or
ingress is needed for a single-node deployment. Federation peers reach each
other by calling the other node's `serve` endpoints directly (SRV-033) — there
is no central reverse proxy.

---

## 3. Router Registry & Registration API

A registered router is a `(prefix, router, options)` triple. The registry is a
process-global singleton populated either programmatically (an extension's
`on_load` hook) or by manifest discovery (§4).

```python
# axiom.extensions.builtins.serve.registry

from dataclasses import dataclass, field
from fastapi import APIRouter

@dataclass(frozen=True)
class MountSpec:
    """A router an extension contributes to the composed app."""
    prefix: str                 # e.g. "/ingest" — must start with "/", no trailing slash
    router: APIRouter           # the FastAPI router to mount
    extension: str              # owning extension name (for --list + conflict reporting)
    requires_authz: bool = True # opt out only for genuinely public routes (e.g. /.well-known)
    profiles: tuple[str, ...] = ()  # (); empty = all profiles. e.g. ("server",) gates the mount
    governs: tuple[str, ...] = ()   # paths that govern rather than read or write (ADR-151 §2)
    reads: tuple[str, ...] = ()     # paths that are reads whatever their method (a query sent as POST)
    public: tuple[str, ...] = ()    # exact paths on a GATED mount that answer without a credential (a probe, a version)
    nests_in: tuple[str, ...] = ()  # outer prefixes this mount may sit inside; the longest prefix owns a request
    owners: tuple[tuple[str, str], ...] = ()  # (path, extension): a path inside this mount another extension declared (SRV-027)

    def governs_path(self, path: str) -> bool:
        """True when `path` is one this mount declared as governing. A
        declaration matches itself and whatever is below it, by segment:
        `/admit` covers `/admit/bulk` and not `/admittance`."""


class RouterRegistry:
    def register(self, spec: MountSpec) -> None:
        """Register a router. Raises PrefixConflictError if `prefix`
        collides with an already-registered prefix (SRV-004)."""

    def specs(self, *, profile: str | None = None) -> list[MountSpec]:
        """Return registered specs sorted by prefix (SRV-006), filtered to
        `profile` when given (a spec with empty `profiles` matches any)."""


def register_router(spec: MountSpec) -> None:
    """Module-level convenience over the process-global registry."""
```

Conflict rule (SRV-004): two specs conflict if either prefix is a path-segment
prefix of the other (`/classroom` conflicts with `/classroom/coordinator` only
if both are top-level mounts; nested mounts are expressed as one router with
sub-routes). `compose_app()` raises before binding a socket.

---

## 4. Manifest Discovery

`serve` auto-discovers routers from installed extensions' AEOS `service`
manifests (SRV-003). A serving extension declares a `service` block whose entry
returns a `MountSpec`:

```toml
# data_platform/axiom-extension.toml
[[extension.provides]]
kind = "service"
name = "ingest_sink"
entry = "axiom.extensions.builtins.data_platform.ingest_sink.api:mount_spec"
description = "Bronze-tier ingest endpoint"
deployment_profile = "server"
prefix = "/ingest"
```

Discovery walks loaded extension manifests, imports each `service` entry that
declares a `prefix`, calls it to obtain a `MountSpec`, and `register()`s it.
Discovery runs once at `axi serve` startup (after the extension loader has run)
and is idempotent. An extension may also register programmatically in
`on_load`; the manifest path is the default so installing an extension that
serves HTTP is sufficient to mount it.

> AEOS note: `serve` is the canonical `service` (the composed app) + `cmd`
> (`axi serve`) pairing for `spec-aeos-0.1.md §4.4` / §4.1. The per-consumer
> `service` blocks declare `prefix` (a `serve`-specific field) alongside the
> standard `ports` / `deployment_profile`.

---

## 5. `create_app`, Compose & Middleware Signatures

`create_app` keeps its current signature and gains a middleware-configuration
argument; the existing `redoc_url=None` default and `ThreadedServer` /
`run_server` are unchanged (the signal-handler guard stays).

```python
# axiom.extensions.builtins.serve.server  (promoted from http.server)

def create_app(
    *,
    title: str = "Axiom Service",
    version: str = "0.1.0",
    description: str = "",
    middleware: "MiddlewareConfig | None" = None,
) -> FastAPI:
    """Return a FastAPI app with Axiom's default configuration and the
    middleware chain installed (§6). `middleware=None` installs logging +
    error normalization only (seams off)."""


def compose_app(
    *,
    profile: str | None = None,
    middleware: "MiddlewareConfig | None" = None,
    registry: RouterRegistry | None = None,
) -> FastAPI:
    """Build the composed app: create_app(), install middleware, run manifest
    discovery, then mount every registered MountSpec (filtered by `profile`)
    in sorted order. Raises PrefixConflictError on collision (SRV-002/004)."""
```

```python
@dataclass
class MiddlewareConfig:
    request_logging: bool = True          # SRV-020
    error_normalization: bool = True      # SRV-021
    authz: "AuthzHook | None" = None      # SRV-022 seam; None = off
    peer_sig: "PeerSigHook | None" = None # SRV-023 seam; None = off


# Seams — injected callables, mirroring the federation gateway's injected
# signer/verifier discipline (vega/federation/gateway.py).
AuthzHook = Callable[["Request"], "AuthzDecision"]
"""Calls authz_decide (axiom.extensions.builtins.authz.decide:decide). Returns
allow/deny + reason. Injected so serve has no hard dep on authz."""

PeerSigHook = Callable[["Request"], "PeerVerifyResult"]
"""Calls vega/federation Ed25519 verification on inbound peer requests.
Injected so serve has no hard dep on federation."""
```

---

## 6. Middleware Chain

Fixed, documented order (SRV-024), outermost first:

```
request → [logging] → [error-normalization] → [peer-sig] → [authz] → route
```

| Stage | Behavior | Status |
|---|---|---|
| **logging** (SRV-020) | Assign/propagate a request id; log method, path, status, latency as structured records | build now |
| **error-normalization** (SRV-021) | Catch unhandled + HTTP exceptions; emit one envelope (below) | build now |
| **peer-sig** (SRV-023) | If `peer_sig` hook set, verify inbound peer signature; on fail return 401 in the envelope. SEAM | seam |
| **authz** (SRV-022) | If `authz` hook set and `requires_credential(mount, path)` (the mount's `requires_authz`, less its exact `public` paths), call `authz_decide`; deny → 403 in the envelope, and one WARNING line on `axi.serve` naming method, path, mount, code, reason, the credential it carried (an issued key's id, `session`, `bearer` or `none`) and request id; never a secret | seam (build the call site now; default-on once authz installed) |

A mostly-public surface is a gated mount with `public` paths, never
`requires_authz=False` with each route checking for itself: a route that
forgets then answers anyone, which is how `/api/v1` once listed every site's
catalog anonymously. `test_no_route_answers_anonymously_unless_named_public`
walks every built-in mount's routes and fails on an anonymous route that is
not named there with its reason.

### Which verb a request carries (SRV-024)

Three of the four scope verbs are read off the HTTP method — `GET`/`HEAD`/
`OPTIONS` are `read`, `POST`/`PUT`/`PATCH`/`DELETE` are `invoke`, anything
else is `access`. The fourth is not, and cannot be.

`govern` names an act of governance: issuing a credential, granting a role,
changing a policy, reading an audit trail (ADR-151 §2). The method cannot
distinguish one. `POST` is `invoke` whether it writes a document or grants
somebody a role, and `GET` is `read` whether it returns a measurement or the
record of who was granted what. The method knows the shape of a call and
nothing about what the call means.

So the owning extension declares, in `MountSpec.governs`, and
`default_envelope_builder` reads the declaration off `request.state.
mount_spec` — which the logging middleware already attaches, so this needs no
new plumbing. A request to a declared path carries `http.govern` **whatever
method it arrives by**.

Two consequences worth stating, because both look like bugs:

- **A declared route is unreadable to a `viewer`.** Listing who holds a grant
  is an act of governance however it arrives. Intended.
- **A mount that governs something and declares nothing is not
  half-protected, it is unprotected**, and nothing in the response says so.
  `axi serve --list` therefore carries each mount's declaration, because that
  listing is the only place a silent mount and a harmless one look different.

A declaration that could never match a request — no leading slash, or a
trailing one — is refused at construction. A path that matches nothing reads
as governed and is not.

The web app's `/api/v1` mount declares the Team routes that grant, change or
take away a principal's roles or access (`webapp.mount.GOVERN_PATHS`):
`/api/v1/actors/invite`, `/roles`, `/suspend` and `/reinstate`. Undeclared,
they were `invoke`, and a `*:invoke` key passed the gate to them (#1889). A
key now needs `govern` on the mount (`*:govern`, `webapp:govern`, `*`); a scope naming the
extension that contributed a route (#1777) follows the same verb rule,
so `actors:invoke` does not reach them and `actors:govern` would. A session
carries roles, not scopes, and is decided as before, with each route's own
administrator check behind it. The Team reads (`GET /api/v1/actors` and
`/actors/{handle}`) stay `read`.

### A contributed route answers its own extension's key (SRV-027)

An extension that declares `kind = "api"` adds its routes to the web app's
`/api/v1` (`webapp.api.contributions`), so every such request is addressed
`extension://webapp/<path>`, and a key scoped to the extension that declared
the route (`fleet:invoke` for `/api/v1/fleet/reports`) was refused with
"credential scopes do not cover this resource" (#1777).

The web app now names, in `MountSpec.owners`, each contributed subpath and the
extension that declared it, and the authz hook accepts a scope naming that
extension for that subpath and below (by path segment), with the same verb
rule. It is the last thing tried, after the mount's own name and its
`scope_aliases`, so nothing that was allowed is refused. The decision is still
made on the mount's own address, so engine rules written against
`extension://webapp/*` see the same request; the capability on the envelope
narrows to the owned subpath.

A subpath is owned only when every route under it, and every route whose path
parameter could match a request under it, is one its own extension added. A
contribution that overlaps the web app's own routes (or another extension's)
is owned by nobody and is logged, so a key for it cannot reach a route it did
not declare. Sessions are unaffected (they carry roles, not scopes), and a
missing or unknown credential is refused as before.

### A tenant credential reads its own site (SRV-025)

Site reads are decided in the open posture (`axiom.infra.site_authority`):
any identified caller may read any site unless a rule says otherwise, and a
rule can name only a literal handle. So no operator rule could say "a tenant
reads its own site", and a rehearsal on a live node read one tenant's series
with another tenant's key by naming the site in the query.

The credential already says which site it belongs to: an issued key's site is
its handle's `:context`, and a session carries its account's site. The authz
hook reports that site on the `AuthzDecision`, and the middleware binds it for
exactly the one request (`bind_caller_site`, reset after `call_next`, bound on
every request so nothing is inherited). `authorize_site` then holds the read:

- A credential bound to a site reads only its own site, and a read that names
  no site means its own site. The node's home site (`AXIOM_SITE`, the bound
  site, `AXIOM_HOME_SITES`) is **not** an exemption (ADR-203): it used to be,
  and a viewer key minted for the home site read every partner hosted beside it.
  The same scope narrows every listing (`site_scope.resolve()`), so a listing
  shows only the credential's site.
- A credential holding the owner's grant (scope `*`, ADR-151 `owner`; for a
  session, a role that resolves to it) reads every site, whatever site it was
  minted at. The middleware binds that grant beside the site
  (`bind_caller_site(site, every_site=...)`).
- An **issued API key with no site** reads no site's data. It is told so in
  one sentence that says why and names the one step, which is the
  administrator's (`site_authority.UNSITED_KEY_REFUSAL`). So that no holder
  meets that refusal, the serving app ties every active no-site key to the
  node's home site (`AXIOM_SITE`) when it builds the key store, in place and
  idempotently (`authz_hook.migrate_unsited_keys_to_home_site`): the record
  changes, the token does not. `axi gate rescope api-key <key-id> --site <site>`
  does the same for one key, and `--add-scope` / `--remove-scope` change its
  scopes in place.
- A caller with no credential at all (a terminal, a stdio session), legacy
  env-registry tokens, and signed-in sessions without a site are unchanged.
- When each key last authenticated is recorded beside the keys file
  (`<keys>.last-used.json`), at most once a minute per key, and shown by
  `axi gate list api-keys`. It is never written into the keys file, which every
  serving version reads fail-closed.
- Documents are a separate axis: a home-site credential still searches the
  operator organisation's corpus (`rag-org`), which holds no tenant's material
  (`site_authority.is_home_site`).

Only the verified credential sets the binding; nothing in the request reaches
it. A surface that resolves the site through `authorize_site` gets the
boundary without passing anything; a surface that queries by a site it read
from the request without calling it does not, and is the bug to fix.

Document search (`POST /api/v1/rag/search`, `mounts.rag_search_mount_spec`,
extension `rag`) holds the same boundary for retrieval. The path is declared in
`MountSpec.reads`, so a `*:read` key, the viewer role or a site reviewer may ask
it. A gate-verified caller never chooses a tier: it reads the corpora a served
surface reads for its tenant (`axiom.rag.readable.readable_corpora(tenant_scope())`, the one decision the chat and MCP retrieval also use, bounded by `AXIOM_RAG_SERVED_CORPORA`:
the shared and operator-organization corpora for a home-site caller, the
community corpus plus its own tenant corpus for any other site, never the
node's own `rag-internal`), through the retriever's fail-closed access context
(tier, classification, nationality). A federation peer that signs with
`X-Node-ID` + `X-Signature` keeps the tier-to-corpora mapping, narrowed to the
tenant's corpora when its credential is bound to a non-home site.

### One decision for every listing, tenants as configuration, the scope selector (SRV-026)

**One decision function (MVP-07-A1).** Pages and APIs were decided by `decide()`
through the authz hook and a read naming a site by `authorize_site`, but search
and chat listed through `site_scope.resolve()`, which applied the credential's
site and nothing else. A rule an operator wrote for `site://<name>` therefore held
in a telemetry query and not in a search result. `site_scope.resolve()` now asks
the same `decide()` for every site (`site_authority.site_read_permitted`, a
`data.read` envelope on `site://<name>`, the caller's handle bound by the
middleware beside its site). A bounded scope is filtered up front; an unbounded
one carries a `decider` that `permits()` and `filter()` consult per site, and
search drops a hit whose site is refused before anything counts it. Each request
asks about a site once and writes one receipt; an error deciding is a no. In the
open posture nothing changes but the receipts.

**Tenants are configuration (MVP-10-A2).** `$AXIOM_TENANTS_FILE` declares the
node's tenants (`[[tenant]] id, name, also_known_as`), re-read when it changes:
`deployment_sites()` serves its ids beside `AXIOM_SERVED_SITES`, former ids
resolve to the one site, and the names are what the scope selector shows
(`axiom.infra.tenants`). `sites.list` / `sites.show` (`/api/v1/sites`, `axi sites
list|show`, MCP) answer "which sites can I see"; a site the caller may not see is
answered exactly like one that is not hosted (MVP-10-A1).

**The scope selector (MVP-15).** The person's choice is the `axiom_scope` cookie
(or `X-Axiom-Scope`), read by the middleware on every request
(`bind_selected_sites`) and applied by `site_scope.resolve()` after the
credential's bound: it only narrows, so a hand-edited value hides sites from its
sender and shows nothing new. `sites.list` reports `show_selector: false` for a
person with one site or none (MVP-15-A2). Flag: `scope_selector`.

Error envelope (one shape for every route):

```json
{
  "error": {
    "code": "forbidden",
    "message": "human-readable reason",
    "request_id": "req_7f3a2b9e",
    "extension": "classroom"
  }
}
```

`code` is a stable machine token (`bad_request`, `unauthorized`, `forbidden`,
`not_found`, `internal`). `extension` is the owning mount when resolvable.

---

## 7. `axi serve` Command

Per ADR-056, the CLI verb is a thin wrapper over a skill function:

```
axi serve [--host 127.0.0.1] [--port 8787] [--profile server]
          [--list] [--log-level warning]
```

| Flag | Default | Behavior |
|---|---|---|
| `--host` | `127.0.0.1` | Bind host (SRV-011) |
| `--port` | `8787` | Bind port (SRV-011) |
| `--profile` | resolved from config | Gates which routers mount (SRV-014) |
| `--list` | — | Print the composed route table (prefix → extension), do not bind (SRV-013) |
| `--log-level` | `warning` | Passed to `run_server` |

The skill function (`serve/skills/serve.py`, `(params, ctx) -> SkillResult`)
calls `compose_app(profile=...)` then `run_server(app, host=..., port=...)`.
`run_server` retains the signal-handler guard so the CLI owns Ctrl-C / SIGTERM
(SRV-012). `--list` returns the route table in the `SkillResult` without
binding a socket.

> The `http` manifest already declares a `cmd noun="serve"` (a chat HTTP API
> absorbed from `web_api/`). That command is folded into this composed model:
> the chat HTTP API becomes a mounted router (e.g. `/chat`) on the composed
> app rather than a standalone server (PRD open question 2).

---

## 8. Federation Substrate Mechanics (SEAM)

Federation does not build its own server; it rides `serve` (SRV-030/031).

**Mount.** The federation extension registers a `MountSpec` for its A2A task
endpoints and its well-known documents:

```python
register_router(MountSpec(
    prefix="/a2a", router=a2a_router, extension="federation",
    requires_authz=False,          # peer-sig governs, not authz
    profiles=("server",),          # only mounted on a serving node (SRV-032)
))
register_router(MountSpec(
    prefix="/.well-known", router=well_known_router, extension="federation",
    requires_authz=False,          # agent-card / manifest are discovery docs
))
```

This satisfies `spec-federation.md §2.1`'s "A2A Server … serves
`/.well-known/agent-card.json`, `/.well-known/axiom-manifest.json`, A2A task
endpoints" — the server is `serve`, the routes are federation's.

**Inbound auth.** `serve`'s `peer_sig` middleware is wired to federation's
Ed25519 verification (`vega/federation/identity.py`). On an inbound peer
request the hook verifies the signature against the peer's known key and
attaches the resolved peer identity to the request state; failure returns 401
via the error envelope. This is the **single meeting point**: federation and
`serve` meet at exactly (a) the router registry and (b) the auth middleware —
nowhere else. The `vega/federation/gateway.py` policy runtime stays transport-
free; `serve` calls the verifier, federation owns the verifier.

**Topology.** Peers call each other's `serve` endpoints directly (SRV-033). No
central reverse proxy. The `--profile server` gate decides whether the A2A
router is mounted on a given node (SRV-032).

---

## 9. The LLM Gateway HTTP Front (SEAM)

`src/axiom/llm/gateway.py` is an in-process request router/dispatcher, not an
HTTP server. The seam is a `MountSpec` for `/llm` whose router adapts inbound
HTTP requests onto the in-process gateway's `route(request)` call. Defined
here; not built in this cut. When built, it is just another registered router —
no special-casing in `compose_app`.

---

## 10. Deployment Profiles & Tiers

| | |
|---|---|
| **Tier** | `serve` is `core` — always present as a library. No daemon implied by the tier alone. |
| **library** profile | No daemon; extensions call `create_app` / `compose_app` directly (tests, embedding). |
| **server** profile | One composed uvicorn process; all installed consumers (and profile-eligible routers) mount. |
| **server (isolated)** profile | An extension (e.g. data-platform) runs its own server on a separate port (`deployment_profile = "server"`, distinct port) for isolation. Shares the registry, mounts a subset. |

| **ingest-edge** profile (function profile, ADR-177) | A public landing node: `/ingest`, `/edge` and `/healthz`, and nothing else. Composed from an **allow-list**: only mounts that declare one of the profile's functions (`MountSpec.functions`) are served, so a mount added later is never exposed on it by default. A function-profile node never takes the loopback anonymous convenience, because it binds loopback only to sit behind a TLS proxy. Its outbox is the same component a producing node's forwarder ships from (spec-signal-ingest-and-producer §6.4). |

Runtime gating of *which* daemon runs and *what* mounts by profile is a SEAM
(SRV-041/052): the profile vocabulary and the `MountSpec.profiles` filter are
defined now; the install/service-manager wiring that starts the right daemon is
later.

---

## 10a. A bound install serves the web app by forwarding shared reads (ADR-207)

`axi serve --bound` runs the composed app on a laptop against its current site binding. It
refuses unless the one serving mode (`axiom.infra.serving_mode.resolve_mode()`) is `bound`, binds
127.0.0.1 unless `--expose` is given, and states the site, the node, the key's site and the node's
reachability when it starts. A bound install served beyond loopback is always warned about.

- `GET /api/v1/binding` reports the mode (`hosted`, `bound`, `local`, `test`), site, node host,
  key site, `view_as`, where data, documents and the model come from, the node's API version and
  any skew, and reachability. It never carries the key or its vault reference. The appkit mode
  chip reads it.
- `GET /api/v1/version` advertises `platform`, `min_client` (`AXIOM_API_MIN_CLIENT`, default
  `axiom.infra.node_compat.MIN_CLIENT_DEFAULT`; `0` advertises none), `capabilities` (what this
  node serves, read off its mounted routes: `data_reads`, `kit_promotion`, `kit_review`,
  `retrieval`, `library`, `chat`, `self_service_keys`, `memory_recall`) and `data_reads`, the
  data door verbs the node serves, so a client disables only what is missing.
- The client asks once a day per binding (`node_compat.check_once`, from `read_target.ask` and
  chat's bound model; cached in `<state>/node-compat.json`, `AXIOM_NODE_COMPAT_TTL` seconds) and,
  when it is older than `min_client`, says so once in that window: "<node host> needs axiom
  <min_client> or later; this computer has <version>. Run: <cli> update". A node that does not
  answer changes nothing and is not asked again until the window ends. A 400, 403 or 426 from the
  data door adds the same sentence from the cache. `AXIOM_NO_NODE_COMPAT=1` turns the check off.
- A 403 from the data door is reported by its reason, read from the node's error envelope, with
  the routing fact ("this install does not hold the medallion ...") as the second line, never the
  headline (#1709). A scope refusal names the scope the verb needs (`data_platform:invoke` for a
  kit submission, `data_platform:read` for a read), the key id this install sent (never the
  secret) and the operator's fix (`<cli> gate rescope api-key <key-id> --add-scope <scope>`). No
  key sent says so and points at `<cli> vault where`; a key the node did not accept is named; any
  other refusal keeps the node's reason verbatim.
- On a bound install the catalog (`/sites`, `/sites/{site}/channels`), `/series`, `/dates`,
  `/revision` and `/figure` are answered by the node figure lane through the data door
  (`webapp.bound_web`, allowlist `WEB_READS`). A node that cannot be reached is a 503 naming the
  site and the node; nothing local is substituted. Answers are cached in memory, bounded, cleared
  when the binding changes, and a cached answer carries `served.cached_age_s`.
- A site's structural reads (`/sites/{site}/nodes`, `/health`, `/uptime`, `/topology`,
  `/checklist`, and `/health/sites`) are built from the heartbeats the site's node holds. On a
  bound install they go through the same forwarder to the data door verbs `site.nodes`,
  `site.health`, `site.uptime`, `site.topology` and `site.checklist` (`read_target.SITE_READS`,
  served by `data_platform.site_reads` and listed in the node's `data_reads`). The node holds
  each to the key's site; a site out of scope is 404 "no such site". This install's own
  heartbeat store is never read on the site's behalf.
- In test mode (`AXIOM_SAMPLE_DATA=1`) every catalog response carries `test_data: true` and the
  test-data note.
- Two rules hold for every chart lane (`/series`, `/figure`, and any table or figure lane after
  them; #1827):
  1. **No whole-record scan unasked.** A read over the readings table always carries a time
     window. `/series` with no window reads at most `MAX_SERIES_POINTS` buckets ending at the
     channels' newest reading, taken from the serving catalogue (`last`), else one index seek. A
     whole-record aggregate (the value range a sweep holds its axis to) is read only when the
     request asks for it (`/figure?hold=true`), and is cached until the site's catalogue revision
     moves. What the catalogue already holds (`rows`, `first`, `last`) is never recomputed from
     readings.
  2. **No blocking call on the event loop.** A data-lane handler that does blocking I/O
     (database, HTTP, files) is a plain `def`, which FastAPI runs on a worker thread, or awaits
     genuinely async calls. Never a blocking call inside `async def`: one slow read would hold
     every request on the server. `webapp/tests/test_no_async_route_blocks.py` enforces it; the
     budget is `webapp/tests/test_chart_lane_latency_budget.py` (a one-day figure over 10 M
     readings under 2 s).

## 11. Dependencies & Install

- `fastapi` + `uvicorn` are a declared optional extra, e.g.
  `pip install axiom-os-lm[serve]` (SRV-050). Base installs stay lean; an
  install that runs the daemon pulls the extra (mirrors the data-platform
  optional-extra pattern).
- **Diagnose (SRV-051):** importing `serve.server` without the extra raises a
  legible message, not a bare `ModuleNotFoundError`:

  ```
  The 'serve' HTTP substrate needs fastapi + uvicorn.
  Install with:  pip install 'axiom-os-lm[serve]'
  (mirrors the extraction-deps install gap)
  ```

  `axi serve` and `axi doctor` surface this as an actionable check rather than
  a traceback.
- On install, `serve` is discovered and the daemon is started when the
  deployment profile calls for it (SRV-052; SEAM — see
  `docs/working/install-scenarios.md`).

**Default auth posture (open question 1).** Proposed: the authz seam is
**on** when the `authz` extension is installed and **off** otherwise — so a
minimal node serves without a hard `authz` dependency, while a governed node
gets authorization on every route with no per-consumer code.

---

## 12. Migration Plan — Legacy stdlib Servers

| Server | Today | Migration |
|---|---|---|
| `signals/serve.py` | `http.server.BaseHTTPRequestHandler` | Re-express handlers as a FastAPI `APIRouter` under `/signals`; register a `MountSpec`; delete the stdlib handler in the same PR (no shim, per `feedback_no_backward_compat_shims`). |
| `classroom/coordinator_server.py` | mid-migration to FastAPI | Complete the FastAPI migration as a router under `/classroom/coordinator`; register it; it composes into the one app alongside the existing classroom router. |

The three current FastAPI consumers (`ingest_sink`, `classroom`,
`notifications`) migrate from "own `create_app` + own server" to "export a
`MountSpec`, let `compose_app` run it" — their route handlers are unchanged;
only the wiring moves (SRV-005).

---

## 13. Testing

- **Registry:** register two routers, assert sorted compose order (SRV-006);
  register a colliding prefix, assert `PrefixConflictError` (SRV-004).
- **Compose:** `compose_app()` with the three consumers; assert the route
  table contains `/ingest`, `/classroom`, `/herald` (SRV-005).
- **Runner:** `ThreadedServer(compose_app()).serving()` (existing harness);
  hit one route per consumer; assert 200 + the structured log record + a
  request id (SRV-020).
- **Error envelope:** a route that raises returns the one envelope shape with
  a stable `code` (SRV-021).
- **Authz seam:** inject a stub `AuthzHook` that denies; assert 403 in the
  envelope on an `requires_authz=True` mount and pass-through on a `False`
  mount (SRV-022).
- **Peer-sig seam:** inject a stub `PeerSigHook` (mirroring the gateway's
  stub verifier in `vega/federation` tests); assert 401 on bad signature and
  the resolved peer on a good one (SRV-023).
- **Diagnose:** simulate the missing extra; assert the legible message, not a
  bare import error (SRV-051).
- **Manifest discovery:** a fixture extension with a `service` block + `prefix`
  is auto-mounted by `compose_app` without a programmatic `register` call
  (SRV-003).

---

## 14. Decision: consolidate under one engine

**DECIDED (2026-06-26):** all Axiom HTTP serving consolidates under this single
engine — there is no second bespoke server. The existing `cmd noun="serve"`
chat HTTP API folds into a `/chat` mounted router (resolves former Q2). Default
authz posture is **on-when-`authz`-installed** (resolves former Q1). The value
(one place for auth/audit/logging/TLS, federation gets its substrate, one
operational surface) is judged to outweigh the cons below, which the design
must actively mitigate rather than ignore.

### 14.1 Noteworthy cons → mitigations (load-bearing)

| Con (of one engine) | Mitigation (required, not optional) |
|---|---|
| **Coupled blast radius** — one bad router crashes everything it co-serves | **Per-mount fault isolation**: a mount that fails to import or raises at mount-time is logged + **skipped**, never aborts `compose_app`; a runtime error inside one mount returns *its* error envelope and never propagates to siblings. Health endpoint reports per-mount up/down. |
| **Conflated trust zones** — internal + peer-facing + EC-sensitive traffic on one socket/posture | **Per-mount `bind`/`trust_zone`**: loopback-only mounts bind on a separate socket from LAN/peer-facing ones; auth posture is per-mount. EC-sensitive surfaces never share a bind with public ones. (Load-bearing given the export-control posture.) |
| **Coupled deploy / restart cadence** | **`deployment_profile`**: an extension may run on its own process/port (`server (isolated)`) for independent release/restart while still using the shared primitive + registry. |
| **Dependency weight on headless installs** | serve is a `core` **library** always present, but the **running daemon + fastapi/uvicorn** are gated by `deployment_profile` + installed consumers; CLI-only installs pay nothing. |
| **Resource contention** (one worker pool for hot + cold paths) | Hot/cold paths that need isolation use a separate `server (isolated)` process (e.g. bulk ingest vs. interactive chat); documented as the scaling lever. |

## 15. Open Questions (remaining)

1. Per-prefix middleware overrides beyond `requires_authz` (richer per-mount
   policy) — deferred; `MountSpec.requires_authz` is the minimal version.
2. `server (isolated)` profile: shared registry + subset mount (default) vs.
   private registry.
3. Request-id propagation across the federation hop (likely yes; deferred with
   the A2A build).

---

## Cross-references / docs to update

These docs should reference the `serve` extension; none are modified by this spec.

| Doc | Should reference `serve` for |
|---|---|
| `prd-data-platform.md` | IngestSink (`POST /ingest`) mounts on `serve` instead of running its own app/port |
| `adr-079` (§8.4.1) | The ingest endpoint transport is decoupled — `serve` is the transport, ingest is the router |
| `spec-federation.md` | The §2.1 "A2A Server" rides the `serve` substrate (router registry mount + peer-sig middleware → federation verifier) |
| `adr-049` | PLINTH status/heartbeat served via the one composed `serve` process |
| `adr-031` | `serve` as the exemplar of extension self-containment for a `core` service + cmd |
| `spec-aeos-0.1.md` | `serve` as the canonical `service` (composed HTTP app) + `cmd` (`axi serve`) example; the `prefix` field on a `service` block |
| `docs/working/install-scenarios.md` | `serve` discovered + started on install per the deployment profile; the serve extra + diagnose |
| Conversational-agents-in-channels epic | The chat/channel HTTP API mounts on `serve` (inbound channel webhooks + agent-reply API) |
