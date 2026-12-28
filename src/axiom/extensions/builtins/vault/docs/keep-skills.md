# KEEP — skill surface

**Status:** living document · **Owner:** Benjamin Booth
**Related:** ADR-218 (one component, one noun), ADR-055 (KEEP as Steward +
Governor), ADR-056 (CLI verbs are thin wrappers over skill functions),
`secrets/docs/decisions/adr-001-secrets-vs-keep.md` (the API boundary), ADR-076
(personal credential fabric)

---

## The boundary, first

ADR-218 made the vault one component, owned by KEEP, under one noun
(`axi vault`). The split ADR-001 (secrets) drew survives *inside* it, as two
modules rather than two extensions:

| | storage module (`axiom.extensions.builtins.secrets`) | lifecycle (`axiom.extensions.builtins.vault`) |
|---|---|---|
| Purpose | operational credentials + rotation mechanics | governance: capabilities, disposition, renewal, sweep, backups |
| API | `get / put / delete / lease / rotate` | `mint / present / revoke / audit` |

Both read one credential index (`vault.index.CredentialIndex`), so `list`,
`resolve` and `audit` cannot disagree about a credential's host or health.

Every skill below observes one rule: **KEEP owns policy; storage owns
mechanism.** KEEP asserts that credentials are managed, that rotations took
effect, that posture never silently weakened. It does not scan filesystems or
talk to vendor APIs — it asks the storage module to, and decides what the
answer means.

The `axi secrets` noun and the `secrets.*` skill names are deprecated aliases
for one release (MCP names removed in v0.71.0, the CLI noun in v0.72.0).

## Why these skills exist

Each one is here because something failed on 2026-08-18/19, not because it
seemed prudent. The pattern across all of them: **the managed system was
healthy, and the thing outside it was not.**

---

## Implemented

### `vault.sweep` — is anything unmanaged?

Calls `vault.discover` and escalates. Unmanaged material makes the sweep
**fail**, so a heartbeat that finds a loose credential is visibly not-ok rather
than a line in a log.

> **The incident.** Six vendor tokens lived in git remote URLs on a deployed node — one of
> them group-scoped with Owner role and full API scope. `axi vault
> audit` reported a clean bill the entire time, correctly: the store had never
> heard of them, so no cadence applied and no expiry audit saw them.

Runs on KEEP's heartbeat (hourly). Unmanaged credential material is a standing
condition rather than an event, so the cadence is set to notice within a working
day without re-paging the same finding every few minutes.

### `vault.exposed` on the web sign-in key — telling KEEP is enough

**Extends:** ADR-155 (an agent may contain a leak: this is `contain`), ADR-095
(rotation strategy layer: a provider-native kind), ADR-085 (ES256 sign-in keys,
retired keys verify during rotation), ADR-276 (agent-to-agent messages are data
behind a gate).

> **The incident.** Part of a node's web sign-in signing key appeared in an agent
> transcript. The node also loaded the key from a plaintext env file, so a
> rotation in the vault would not have reached the serving process; and the key
> had no rotation of its own, so `vault exposed` fell through to the guided
> provider and asked for a person to paste a replacement.

**The pair.** The vault holds `webauth-signing-key` (the active key, a PKCS8
PEM) and `webauth-retired-keys` (a JSON array of `{pem, kid, retire_after}`;
a bare PEM from before this change reads as undated). Names live in
`axiom.webauth.rotation`.

**Rotation** (`secrets/skills/rotate_webauth.py` over
`axiom.webauth.rotation.rotate_signing_key`). `vault rotate` and `vault exposed`
dispatch `webauth-signing-key` to the provider kind `webauth-signing-key` with
no metadata needed. It mints a key of the same type (ES256, P-256), appends the
old active key to the retired set with `retire_after = now + overlap`, drops
retired keys past their time (an undated one gets the same window instead of
living forever), writes the retired set first and the active key second, and
reads both back. It runs inside `guarded_act` (agent `keep`, op class
`secrets.rotate`): journaled, pausable, key ids and times only, never a key.
`--value` is refused: the node mints this key.

**The window** defaults to the longest sign-in lifetime the webauth
configuration allows: the largest of the browser session
(`DEFAULT_SESSION_TTL`), "remember me" (`REMEMBER_SESSION_TTL`), the access
token (`ACCESS_TOKEN_EXPIRE_MINUTES`) and the refresh token
(`REFRESH_TOKEN_EXPIRE_DAYS`); 30 days with the shipped settings. A session
signed a second before the rotation therefore verifies until it would have
expired anyway, and nobody is signed out. `--overlap 0` retires the old key at
once and ends its sessions; it is the operator's choice, never the default.
A caller that mints tokens with an explicit longer lifetime (an OAuth grant's
`lifetime`) is not covered by the default and should pass `--overlap`.

