# ADR-20261204-1923: Event families are registered, owned and scoped, and are retired, never deleted

<!-- Filename: docs/adrs/adr-20261204-1923-event-families-are-registered-owned-scoped-and-retired-never-deleted.md -->

**Status:** Proposed (2026-12-04). Not accepted. Nothing is built yet.
**Extends:** [ADR-20261204-1902](adr-20261204-1902-timeline-events-are-an-axiom-primitive-and-a-domain-brings-only-config.md) (timeline events; its D5 says Axiom keeps any number of families and leaves their management to this ADR).
**Related:** [ADR-254](adr-254-one-switchboard-features-functions-and-flags-are-one-registry.md) (one registry for what a node offers), [ADR-305](adr-305-every-kind-of-state-declares-one-authority-and-a-resolver-says-where-it-lives.md) (every kind of state declares its authority), [ADR-210](adr-210-a-feature-flag-is-declared-by-its-extension-and-resolved-default-env-node-account-user.md) (declared by the extension, resolved by layer), `charts/role_groups.py` (a chart group's `kind` and `visibility`, which families copy).

## Context

ADR-20261204-1902 makes an **event family** (one source plus one mapping of its kinds to display roles) the unit a chart shows as a layer, and says the system keeps any number of them while a chart applies at most two at a time. It deliberately left open how families come to exist, who may change them, and what happens to a chart or a shared link when a family changes or goes away.

That has to be settled before the first family ships, because a family is named in three durable places: a chart group's config (its default layers), a person's saved view, and page links people have already sent. A family that can be renamed or deleted freely breaks all three silently.

## Decision

Families live in one registry on the node. Each has a stable id, one owner, a scope and a lifecycle. Its owner changes it through one door; it is retired, never deleted, so every place that names it keeps resolving.

### D1. Identity

A family's id is `<owner>.<name>`, lower case, for example `axiom.node_events` or `<extension>.<name>`. The id never changes. Its **title** (what a reader sees, in the layer menu and at the ribbon's edge) may change freely, and every surface shows the current title.

### D2. Three ways a family comes to exist

| Origin | Declared in | Changed by |
|---|---|---|
| **Extension** | the extension's manifest, as it declares its features (ADR-210) | a release of that extension only |
| **Site** | the site's config, beside its chart groups | that site's admins, through the registry door (D5) |
| **Person** | not yet: a person's own events (tags, comments on a stretch of a chart) are a later feature (ADR-20261204-1902, Q4) | — |

An extension family is the default for a domain. A site family is how a site adds its own without a release. The same id cannot be declared twice; the second declaration is refused with the first one's origin named.

### D3. Scope and visibility

A family states the scope its events can apply to (site, and optionally feeds or chart groups) and its **visibility**, copied from chart groups: `shown` (offered in layer menus and to chat), or `hidden` (resolvable by id, offered nowhere). Visibility is how a family is staged before it is shown.

A layer menu lists the `shown` families whose scope matches the chart group, and access to a family's events follows the source's own gold labels; a family never widens what a reader may read.

### D4. Lifecycle: active, then retired

A family is `active` or `retired`. Retiring is the only way a family stops being offered:

- a retired family leaves every layer menu and is no longer a default for new views;
- a chart group, saved view or page link that names it still opens, without that layer, and says once that the family was retired, when, and by whom;
- its events stay readable through queries for as long as its source keeps them.

There is no delete. An id is never reused, even after retirement, so an old link can never pick up a different family's events.

### D5. One door for changes, with a record

Every change to a site family (create, retitle, rescope, change visibility, change the mapping, retire, reactivate) goes through the registry's one write path, which requires the site admin role, records who changed what and when (the audit trail), and refuses a change that would break the contract of ADR-20261204-1902 D2 or map a kind to a role outside D3. An extension family is changed only by releasing the extension; the registry refuses edits to it, saying which extension owns it.

A mapping change applies everywhere at once (every chart redraws by the new roles); the record keeps the previous mapping, so a reader can see that a kind was re-mapped and when.

### D6. Where it lives

Under ADR-305, the registry is per-site state whose home is the site node; other installs read through to it. Extension families are read from installed manifests and merged into the same registry at start, so one lookup answers for both.

### D7. How people and tools reach it

- **Layer menu** on every chart group (ADR-20261204-1902 D5): add or remove a family, two at most.
- **Admin page** for a site: list families, their origin, scope, visibility, state and last change; create and edit site families; retire and reactivate.
- **CLI and MCP**, under the charts tools: list families, show one with its mapping and history, and the same writes as the admin page, through the same door.
- **Chat** can list families and their kinds and answer which family an event came from; it changes families only through the same tools, with the same role.

## Options considered

- **Families only in config files, no registry.** Simplest. It lost because nothing could list them, the layer menu would have to read every config, and there would be no record of a change or a retirement.
- **Allow delete.** Tidier lists. It lost because a deleted family breaks saved views and sent links without telling anyone, and a reused id would show a different family's events under an old link.
- **Per-person families now.** Asked for as tagging and commenting, but not yet designed (ADR-20261204-1902, Q4). The registry leaves room: a person family would be a third origin with its own provenance.

## Consequences

- A domain ships families as manifest declarations; a site adds its own without a release; neither touches chart code.
- Links and saved views never break when a family is retired, at the cost of retired families staying in the registry for good.
- Follow-up work: the registry and its door, the manifest declaration, the admin page, the CLI and MCP tools, and Axiom's own `axiom.node_events` family as the first registered family.