**Pickup without a restart** (`axiom.webauth.keys`). A serving process loads
the pair from the vault and, at most every `WEBAUTH_KEY_RECHECK_SECONDS`
(default 30), compares the credential index's fingerprint and update time for
both entries, opening no value; on a change it reloads. New tokens carry the
new `kid`; tokens signed by a retired key verify until its `retire_after`, after
which `KeyStore.get` refuses it and it leaves the JWKS, reload or not. At
start-up a deployed process (`ENVIRONMENT` not `development`/`test`) that
cannot read the vault refuses to start, as before; a vault lost later leaves
the loaded keys serving and logs a warning. `WEBAUTH_SIGNING_KEY` in the
environment still pins the key, and the process warns that it shadows the
vault: move the node to vault-only (runbook:
`docs/runbooks/web-sign-in-keys-vault-only.md`).

**KEEP is the actor.** A breach report reaches KEEP three ways, all the same
delegated turn (`axiom.agents.delegation`): a person's `axi agents ask keep`,
an agent's `axiom_agents__ask` with agent KEEP, and a peer's message to
`@keep:<context>` over the agent-to-agent seam, which `vault.peer_reports`
answers every two minutes (schedule `vault_peer_reports`; with no peer provider
selected it reads nothing). KEEP's manifest declares:

- `preapproved = ["vault.exposed"]` with `preapproved_because` citing ADR-155.
  The delegated turn's approval policy is a `StandingApprovalPolicy` that
  approves exactly that tool and refuses every other write, as the default
  headless policy does. Each use is journaled to the action ledger as op class
  `approval.standing` with the credential name, the surface and the reason.
- `redacts_secrets = true`. The request is passed through
  `axiom.infra.secret_scan.redact_values` (private-key blocks, known token
  formats, long mixed-case key-encoding runs) before KEEP's model reads it,
  and the answer before anyone does. KEEP never sees the value it is told
  about, so it cannot repeat it.

A peer's text arrives inside the seam's `<peer-content>` block as data. The
gate decides whether that peer may message the node at all, and only
`vault.exposed` is pre-approved, so the worst a hostile report can do is cause
a rotation, which signs nobody out. ADR-155 §4's per-credential
`agent_rotation = deny` and the site authority ladder are not enforced yet;
until they are, this standing approval is the site's `contain` decision for
KEEP.

---

## Proposed

Ordered by how much each would have saved on the night that produced them.

### `vault.adopt` — bring discovered material under management

One operation for what is currently four manual steps: store the value, remove
the literal from where it was found, rewire the consumer through the credential
helper, and arm rotation.

> **The incident.** Adopting a single token by hand meant rotating it, vaulting
> it, cleaning the remote URL, writing a credential file, and verifying fetch —
> five commands across two machines, any of which could be half-done. A
> half-adopted credential is worse than an unadopted one: it looks managed.

Generalised deliberately: the *consumer rewiring* step is provider-specific
(git credential helper, env file, unit drop-in), so adoption dispatches on the
probe that found it. The probe registry already knows the location kind.

### `vault.rotation.armed` — does every managed credential have a lifecycle?

Assert that each stored credential has a rotation provider and a cadence.
Report the ones that do not.

> **The incident.** One stored credential was armed for autonomous 30-day
> rotation. A group-scoped Owner token for the same host was not armed at all. Nothing compared them, so
> the difference was invisible until someone looked by hand.

### `vault.posture.no_regression` — did a lifecycle operation weaken anything?

After any rotation, compare before and after across **every** posture axis and
refuse a silent downgrade: expiry shortened, scope broadened, role escalated,
assurance lowered.

> **The incident.** One vendor's rotate endpoint defaults to a **7-day** expiry. A
> token expiring 2027-01-14 was rotated and came back expiring in a week — a
> five-month downgrade, returned silently in a success response, which would
> have broken a deployed node's clone the following week.

This is the most generalised of the set on purpose. The specific bug was expiry,
but the rule is *a lifecycle operation must not change posture without saying
so* — and scope-broadening on rotation is the same failure in the dangerous
direction.

### `vault.revocation.proof` — did the revocation actually take?

After rotating, prove the prior value no longer authenticates, via a
provider-supplied probe. A rotation that mints a new credential without
invalidating the old one looks identical to one that did.

> **The incident.** The old value was confirmed dead only because a `git fetch`
> was observed to break. Nothing automated that check, so "rotated" and
> "rotated and revoked" were indistinguishable in the record.

### `vault.consumer.map` — who uses this credential?

Given a managed credential, list every location that references it — so a
rotation knows what it is about to break.

Not a new mechanism: it is `vault.discover` indexed the other way. The scan
that answers "what is unmanaged?" (fingerprints absent from the store) answers
"who consumes X?" (fingerprints equal to X's) from the same evidence.

> **The incident.** An Owner-scoped group token was rotated without knowing
> every consumer. It happened to be one clone. That was luck, not method.

---

## Design rules these share

**Findings carry fingerprints, never values.** A truncated digest is enough to
recognise the same credential in two places and match it against the store, and
useless to anyone who obtains it — so a KEEP report is safe to paste into a
ticket.

**Verification is a first-class operation.** Three of the five proposed skills
(`rotation.armed`, `posture.no_regression`, `revocation.proof`) do nothing but
check that a previous operation actually took effect. That is the same gap as a
deploy path that fetched happily while the node ran five-week-old code: the
absence of comparison, not the absence of capability.

**Escalate, do not merely report.** A sweep that returns 0 on a finding trains
people to ignore it.
