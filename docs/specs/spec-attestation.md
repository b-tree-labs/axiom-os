# Spec: Attestation

**Owner:** Axiom platform • **Status:** Phase A built; Phase B in progress (confirmation core built); Phases C–F designed • **Last updated:** 2026-09-30
**PRD:** [prd-attestation.md](../prds/prd-attestation.md) • **Key ADRs:** [142](../adrs/adr-142-attestation-is-the-record-of-accountable-human-acts.md), [143](../adrs/adr-143-attestations-are-signed-into-a-verifiable-chain.md), [144](../adrs/adr-144-a-person-confirms-exactly-what-is-recorded.md), [145](../adrs/adr-145-voice-stays-on-site-and-a-spoken-answer-signs.md), [146](../adrs/adr-146-signing-from-the-browser.md), [147](../adrs/adr-147-surfaces-receive-live-updates-over-sse.md), [150](../adrs/adr-150-an-attestation-record-is-kept-in-a-logbook.md) (logbook, not book); builds on [052](../adrs/adr-052-database-tenancy-schema-per-extension.md) (schema per extension), [114](../adrs/adr-114-mcp-authority-enforcement.md), [123](../adrs/adr-123-receipts-surface-architecture.md), [126](../adrs/adr-126-typed-decision-receipts.md), [135](../adrs/adr-135-graduated-autonomy.md)

## Overview

`attest` is a builtin Axiom extension. It owns the schema for attestations,
drafts, confirmations, obligations and anchors. It exposes:

- the Python SDK `axiom.attest`;
- the HTTP API `/api/v1/attest`;
- the CLI noun `axi log` (ADR-243; the old `axi attest` forwards to it until v0.72.0);
- read-only and draft-only MCP tools;
- an SSE stream per logbook.

Extensions declare **logbooks**. The platform ships three platform logbooks
(approvals, case decisions, data declarations). Tenant extensions add their
own; a consumer's operations log is the first.

![Surfaces: the appkit logbook view and the axi CLI write to Drafts; voice capture sends audio to the site speech service, whose transcript reaches Drafts. Logbooks (approvals, case decisions, declarations, tenant logbooks) declare entries. In the attest extension, Drafts lead to Confirmation, Signing, and a chain per site and logbook. Signing uses a webgate grant and sends a digest to key custody. The chain feeds anchors with a Merkle root, and anchors are registered as receipts. The chain and obligations publish to the bus and SSE, which send live updates to the logbook view.](../assets/diagrams/attestation-components.png)

*Figure: How an attestation moves from a surface to a signed chain. Source: `scripts/diagrams/attestation_diagrams.py`.*

## Contracts

### Attestation record

| Field | Type | Notes |
|---|---|---|
| `site_id` | text | From the credential; chain partition |
| `logbook` | text | Logbook id, e.g. `operations_log`. One bus token, `[a-z0-9_]+`, unique per node; the owning extension is recorded in the logbook registry |
| `seq` | bigint | Gapless per (site, logbook) |
| `attestation_id` | uuid | Stable public id |
| `uri` | text | `axiom://attest/sha256:<digest>` (receipt URI form) |
| `display_id` | text | Logbook-formatted, e.g. `1207-017` |
| `kind` | text | `statement`, `supplement`, `retraction`, `reclassification`, `cosign`, `ack`, `seal`, `import`, `import_withdrawal`, `tombstone` (unit LD-6) |
| `meaning` | text | Closed vocabulary (below) |
| `entry_type` | text null | Logbook-declared type (for `statement` / `import`) |
| `logbook_version` | text | Logbook declaration version used to validate |
| `interval` | jsonb null | `{kind: "run", id: "1207"}`, `{kind: "shift", id: …}`, `{kind: "work_order", id: …}` |
| `subjects` | jsonb | `[{kind, ref}]`: `action`, `receipt`, `case`, `declaration`, `sample`, `equipment`, `agent`, … |
| `target` | uuid null | The attestation a supplement, retraction, reclassification, cosign or ack refers to |
| `content` | jsonb | `{title, body, fields}`; fields typed by the logbook; measured quantities in the `axiom.uncertainty` wire form (value as a decimal string, unit, and sources, or an explicit `Unquantified`) |
| `evidence` | jsonb | Presented forms and responses (see Confirmation), pre-fill provenance, attachments by checksum |
| `signer` | jsonb | `{principal, display, kind: "human", authority: {roles, qualifications, grants}}`, snapshotted at signing |
| `assurance` | jsonb | `{posture: "sso" \| "attested", idp, auth_time, amr (includes \"voice\" when speaker verification supplied freshness), voice_score?, fresh_within_met, grant_id, console_id}`: the signer's `PrincipalContext` posture at signing (`axiom.infra.principal`), never `open` or `service` |
| `source` | text | `screen`, `voice`, `cli`, `outbox`, `paper`, `ocr_assisted`, `import`, `notification` |
| `origin` | text | Who proposed it: `human`, `agent:<id>`, `integration:<ext>`, `speech`, `rule` |
| `occurred_at` | timestamptz | Signer-stated; ≤ `recorded_at`. Defaults to `recorded_at`; an earlier time is given on the draft (`occurred_at` on `POST /drafts`, `axi log L new --occurred-at`, `create_draft(occurred_at=)`, migration 0013 `attest_drafts.occurred_at`), refused in the future, before the open interval the type belongs inside, or from software for a type with an observed field; the presented statement carries it (only when given, so no other digest changes) and the brief carries both times (#1813) |
| `recorded_at` | timestamptz | Node clock at chaining |
| `client_submission_id` | uuid | Idempotency |
| `prev_digest` | text | Previous record's digest in this chain; genesis sentinel for `seq = 1` |
| `digest` | text | `sha256(canonical(record without signatures))` |
| `node_sig` | jsonb | `{key_id, alg: "ed25519", sig}` |
| `personal_sig` | jsonb null | `{key_id, alg, sig}` when the logbook requires `personal_key` (the `attested` posture's key or a passkey) |

**Meanings:** `authored`, `observed`, `performed`, `verified`, `approved`,
`rejected`, `decided`, `corrected`, `retracted`, `reclassified`,
`acknowledged`, `relieved`, `delegated`, `revoked`, `sealed`, `reviewed`, `imported`. A logbook
restricts which meanings each entry type may carry. Adding a meaning to the
vocabulary is a platform change with its own ADR. `imported` (ADR-262) is carried only
by a record of kind `import`; no entry type may declare it and nothing signed carries it.
`reviewed` (ADR-274) is a review of a range of another log's records, signed only on a live
reviewer grant for that log.

### Canonical form

- JSON, UTF-8, keys sorted lexicographically by code point, no insignificant
  whitespace.
- Timestamps: RFC 3339 UTC, exactly six fractional digits, `Z`.
- Quantities: decimal strings as entered (`"950"`, `"31.20"`). No floats
  anywhere in signed content; the canonicaliser refuses a float.
- `null` members are included explicitly. Absent optional members are
  omitted.
- Strings are NFC-normalised before signing.
- The digest covers every field except `digest`, `node_sig` and
  `personal_sig`.

The reference implementation is `axiom.attest.canonical`. The evidence-package
`verify.py` re-implements it independently, and the two are tested against a
shared vector file.

### Node signature

The node does not sign the digest bare. It signs the ASCII prefix
`axiom/attest/v1\n` followed by the 32 raw digest bytes (not the hex text).
The prefix separates attestation signatures from anything else the node
identity key signs, so a signature taken from another protocol can never be
replayed as a record signature. A future change to the canonical form or the
signed message takes a new prefix (`v2`), and verifiers select the rule by it.

`verify.py` (`axiom.attest.tools.verify`) imports only the Python standard
library. It carries its own Ed25519 verifier (the verification half of the
RFC 8032 §6 reference code), so a recipient can check a package with a bare
interpreter and the node's public keys. It is slow and not constant-time,
which is acceptable for verifying public data; it never signs.

```text
python verify.py records.jsonl --keys keys.json [--start-seq N --start-prev HEX]
```

It stops at the first broken record and names the reason: `seq_gap`,
`prev_mismatch`, `digest_mismatch`, `unknown_key`, `bad_signature` or
`malformed`. `--start-seq` and `--start-prev` begin the walk from an anchor,
so a package can cover a range rather than the whole chain.

### Logbook declaration

An extension declares a logbook in its manifest and ships a logbook file:

```toml
# axiom-extension.toml (excerpt)
[[extension.provides]]
kind = "logbook"
id = "operations_log"
file = "logbook/operations_log.toml"
display = "Operations Log"
```

The node loads every logbook declared by an extension in its extension
directories (`axiom.extensions.discovery.get_extension_dirs`): project, user,
installed packages, then Axiom's builtins — the same list every other
extension kind is found in. An extension in an earlier directory overrides one
of the same name in a later one, so an override is not a second declaration;
two different extensions declaring one id refuse at load.

```toml
# logbook/operations_log.toml (excerpt)
[logbook]
id = "operations_log"
version = "1"
display = "Operations Log"
retention = { live_days = 730, archive = "site" }   # add class, delete_after_days and
                                                    # tombstone_by to allow deletion (LD-6)
assurance = { posture = "sso" }            # default for every type

[interval.run]
opens = ["STARTUP"]
closes = ["SHUTDOWN", "UNPLANNED_SHUTDOWN"]
number = { format = "integer", seed_from_site = true }

[[type]]
id = "ROUND_CHECK"
meanings = ["performed"]
requires_interval = "run"
roles = ["operator", "senior_operator"]
fields = [
  { id = "readings", type = "readings", from_site = "instruments", observe = true },
  { id = "walkdown", type = "attest_checkbox", label = "Physical walkdown performed", required = true },
]
confirm = { modalities_any = ["screen", "voice"] }
voice = { phrases = ["round check", "thirty minute check"] }

[[type]]
id = "STARTUP_CHECKLIST"
meanings = ["performed"]
roles = ["operator", "senior_operator"]
cosign = { roles = ["senior_operator"], assurance = { posture = "sso", fresh_within = "5m" } }

[[obligation]]
id = "round_check_cadence"
type = "ROUND_CHECK"
every = { site_key = "checks.interval_minutes", default = 30 }
warn_before = { site_key = "checks.warn_lead_minutes", default = 5 }
while = "interval.run.open"
notify = ["operator", "senior_operator", "site_manager"]
required = true                    # a miss raises an alarm; false raises a notice only

[[crosscheck]]
field = "readings"
source = "predicate:instrument_value"   # registered by the extension
tolerance_from_site = "instruments.tolerance"

[seal]
by_roles = ["senior_operator"]
assurance = { posture = "sso", fresh_within = "5m" }
boundary = "shift"

[[export]]
id = "daily_log"
template = "templates/daily_log.html"
site_overrides = ["header", "filename"]
```

**Chain partition.** `[logbook] partition = "site"` (the default) keeps one
chain per (site, logbook). A logbook may declare another entity kind, e.g.
`partition = "field"`: each partition value then has its own gapless chain
and its own `seq`, and the daily anchor's Merkle root covers every partition
head. The partition value is part of every record's canonical content.

**Intervals (built).** A logbook's `[interval.<kind>]` names the entry types
that open and close it.
- **Signing:**
  - An opener starts the next numbered interval, and a closer ends the open
    one.
  - `requires_interval = "<kind>"` signs only while that interval is open.
    `"none_open"` signs only while none of the logbook's intervals is.
  - Each record signed under these rules carries `interval = {kind, number}`
    in signed content, plus `event = opened|closed` on the opening and
    closing records.
- **Storage.** `attest_intervals` (migration `0006`) is a projection written
  in the signing transaction. A partial unique index allows one open
  interval per (site, logbook, kind).
- **Numbering** continues from the highest number used. The first interval
  starts from a seed the extension owning the site's configuration
  registers (`intervals.register_seed`), otherwise 1.

**Obligations and the missed-entry alarm (built).**
- **Declaration.** `[[obligation]]` names an entry type, `every` and
  `warn_before` (`{site_key?, default}` in minutes), `while =
  "interval.<kind>.open"`, the `notify` roles, and `required`, which makes a
  miss an alarm; otherwise it is a notice. Site values come through
  `attest.site_settings`.
- **Evaluation.** In an open interval, the next entry is due at the last
  signed entry of that type in the interval (or the interval's opening) plus
  `every`. The state is `ok`, `warn` inside the lead window, or `missed` past
  due. `GET /{logbook}/obligations` and `axi log <log> due` report it.
- **Tick.** `attest.obligations_tick` runs every minute from the schedule.
  - It records each change once in the append-only
    `attest_obligation_events` table (migration `0007`).
  - It publishes `attest.<logbook>.obligation_warn|missed|met`, which the live
    stream forwards as `obligation` events. These carry no id, so they never
    move the resume point.
  - It notifies everyone holding a `notify` role at the site, through
    `SendContext.default()`.
  - When the overdue entry is finally signed, it records `met`. A miss is
    never erased.
  - **Explaining a miss (#1810).** A field of type `obligation_ref` holds the
    `event_id` of a `missed` obligation event of the same log at the same
    site; any other value is refused at draft. `obligations.events()` returns
    each event's `event_id`, and a `missed` event carries `explained_by`: the
    first signed statement whose `obligation_ref` field names it, else null.
    `obligations.misses()` lists the missed events so; `GET
    /{logbook}/obligations` and `attest.obligations` carry them as `misses`.
    The link is read from the signed records; the miss row is not rewritten. A
    seal's `missed_obligation` open item carries the same `explained_by` and
    says "and is explained" in its summary; it stays an open item until met.

**Site inputs at node start (#1799).** An extension declares
`[[extension.provides]] kind = "logbook_inputs"` with `entry = "module:function"`
(and `path` when the module is a file of the extension, not an importable
package). `registry.discover()` calls each such function once per process, after
every logbook loads and so before the first read of any log, with
`registry.Inputs`: `field_source(name, fn)`, `seed(logbook, kind, fn)`,
`settings(fn)` and `presenter(logbook, type, presenter)`, the four public seams
below, so the extension imports nothing else of attest. `field_sources.resolve`,
`site_settings.value` and an interval's next number discover first when nothing
is registered yet, so a fresh process resolves the inputs with no `register`
call by hand. A function that cannot be loaded fails discovery with its name.

**Instruments from the site (built).**
- A `readings` field may declare `from_site = "<source>"`. The extension that
  owns the site's configuration registers that source with
  `attest.field_sources.register(name, fn(site_id) -> [Instrument])`;
  attest never reads site configuration itself.
- Each reading is entered as `"950"` or `{"value": "950", "unit": "kW"}` (at
  the command line, `--field readings.<instrument>=950`, one per instrument,
  #1883) and stored as `{value, unit, uncertainty}`:
  - `value` is the decimal string exactly as read, never a float;
  - `unit` is the instrument's unit. A different unit is refused unless the
    field declares an exact conversion (#1801, decided by the owner
    2026-11-12): `convert = [{ from = "W", to = "kW", factor = "0.001" }]`,
    the factor a positive decimal string. Then the reading keeps the value
    and unit as entered and carries `converted: {value, unit, factor}`
    (decimal arithmetic, never a float) beside it, and the presenter shows
    both ("950 W (0.950 kW)"). An undeclared conversion is refused and names
    the missing declaration. Nothing is inferred between units;
  - `uncertainty` is the instrument's declared uncertainty, or
    `{"kind": "unquantified"}`, never zero.
- An unknown instrument, a non-decimal value or an unregistered source is
  refused.
- **Not taken (#1809).** A readings field that declares `allow_not_taken = true`
  accepts `{"not_taken": true, "reason": "..."}` for an instrument: stored as
  `{not_taken: true, reason, unit}`, never an empty value, and it counts as read.
  The reason is required; a field without the opt-in refuses it; an empty string
  is still not a reading. The default presenter says "Label: not taken (reason)".
- A required readings field cannot be presented until every instrument has
  been read.
- `GET /logbooks/{logbook}` returns each field's resolved `instruments` for the
  session's site, so a form renders one observed input per instrument.

**Field sources.** A field is either observed by the person (`observe = true`)
or **machine-sourced**: `source = "equipment" | "lab" | "import"`. A
machine-sourced value is attached by checksum with its provenance, may be
cross-checked against what the person entered, and is never presented as the
person's observation. The presenter labels it by source.

**Device policy per meaning.** `[[type]] devices = { sign = ["personal",
"tablet", "kiosk"] }` declares which device classes (ADR-146) may sign that
type; the default is every class except `phone`. The signing check refuses a
grant from a device class the type does not allow.

**Presence per type.** `[[type]] presence = "<location id>"` requires the
signing device to be physically at a declared location. Devices are enrolled
with a `location` and a `mobility` (`fixed` | `portable`). A fixed device
proves presence by its enrolment. A portable device proves it per signature
with one of the location's declared proofs:
- a **rotating location code**, derived by the node from a per-location
  secret and a short window, shown on the location's fixed display, and
  scanned or spoken by the signer;
- a proximity beacon;
- a network segment, where the site has one.

The grant binds device id, location and the proof used. The signing check refuses a grant whose device cannot prove the
location (`presence_required`). A phone never satisfies presence unless a site
declares a proximity proof for phones.

**Field flags.**
- `observe = true` means the person must observe and enter the value
  (ADR-144). The API refuses a draft, presentation or surface payload that
  offers a value for it from any source other than the person. A validation
  test renders every registered presenter with a machine-supplied value and
  asserts that value never appears.
- `required` on an obligation sets severity. `true` means a miss is
  `severity = alarm`; `false` means `severity = notice`. Surfaces render
  `AlarmBand` or a notice from that severity.

**Cross-check hook (post-sign) (built, #1816).** For each `[[crosscheck]]`, after a record
is signed, attest calls the extension's registered source for the field's
value at the record's `occurred_at`. It stores a linked system fact:
- `{attestation_id, field, source_value, tolerance, result: agrees | disagrees | not_checked, reason}`.

A source that is stale, faulted or unitless yields `not_checked`, never
`agrees`. A `disagrees` result publishes `attest.<logbook>.crosscheck_disagrees`
and is a brief oversight item. The signed record is never touched.
- **Declaration.** `[[crosscheck]] field, source, tolerance_from_site, tolerance, stale_after`:
  `field` is a declared `quantity`, `number` or `readings` field (once per log); `source` names
  what an extension binds with `Inputs.crosscheck_source(name, fn)` (#1799's seam);
  `tolerance_from_site` is a site setting holding a decimal, or one per instrument of a readings
  field; `tolerance` is the decimal default; `stale_after` (default `5m`) is how old a source's
  value may be at the record's time.
- **The source** is called as `fn(SourceRequest, GoldReader)` and answers a `SourceValue`
  `{value (decimal string or null), unit, as_of, state: ok | stale | faulted, uncertainty}`. It
  reads gold through the `GoldReader` only: the gold verbs `data.series`, `data.aggregate`,
  `data.latest`, `data.show` and `data.table`, through `invoke_capability`, gold tier only
  (ADR-128); a door-only object is refused by the verb.
- **The fact** is one per (record, field), in `attest_crosschecks` (migration `0021`,
  append-only), carrying the log's labels. A readings field's fact holds one `detail` per
  instrument (`instrument`, `entered`, `source_value`, `tolerance`, `result`, `reason`); the
  field is `disagrees` if any instrument disagrees, `not_checked` if any is not checked, else
  `agrees`.
- **Agreement** is `|entered - source| <= tolerance` in decimal arithmetic, after a declared
  conversion only. Each side's uncertainty is carried as stated and never combined here.
- **`not_checked` reasons:** `stale`, `faulted`, `no_value`, `unitless`, `not_a_number`, `unit`
  (no declared conversion), `no_tolerance`, `not_taken`, `unbound`, `source_failed`.
- **When.** After the signing commit, in process, best effort: a failure never fails or undoes
  the signature. The one-minute obligations tick checks any signed statement with a declared
  field and no fact yet (`crosscheck.catch_up`). Only statements are checked; a correction is
  not re-checked yet. No source is called while drafting or presenting.
- **Not built yet:** the oversight brief item for a disagreement.

**Logbook predicates (built, #1816).** `[[predicate]] id, label, source, expects, stale_after,
notify, required`: `expects = "interval.<kind>.open"` names a declared interval the source says
should be open when the predicate holds; `source` is bound with `Inputs.predicate_source(name,
fn)`, called as `fn(site_id, at, GoldReader)` and answering a `PredicateReading {value: true |
false | null, as_of, reason, detail}`. The one-minute obligations tick evaluates each predicate at
each site the node serves (or, with none declared, each site with a chain of the log) and records
a change of state, or of the reason it cannot be known, once in `attest_predicate_events`
(append-only, with the log's labels):
- `discrepancy`: the source says the interval should be open and none is. Published as
  `attest.<logbook>.predicate_discrepancy`, told to the `notify` roles; `required` makes it an
  alarm, otherwise a notice.
- `consistent`: an interval is open, or the source does not expect one (an interval may be open
  while idle, so that is not raised).
- `unknown`: the source is stale, faulted, silent, not bound or failing; never `consistent`.

**Reading the facts.** `GET /{logbook}/crosschecks` (`result`, `attestation_id`) and the skill
`attest.crosschecks` are LD-1 door rows with the records door's check and refusal. They answer the
log's `labels`, its `crosschecks` and each predicate's latest state with `honest_state`
(`unlogged` for a discrepancy, `feed_stale` for unknown, null when consistent) and `words`
("Running with no open run", "Running check cannot run: the source is 14 min old"); a predicate
with no recorded state is not listed. The live stream forwards `crosscheck` and `predicate`
events with no id. `axi log validate` lists each cross-check and predicate with its source and
whether this node binds it, and fails on a source nothing binds.

A logbook file is validated at extension load and by `axi log validate`.
Validation sorts every key into one of three kinds:

- **Enforced now:** the key is checked and acted on.
- **Declared for a later phase:** for example `cosign`, `requires_interval`,
  `voice`, `[[obligation]]`, `[seal]`, a field's `from_site` or
  `source`, and `assurance.personal_key`. These are accepted, so a logbook can be
  written once, and listed in `not_yet_enforced`. `logbook validate`, `logbook list`
  and `GET /logbooks` show that list.
- **Field units and choices** are enforced now. A `quantity` field must name
  its `unit`, and a value without its unit is not a fact. A `choice` field
  lists its `choices`, each once. `unit` on a field that is neither a
  quantity nor a number is refused, and so are `choices` on a field that is
  not a choice.
- **Unknown:** the logbook is refused. A typo such as `rolse` fails; it never
  quietly drops the rule it meant.
Sites override only keys the logbook lists as overridable. Overrides live in the
site's configuration, per the site-configuration convention.

### Platform logbooks

| Logbook | Replaces | Types / meanings |
|---|---|---|
| `approvals` | `Action.decided_by` / `decided_at` as the record of who approved | `ACTION_DECISION`: `approved` / `rejected`; subject `action` |
| `cases` | The human decider inside `CaseVerdict` | `CASE_DECISION`: `decided`; subject `case`; the verdict references the attestation |
| `declarations` | Steward declarations (ADR-042 / ADR-115) | `DECLARATION`: `corrected` / `retracted` / `reclassified`; subject `dataset` / `channel` / `fragment` |
| `autonomy` | Seat promotions and demotions (ADR-135) | `AUTONOMY_CHANGE`: `delegated` / `revoked`; subject `agent` / `seat` |
| `outcomes` | Human observation of outcomes for calibration | `OUTCOME`: `observed`; subject `receipt` / `case` |

### SDK (`axiom.attest`)

```python
from axiom.attest import drafts, confirm, sign, query, verify

d = drafts.create(logbook="operations_log", entry_type="ROUND_CHECK",
                  content={...}, origin="integration:ops_log", for_principal=p)
presentation = confirm.present(d.id, modalities=["screen"])   # digest + rendered forms
confirm.respond(presentation.id, principal=person, answer="sign", via="screen")  # the person's answer
record = sign.sign(presentation_id=presentation.id, principal=person, grant=grant)  # refuses non-human, wrong digest
sign.supplement(target=record.attestation_id, reason="correction", content={...}, grant=g2)
sign.cosign(target=record.attestation_id, grant=g3)
query.records(logbook=..., interval=("run", "1207"), meanings=[...], text="...")
verify.chain(site, logbook, from_seq=None, to_seq=None)    # -> VerifyReport
```

Domain extensions never write the tables directly. The SDK runs in the caller's
process and uses `session_for("attest")`.

### HTTP API (`/api/v1/attest`)

| Method | Path | Purpose |
|---|---|---|
| GET | `/logbooks`, `/logbooks/{logbook}` | Declarations as effective for this site |
| GET/PUT/DELETE | `/drafts[/{id}]` | Draft CRUD; PUT is auto-save |
| POST | `/proposals` | Software proposes a draft for a person: Bearer API key with scope `attest.propose` and a bound site; origin from the key, never the body |
| POST | `/drafts/{id}/present` | Create a presentation: returns digest, rendered forms, speakable text |
| POST | `/presentations/{id}/respond` | `sign` / `hold` / `ask` (R21 anatomy; `ask` carries a correction or question and yields a new presentation); records the response evidence |
| POST | `/sign` | `{presentation_id, grant}` → signed record |
| POST | `/{logbook}/records/{id}/supplement` \| `/retract` \| `/reclassify` \| `/cosign` \| `/ack` | Each goes through present → respond → sign |
| POST | `/{logbook}/seal` | Seal an interval or boundary: `{boundary \| from_seq, to_seq, summary, site?}` drafts the close-out with the computed `covers` and `open_items` |
| GET | `/{logbook}/seal/preview` | The same computation without a draft (`?boundary=…` or `?from_seq=…&to_seq=…`) |
| GET | `/approvals/pending` | The held actions the session's person may decide (all, for an `approver` at the site; none otherwise), after a reconcile |
| GET | `/decisions/{action_id}` | A decided action's decision in words (approvals leave the Log, 2026-11-18): `decision`, `title`, `description`, `asked_by`, `decided_by` and `decided_by_name`, `decided_at`, then `record` (`attestation_id`, `seq`, `capability`, `parameters`, `posture`, `signed_in_at`, `digest`; null for a rule's decision) and `verified` (`ok`, `checked_at`). Readable by anyone with a role at the session's site; 409 `pending` while it waits; 404 otherwise |
| POST | `/approvals/{action_id}/decision` | `{decision: approved \| rejected, reason?}` drafts the person's `ACTION_DECISION`; present, respond and `/sign` with a grant complete it, and the signature moves the action |
| POST | `/gate/approvals/{action_id}/reject` | (A gate route.) Rejects at once, with no confirm card (held card D1): drafts the rejection, presents it, records `sign`, mints the grant from the gate session and signs, in one call; a refusal at any step discards the draft. 401 signed out or a key, 404, 409 `settled`, 403 with the grant's or the signature's `code` (`reauth_required` carries `max_age`). 201 `{decision, decided_by, recorded_at, record}` |
| GET | `/{logbook}/records`, `/{logbook}/records/{id}` | Each record in a list or thread carries `written` (true for an entry written in one step to a plain log, false for a signed one). One keyset page (`limit` ≤ 200, `before_seq`, `after_seq`; filters `entry_type`, `meaning`, `signer`, `from`, `to`, `interval=kind:number`, `q`, all in SQL, AND together, never widening the site; `ETag` and 304); record with thread and proof |
| GET | `/{logbook}/intervals` | Every interval the logbook has run at the site, with its counts, and the gaps between them |
| GET | `/{logbook}/records?field.<id>=…` | The log's declared field filters (ADR-268): `field.<id>` (repeat for any of), `field.<id>.contains`, `field.<id>.gte` / `.lte` with `field.<id>.unit` (for a `datetime`, ISO 8601 instants, a naive one UTC); for a `readings` field one instrument at a time, `field.<id>@<instrument>.gte` / `.lte` with an optional `.unit` the field converts from (the bound is converted exactly into the stored unit); ANDed with every filter above, after the read check; an undeclared field is 400 `filter` naming the log's filters |
| GET | `/{logbook}/filters` | The log's declared filters (label, control, unit and accepted units, `match`, covered types) and, for a choice or an exact-value text, the values this reader may pick from entries at their site (at most 50; `prefix`, `field`); for a `readings` filter, the instruments the field's source lists for their site (`value`, `label`, `unit`; else those readable entries name); for a number or quantity, `range` `{lowest, highest, unit}` of the current values at their site in the declared unit, or null; same check and refusal as `/records`; recorded as `attest.read.filters` |
| GET | `/{logbook}/obligations`, `/{logbook}/misses` | Obligation state and missed facts |
| GET | `/{logbook}/stream` | SSE (ADR-147) |
| POST | `/{logbook}/exports` | Create an evidence package (body: `formats`, `forms`, W3's filters, `include_supplements`); 403 `site` for a session that belongs to another site, 404 for a log the person may not read at their own site |
| POST | `/{logbook}/exports/preview` | The selection's count before a package is made (#1970): the same body and refusals as creating one; returns `selected`, `supplements` (together the package's `counts.selected`) and `total` (the log's entries at the site); writes nothing |
| GET | `/{logbook}/exports/stream` | One view of a selection (`format`: `jsonl`, `text`, `csv`; the export filters as query parameters) streamed as the chain is read (#2182); no package is stored |
| GET | `/{logbook}/exports`, `/exports/{id}`, `/exports/{id}/download` | The log's exports, newest first; one export's metadata; the package zip, streamed |
| POST | `/{logbook}/verify` | Verification report, whole chain or a slice (`from_seq`, `to_seq`) |
| GET | `/{logbook}/crosschecks` | Cross-check results, filterable to disagreements |
| GET | `/{logbook}/reviews/coverage` | Reviewer (e.g. regulator) review coverage per period, last-review date, and records never reviewed |
| POST | `/{logbook}/reviews/prompt` | Notify the standing reviewers that a review is due |

**One refusal per caller (decided 2026-11-12, #1886).** Every read door answers a caller the same
way: no session is 401 `no_session`; a session that belongs to another site, or a node that does
not serve the site named, is 403 `site`, before anything is looked up; a log the person may not
read at their own site, and a record or export that is not at their site, is 404 `not_found`.
A refusal carries `detail` and `code` and nothing else. The end-to-end suite (LB-E2E-A24) checks
it across the records, record, intervals, obligations, verify, stream and export routes.

Grants come from webgate (`POST /gate/grants`), per ADR-146.

### Confirmation contracts

**Presenter** (registered per subject kind or per logbook entry type):

```python
class Presenter(Protocol):
    id: str; version: str
    def render(self, content: Canonical, density: Literal["strip","line","card","page"]) -> str: ...
    def speakable(self, content: Canonical) -> SpeechText: ...   # SSML-lite: <digits>, <unit>, <spell>
    def correctable_fields(self, content: Canonical) -> list[FieldRef]: ...
```

**Modality** plugins: `screen`, `voice`, `notification` (wraps the existing
interactive channels), `kiosk`, `cli`. Each implements `offer(presentation)`
and delivers a `Response {answer, via, transcript?, audio_sha256?,
latency_ms, principal, console_id}`.

**Policy** per logbook entry type and meaning:

| Field | Meaning |
|---|---|
| `modalities_any` / `modalities_all` | Which modalities may / must present |
| `voice_confirm_allowed` | Whether a spoken "confirm" may complete it |
| `timeout` | After which the presentation expires (never confirms) |
| `read_back` | `always`, `on_voice_origin`, `never` |

The response grammar is the platform's single decision anatomy (R21):
**Primary** `sign` · **Hold** `hold` (keep as an unsigned draft) · **Ask** `ask`
(correct or question, scoped to this presentation). There is no fourth
answer; discarding a draft happens in the draft tray. Keyboard: `a`, `h`, `?`.
Spoken synonyms are configured per site, e.g. "confirm" or "affirm" → sign,
"hold" → hold, "correct …" → ask with the spoken correction.

**Evidence stored on the attestation:**

```json
{
  "presented": [
    {"modality": "voice", "presenter": "example.round_check@3", "digest": "…",
     "text": "Round check, run 1 2 0 7. Pressure 4 point 2 bar. …",
     "at": "…"},
    {"modality": "screen", "presenter": "example.round_check@3", "digest": "…",
     "text": "…", "at": "…"}
  ],
  "response": {"answer": "sign", "via": "voice", "transcript": "confirm",
               "audio_sha256": "…", "latency_ms": 1840}
}
```

### Voice contracts

- **Console side (appkit `VoiceCapture`):**
  - wake detector (WebAssembly/ONNX) for the agent's name (the wake word) and
    the site's end phrase;
  - push-to-talk;
  - recorder;
  - states: `idle`, `listening-for-wake`, `oriented` (the agent asked "How
    can I help?" or proposed a verb), `recording`, `transcribing`,
    `reading-back`, `awaiting-answer`.
  Only `recording` and `awaiting-answer` capture audio for transmission, and
  only to the node. The Web Speech recognition layer is disabled.
- **Node side (speech service, a node-profile service):** built on one
  `axiom.speech` module that owns local transcription and synthesis. The
  signals extension's voice-memo extractor, which today imports Whisper
  itself, moves onto the same module, so the platform has one speech stack.
  - `POST /api/v1/speech/transcribe` (audio → text + word timings +
    confidence);
  - `POST /api/v1/speech/synthesize` (speech text → audio);
  - `POST /api/v1/speech/verify` (audio + principal → verified, score), used
    by webgate to mint a signing grant from a spoken "confirm";
  - enrolment per person (`/api/v1/speech/enrol`), stored on site, revocable.
  Local models only.
- **Conversation grammar:** `<agent> <noun> [<verb>] [<kind>] [<content>]`.
  The noun and verb vocabulary is the CLI's; spoken aliases per consumer map
  words to nouns ("ops log" → `ops`). At each incomplete level the agent
  speaks the next question, generated from the vocabulary and the logbook: the
  name alone gets "How can I help?"; a logbook noun gets its default verb as a
  question ("New entry?"); `add` gets the logbook's entry kinds.
- **Logbook voice grammar:** phrase → entry type and field slots (e.g. "power
  {number} bar"). Grammar first; an on-site model is the fallback
  parser, with its output marked `origin = speech` and every slot shown for
  confirmation.
- **Configuration:**

```toml
[voice]
enabled = true
wake_word = "axi"          # the agent's name; a consumer sets its own
noun_aliases = { "operations log" = "operations_log" }
end_phrase = "end entry"
push_to_talk = ["F9"]
retain_audio = "inspection_window"
answer_synonyms = { sign = ["confirm", "affirm"], hold = ["hold", "not now"], ask = ["correct", "correction", "question"] }
```

### Events (bus subjects, via outbox)

Subjects follow the bus grammar (`[a-z0-9_]+` tokens; spec-event-bus §5).
Versioning per subject is not a bus feature, so every payload carries
`schema_version`.

`attest.<logbook>.signed`, `attest.<logbook>.supplemented`, `attest.<logbook>.retracted`,
`attest.<logbook>.cosign_requested`, `attest.<logbook>.cosigned`, `attest.<logbook>.sealed`, `attest.<logbook>.draft_created`
(for the signer's tray), `attest.<logbook>.obligation_due` (fired by the schedule
seam), `attest.<logbook>.obligation_missed`, `attest.<logbook>.obligation_met`,
`attest.presentation.offered` (for modality plugins).

## Design

### Signing

1. The presentation stores the canonical content and its digest.
2. `sign` checks:
   - the grant's principal, digest, logbook, meaning, console and expiry;
   - that the principal's posture is `sso` or `attested` (never `open` or
     `service`), and that it holds the logbook's role or qualification for the
     type and meaning (role bundles, OpenFGA site relations, site scope);
   - that the role the principal signs under is not a platform
     administration role. Node admin, developer and vault custodian are
     excluded from every logbook's signing roles, and holding one never
     widens what a person may sign (ADR-142 rule 8);
   - for fields declared `observe`, that the presentation's provenance shows
     the value came from the person (typed or spoken), not from a source;
   - the logbook's assurance for this meaning: posture floor, `fresh_within`,
     `personal_key`;
   - interval rules;
   - that a confirm response exists for this presentation.
3. In one transaction:
   - lock the chain head for (site, logbook);
   - assign `seq`, `recorded_at`, `prev_digest`;
   - compute `digest`;
   - obtain `node_sig` from key custody;
   - insert the record, update projections (interval state, obligations),
     and write outbox events.
4. If key custody is unavailable, signing fails closed. Drafts and
   presentations survive, and the surface says why.

### Obligations

Obligations are a consumer of the **schedule consumer seam**
(`spec-schedule-consumer-seam.md`); attest does not run its own clock.

1. When an obligation's `while` condition becomes true (e.g. an interval
   opens), attest calls `register_slot` for the first due window, with
   `metadata = {logbook, obligation, interval}`. It also calls
   `register_cadence` for a one-shot firing at the slot's end, with
   `on_fire = attest.<logbook>.obligation_due`.
2. A signed record that satisfies the obligation calls `record_actual` on the
   open slot and registers the next slot and firing from the record's
   `occurred_at`.
3. When `obligation_due` fires and `slot_status` shows no actual, attest
   writes a `miss` fact and publishes `attest.<logbook>.obligation_missed`.
   The next satisfying record publishes `obligation_met`, and the miss keeps
   its duration.
4. When the condition becomes false (the interval closes), the open slot is
   cancelled.

Planned-versus-actual therefore lives in PULSE, where scheduling analytics
already look. PULSE's idempotent single-node firing and misfire handling
give restart back-fill; a miss detected late records `detected_late_by`.

The logbook's `notify` list resolves through the notifications extension
(`notifications.alert`). Misses are also an oversight source (see Harness
integration). Conditions available to logbooks:

- `interval.<kind>.open`;
- a logbook-supplied predicate registered by the extension, e.g. "equipment
  running" from telemetry, which must report `unknown` rather than `false` when
  its data is stale. Predicates and their discrepancy facts are built (#1816, see "Logbook
  predicates"); an obligation conditioned on one is not yet.

**Event-triggered obligations.** Beside cadence obligations (`every` + `while`),
a logbook may declare `within = "7d"` + `after = "<event subject or predicate>"`:
an entry of the type is due within the window after the event, e.g. an
application record within seven days of a task being marked completed. attest
subscribes to the event, calls `register_slot` for the window on each
occurrence, and closes the slot with `record_actual` when a satisfying record
names the triggering event. Both kinds use the same seam, miss facts and
severity.

### Continuous review (the inverted audit)

A reviewer, for example an external inspector, holds a time-boxed read grant for
one log (ADR-274, #1817): the log role `reviewer`, granted with
`axi log role grant @p:site reviewer --log L --until DATE`, recorded with its issuer, listed and
revoked through `axi grant` as a `read` grant and swept by KEEP. A gate key for a reviewer outside
the site's sign-in is issued the same way, with an end and its issuer:
`axi gate issue api-key --principal @p:site --scope attest:read --until DATE` (#2243). The one check (LD-1) reads it on
every read: while it is live the holder reads L, and only L; once it expires or is revoked every
door answers as for no grant. Reviews happen continuously instead of in a pre-inspection scramble:

- **A review is an attestation.** It is signed in a reviews log (example:
  `docs/guides/examples/reviews_log`) with meaning `reviewed` (ADR-274), only on a live
  reviewer grant for the log it names. Its fields name the log reviewed (`logbook`) and the range
  examined (`from_seq`, `to_seq`; none covers every record signed before it), and its finding.
- **Coverage is visible.** `GET /api/v1/attest/<logbook>/reviews/coverage` (door
  `attest.http.reviews_coverage`; skill `attest.reviews_coverage`) returns the number of reviews,
  the last review, the records reviewed, the ranges never reviewed, and the same per month. A
  review counts only when the caller may read the reviews log that holds it. A review whose thread
  holds a record meaning `retracted` does not count (`retracted` gives how many were dropped), and
  a `correction` supplement restates its `logbook`, `from_seq` and `to_seq`, the last record in
  the thread that states a field winning, as for every corrected value (#2243). The site sees it, so the site can drive the audit ("no
  review in three months") rather than wait for it.
- **Nothing is assembled.** A reviewer exports evidence packages at any time,
  and access and exports are audited.

### Harness integration

- **Approval gate.** As built (logbook unit X3; design note
  `docs/working/design-note-x3-approvals.md`, approved 2026-11-12):
  - The `approvals` log (`attest/logbooks/approvals.toml`, declared in the attest manifest) has
    one type, `ACTION_DECISION`, meanings `approved` and `rejected`, role `approver`, posture
    `sso`, `fresh_within` 5 minutes, devices personal, kiosk and tablet; fields `action_id`,
    `action_name`, `reason` (why it was held) and `summary` (its parameters, secret-shaped values
    hidden by the audit chain's rule). Its subject is `{kind: "action", value: <action id>}`.
  - A held action is shown in plain words (#1876, #1881). `GET /approvals/pending` sends, beside
    `action_id`, `name`, `reason`, `created_at`, `requested_by`, `decide` and `reject` (the gate address that rejects it at once): `title` (the action
    in plain words), `description` ("what will happen"), `consequence` (the ADR-134 harm class:
    `harm`, `loss`, `waste` or `noise`), `summary` and `uses_stored_credential`. The words are the
    new `Action.title`, `description` and `consequence`, written when the action is held: the
    dispatch chokepoint fills them from the capability's declaration (`plain_words`: the first
    sentence of its description, the rest of it or its long description, and a declared
    consequence or the one its `risk` implies: destructive `loss`, reversible-write `waste`, read
    `noise`; `harm` only by declaration). An action held without them gets them from its
    capability at read time; a capability that declares nothing gets `null`s, never invented
    words. `summary` (on the card and in the decision draft) leaves every secret-shaped parameter
    out entirely, never naming it, and `uses_stored_credential` is true only when one was there
    (SBD-A21). The `approval.pending` skill (CLI, MCP, chat) carries the same fields and the same
    parameters.
  - The flag `approvals_signed` (attest manifest, default `off`) switches it on. With it off,
    every path behaves as before. With it on, `approval.approve` / `reject` go through the seam
    `axiom.infra.orchestrator.decisions`, which the attest extension fills when it binds, so
    `infra` imports no extension; nothing moves an action but a person's signed decision.
  - The gate moves on the signed record (`ApprovalGate.decide_attested`): it checks the log, the
    type, the meaning, the subject and that the signer is a person, sets `decided_by` to the
    signer's handle and the new `Action.attestation_id` to the record's id, is idempotent on that
    id, and refuses a different record on a settled action. `decided_by` stays a name because
    its readers show it as one.
  - Before the signature, the action must still be pending and its name and parameters those
    the card showed; otherwise the person presents again. After the commit the gate moves; if
    that step is lost, `approvals.reconcile` (run by `GET /approvals/pending`) moves it.
  - **Reject at once** (held card D1, 2026-11-13). Rejecting is safe to undo (the agent may ask
    again; DC-10), so the web card rejects with one press, without the confirm card:
    `POST /gate/approvals/{action_id}/reject`. It is the same signed `ACTION_DECISION`
    (meaning `rejected`) the card's path makes, by the same steps run server-side in one call, so
    there is one approvals chain and one way an action moves. It is a gate route and reads only the
    session cookie, never a key (ADR-262); the type's `fresh_within` still applies, so a stale
    sign-in answers `reauth_required` and nothing is left open. Approving still goes through the
    confirm card.
  - Automatic approvals record `rule:<id>` (a read is `rule:read_only`) and create no
    attestation. The machine default `@gate:auto` is removed; records stored with it still load
    and read as automatic (`is_automatic`).
  - The CLI-only restriction on approve/reject stays (`("cli", "skill_md")`); there is no agent
    path, and the seam refuses a caller that is not a person at the CLI prompt. Because
    `ACTION_DECISION` declares a freshness window, the CLI cannot sign it (no CLI path carries
    a sign-in time): `axi approve ok|no` with the flag on decides nothing and names the card.
    The web path is the signing grant.
  - The email or SMS token and the channel button cannot carry a signature: with the flag on
    they are spent, decide nothing and point to the card.
  - Not changed in X3: `chat/plan_apply.approve_in_person` and the lander's approver list keep
    deciding directly (follow-up issue routes them through the seam). A requester may approve
    their own action until #1549 settles who requested it.
- **Case verdicts.** A human `CaseVerdict` carries `attestation_id`. Verdicts
  by models or rules are unchanged.
- **Declarations.** The declaring half of the steward thread signs in
  `declarations`. The executor re-derives from signed declarations only.
- **Agent links.** As built (logbook unit X4; design note
  `docs/working/design-note-x4-ledger-links.md`, approved 2026-11-12):
  - "The action ledger" is `axiom.policy.action_ledger.ActionLedger` (what `audit.actions` and
    `axiom_audit__actions` read). `record_action(..., authorised_by=)` puts the key in a record
    only when given, and `_RECORD_FIELDS` is unchanged, so the HMAC body of every record written
    before it is unchanged and old chains still verify; editing `authorised_by` breaks the
    chain. SQL gains a nullable, indexed `authorised_by` column, added to an existing table in
    place.
  - Two writers only. `ActionRunner.run_approved` writes one record per run of an action with an
    `attestation_id` (`op_class = "approval.run"`, `candidate` = the action id,
    `guards = ["approval"]`, `outcome` proceeded or failed), after checking through the decision
    seam that the record exists, is in `approvals` and has this action as its subject.
    `record_guard_decision` copies a consumer's `AgentAction.metadata["authorised_by"]`. An
    action that runs outside the runner (the lander) gets no link (owner decision, 2026-11-12).
  - Reads: `audit.actions --authorised-by ID`; `service.links(id)` (`{actions, subjects}`),
    returned as `links` by `GET /{logbook}/records/{id}` and `attest.show`. An unreadable
    ledger gives an empty list.
  - `subjects` admits `action`, `artifact` (`sha256:<64 hex>`), `ref` (`<name>@<version>`) and
    `run`, each with an optional PROV `role` (`used`, `generated`, `derived_from`,
    `attributed_to`). Nothing writes a provenance record yet: the word for a system's
    signature, its key and the model-custody log are open on Axiom #1732.
  - GUARD owns the `attest` namespace (owner decision, 2026-11-12): every `axiom_attest__*` tool
    carries `[GUARD]`, and GUARD reads, explains and proposes but never signs, co-signs,
    acknowledges or seals. Control showing the link is appkit's X4w.
- **Autonomy.** Seat promotion ("Approved 5/5, no reversals — switch to
  Auto?") signs `delegated`; demotion signs `revoked`. The seat reads its
  ceiling from the latest signed record.
- **Calibration.** `observed` attestations on receipts or cases are a witness
  source for `stamp_outcomes()`, tagged as human-observed.
- **The oversight brief.** attest registers one source per logbook with
  `receipts.sources.register_source(name="attest_<logbook>", covers=…)`. The
  brief sees three kinds of item from it, each rendered in the R21
  anatomy with a proposal:
  - an open miss;
  - a pending co-signature older than the logbook's window;
  - an integrity finding.
  A missed check therefore shows up on Today as a case, and is not a
  separate alert stream.

  **As built (unit X1).** `attest/oversight.py`; one source per declared log, `attest_<log>`,
  registered by `receipts.sources.bind_extension_sources()`, which `all_claims` calls first and
  which binds the fleet before any soft source, so registering a log never drops the nodes from
  the brief (a defect before X1: a non-empty registry read only what was registered). One item per
  (site, log, claim kind), never one per miss:
  - `attest_missed_check`, `failed`: a required obligation is overdue now (the obligation's own
    `evaluate`), "<type> was due <time> and none was signed (<n> open)"; an optional one gives none.
  - `attest_pending_cosign`, `stale`: co-signatures older than the window, "<n> entries have waited
    <age> for a co-signature". The window is the type's `cosign.window` (enforced since X1), else
    the site setting `attest.cosign_window`, else 60 minutes. `authority_reserved`: a person who
    holds the co-signing role.
  - `attest_integrity`: reserved (`integrity_items()` returns nothing yet).
  Neither condition declares a remedy, and neither item carries a next action: a person signs.
  **Needs you** gains "To sign" (the person's open drafts) and "Co-sign" (entries a role they hold
  may co-sign, never their own) through `attest/queue.py`, each linking to the Log page with no
  action. The deep links are `#/log?logbook=<id>&record=<attestation_id>` and
  `#/log?logbook=<id>&draft=<draft_id>`. Minute-scale obligations do not reach Needs you through
  the agenda (it lists obligations of a day or longer); their misses reach the brief instead.
- **Integrity on the heartbeat (built, unit X2).** `check_attestation_chains` is a
  hygiene `node_health` finding in `audit_node()`, run by TIDY's existing heartbeat
  (`hygiene stat health --json`, every 300 s). It verifies each logbook's chain
  incrementally since the last verified sequence (`attest/integrity.py`,
  `<state_dir>/attest/verified_heads.json`, through the library's `verify.chain`
  slice), checks the latest anchor, advances the saved position only on success,
  and reports a break as WARNING with the first broken `seq`; a store it cannot
  read is one INFO "not checked" finding, never a pass. Full-chain verification
  runs weekly from the `attest_full_verify` schedule (`attest.verify_all`) and on
  demand with `axi log verify-all`. Each result is published as
  `health.attestation_chain.ok|failed`, a platform event the journal indexes.
- **Decide surfaces.** Control's decide flow and the docket render approvals
  and case decisions through the same confirm card. Signing from them is the
  attestation path, with no parallel confirm dialog.

### Anchors

Daily at 00:00 site time (a manifest-declared `[[extension.schedule]]`
entry), and at every seal, the node computes a Merkle root over every logbook
head at the site. It signs the root with the node identity key, stores it in
`anchors`, and registers it as a receipt. PDF and printed exports carry the
root and the heads of the logbooks they cover.

The tree is fixed so an independent verifier can rebuild it (`axiom.attest.anchor`):

- Each head is `{logbook, seq, digest}`. Heads are sorted by logbook, and a logbook
  appears once.
- A leaf is `sha256(0x00 ‖ canonical(head))`. An inner node is
  `sha256(0x01 ‖ left ‖ right)`, as in RFC 6962. An odd node is promoted
  unchanged, never paired with itself.
- The node signs `axiom/attest/anchor/v1\n` followed by the 32 root bytes. The
  prefix differs from the record prefix, so neither signature can stand in
  for the other.

An anchor catches what the chain cannot. Someone holding the node key can
rewrite a record and re-sign every record after it, and that chain verifies.
It no longer matches an anchor taken before the rewrite, and verification
names the logbook (`head_rewritten:<logbook>`).

### Exports, storage and analytics

- **Evidence packages** are written to `axiom.infra.storage` (local or
  S3-compatible) and registered as receipts.

#### As built: operation ids and `log platform trace` (ADR-292 D1, D2, build step 1)

A record's sealed body carries `operation: {trace_id, chain_id, session_id}` (`service._operation_field`),
with only the ids the writing operation had; none, no key. It is written by every body builder (plain
entry, supplement, signed entry, seal and tombstone), so it is inside the digest and the signature and
survives export. `infra/trace.py` holds the bound ids (`bound_trace`, `bound_chain`, `bound_session`,
`operation_ids`); the skill dispatcher binds the chain id around each skill body (`chain_scope`), and the
audit chain record gains `trace_id` inside a trace. The journal row's reference carries the same ids
(ids only), `journal.query` takes `operation` (a trace, chain or session id), and `log platform trace ID`
(`log.trace`) returns the rows with their links and the routing events written under the id. Nothing is
copied.

#### As built: remember, around this time and keep as evidence (ADR-292 D1, D3, D5, build step 2)

**Remember.** `attest/remember.py` writes a memory reference through `axiom.memory.references.write_reference`
(the one write path: pointer, labels, the person's own summary, never content; the writer must read the entry
through its door now). `attest.remember` (CLI and MCP) is the skill, `log LOG remember ID --summary` the verb.
`acted_on` writes the same pointer for an agent that acted on an entry (`attest.remember via=action`) and never
raises; `on_chat_turn` writes nothing. Recall is the existing reference recall (LD-3): the door is asked again
with the reader's rights, and an erased entry answers as its tombstone.

**The `log_source` seam.** `log/sources.py`. `[[extension.provides]] kind = "log_source"` (name, entry,
roles) is read into `Extension.log_sources`; an adapter has `name`, optional `clock`, `roles`, `labels` and
`query(window, filters, reader) -> rows`. `sources.around` asks every source the reader may see, drops rows
outside the window, orders by time, bounds to `limit` (500 at most, window at most 24 hours), reports a failing
source as `unavailable` and keeps nothing: no cache, no index. `admit` is the one check for every row: labelled
rows (the row's, else the source's) go through `governance.doors.check` with an unregistered row door (site scope,
classification ceiling, export control; rows above the reader are counted as hidden); unlabelled rows are shown
only to the source's roles, default the site's operators (`operator`). A source the reader may not see is not
listed. `log/adapters.py` ships `platform_events` (the routing events file) and `audit_chain` (skill, outcome,
principal; never parameters). Host journal and pod logs are later adapters on this seam.

**Clocks.** A source's `clock` (or a row's) is named on every row; a row with a clock is `aligned: false` until
`sources.set_clock_offsets` (the ADR-266 seam) returns an offset, which is shown as `at_aligned` beside the
unchanged `at`.

**Around and pin.** `attest.around` (`log LOG around ID [--minutes N] [--source S]`) reads the entry through its
door (one read record), then asks the sources for 10 minutes either side by default. `attest.pin` (CLI only)
re-asks one source and keeps the chosen rows as one `application/json` attachment (hash, type, size in the sealed
record; bytes in the blob store) holding the source, the query window and filters, the fetch time and the rows.
A plain log records a supplement (`record_supplement(attachments=..., attachment_bytes=...)`, reason `addition`)
at once; a signed log gets a supplement draft carrying the attachment for a person to sign.

#### As built: software writes, platform events and subscriptions (ADR-292 D4, D6, build steps 4 and 5)

Tests `LOG-WS-A1` to `A9`, `B1` to `B4`, `C1` to `C14` and `D1` in `tests/logbook_acceptance/`
(`test_log_write.py`, `test_log_subscribe.py`, `test_log_extension_rule.py`).

- **`axiom.log.write(log, type, content, actor, actor_kind="agent", *, site=None, meaning=None)`**
  (`src/axiom/log/__init__.py`) calls the skill `attest.write` through `invoke_capability` as the
  actor's own identity (`@name` or `@name:context`), and returns the sealed record or raises
  `LogWriteRefused`. The skill (`attest/skills/write.py`) takes the identity from the context's
  principal, never from a parameter, so a caller over MCP cannot write as someone else. `actor_kind`
  is `agent` or `machine`; a person writes through their own session. It calls `service.record_entry`
  with `signed_for`, which skips the sign-in posture check (software has none) and keeps the role
  check: the site's grant of a role the entry type lists to that identity is its authority. The
  record's `signer` is `accountability.resolve(actor, kind)` (ADR-290 D8): `kind: "accountable"`
  with `principal` the human the site names, `performed_by` the software and `accountable_source`,
  or `kind: "actor"` with the software itself where no human is traced. `origin` is `agent` or
  `machine`; the operation's ids ride in the sealed body as for any entry. A signed log refuses it.
  `attest.write` is on `mcp` and `agent_tool`; it is not a signing skill, and `test_f5.py` pins it.
- **`axiom.log.event(name, /, **fields)`** logs under `axiom.event.<extension>` with `event`,
  `extension` (from the calling module: `axiom.extensions.builtins.<name>` is `<name>`, else its
  top-level package), `site` (the one site this node serves, else `AXIOM_SITE`), the operation's ids
  and the fields. A field named like one the platform sets, or like a log record's own attribute, is
  refused. `logging.getLogger` is untouched.
- **Subscriptions** (`attest/subscriptions.py`). A manifest block `kind = "log_subscription"` with
  `id`, `logs` (ids or `fnmatch` patterns), `skill`, optional `start` (`now`, the default, or
  `start`) and `identity` (default `@<extension>`) is parsed at discovery (`registry.discover`); a
  malformed block fails the load, and `axi ext doctor` reports it (`log_subscription.declared`).
  `SubscriptionService.tick` is what the schedule runs: attest declares `attest_subscriptions_tick`
  every 30 seconds, whose action is the skill `attest.subscriptions_tick` (CLI and schedule only),
  which ticks one service per process; `SubscriptionExecutor` adapts the same tick to the engine's
  `Executor` seam. Only the lease holder delivers. For each subscription, matching log and
  site it reads the next entries by sequence from `gold.log_records` (references only), then
  resolves each one through the `attest.reference` door as the subscription's identity (the one
  access check, one read record per entry) and calls the skill through the chokepoint on surface
  `schedule` with `{subscription, site, logbook, seq, attestation_id, record, tombstone, as_of,
  link}`. The cursor is a row per subscription, site and log in `attest_subscription_cursors`
  (migration 0024, additive); it moves only after the skill returns ok, so delivery is in order and
  at least once. A failure holds the cursor and doubles the wait (`base_delay` 5 s to `max_delay`
  15 min); nothing later is tried meanwhile. An identity that may not read the log delivers nothing,
  holds the cursor and shows `not permitted` until it may. `start = "now"` means from the first time
  the platform looked at the subscription's log (a marker row), so entries written before the first
  entry exists are new. `SubscriptionService.attach(bus)` marks the service woken on `attest.*.signed`, for a host that
  wants to tick sooner than the schedule.
- **Status.** `log subscriptions [--subscription ID] [--json]` (skill `attest.subscriptions`, CLI only)
  prints each cursor, the newest entry, the lag, the state (`ok`, `behind`, `backing off`,
  `not permitted`) and the last error.
- **Rule 4 guard.** `test_log_extension_rule.py` fails when an extension module other than `attest`
  names a log's tables, models, `gold.log_records` or `log_record_index`. Four files predate it and are
  listed with their reasons; the list can only shrink.

#### As built: exports (unit L6)

`attest/exports.py`. One selection serves every format: W3's record filters (`entry_type`,
`meaning`, `signer`, `from`, `to`, `interval`, `q`) plus `include_supplements` (default true);
an unknown filter key is refused. The kept records are in chain order, and every action record
(supplement, acknowledgement, co-signature, seal) whose target is kept is kept with it, at any
depth; with `include_supplements = false`, supplements and what targets them leave.

- **JSON Lines**: each record exactly as chained, one per line; a line re-hashes to its digest.
- **Text**: deterministic. Each record is `#seq occurred_at type meaning signer`, then its digest,
  title, body and fields in key order; action records are indented under their target; a footer
  gives the counts, the chain head and the verification result.
- **CSV**: one row per record. The header is `seq, attestation_id, kind, target, entry_type,
  meaning, occurred_at, signer, digest`, then the field columns sorted; a `{value, unit}` value is
  a column and a `.unit` column; every value is written as signed, never through a float.
- **Forms**: `[[export]] id, template, site_overrides` (enforced since L6). The template is a text
  file relative to the logbook file's directory (an absolute path or `..` is refused at load, and
  the resolved path must stay inside it). It is filled by `string.Template` with `${header}`,
  `${rows}`, `${footer}`, `${chain_head}`, `${verification}` and `${page}` only; any other
  placeholder is refused, and nothing in a template runs. `site_overrides` may list `header` and
  `filename`, read from the site's settings at `export.<id>.header` and `export.<id>.filename`.
- **Pages and the blank form (#1805).** `rows_per_page` (a whole number, optional) splits a
  form into printed pages of that many entries, each with its supplements and other actions
  under it on the same page; without it every entry is on one page. Each page is the template
  filled once, `${page}` reads `N of M`, every page carries the same header, chain head,
  verification and whole-selection footer, and pages are separated by a form feed. A form with
  no records is one blank page: the chain head reads "none (blank form)" and the verification
  "blank form, no records to verify". `exports.render_blank(site, book, form)`, the skill
  `attest.export_blank` (cli, mcp, agent tool; reads no entry, writes nothing), `axi log L
  blank-form FORM` and `GET /{logbook}/forms/{form}/blank` (text) print it for a backup binder;
  the package still refuses an empty selection.
- **PDF (#1805, decided by the owner 2026-11-12: server side).** `axiom.infra.text_pdf`
  writes text pages as a PDF in pure Python with no dependency: A4, the standard Courier
  font (nothing embedded), one PDF page per form page (a page too long for the sheet goes on
  to the next sheet), no date or random id, so the same selection gives the same bytes.
  Courier's encoding is Latin-1: a character outside it prints as `?` and that page says so
  on its last line; the text rendering beside it stays exact. `exports.render_template_pdf`
  and `render_blank_pdf` print a declared form; the format `pdf` in a package (it needs a
  named form) adds `<form>.pdf` beside the text form; `GET /{logbook}/forms/{form}/blank?
  format=pdf` serves the blank one and `axi log L blank-form FORM --pdf FILE` writes it (a
  file only at the command line). The web, the command line and an automation get the same
  bytes.

**The package** is a zip with a fixed entry order and fixed entry times, so two exports of one
selection are byte-identical: `manifest.json` (site, log and its version, the filter, formats and
forms, counts, the head's sequence and digest, the SHA-256 of every other file, the generator and
its version, how to verify), `chain.jsonl` (the whole chain from sequence 1, so verification runs
from genesis even when the views are filtered), the views (`records.jsonl`, `records.txt`,
`records.csv`, one file per form), `keys.json`, `verify.py` (the standalone verifier),
`verification.json` (the chain report and the latest anchor's result, which `verify.py` does not
check) and `anchors.json`. `python verify.py chain.jsonl --keys keys.json` passes with a bare
interpreter.

**An export streams (#2182).** The chain is read up to its head at the start, a batch of 1,000
records at a time (`service.iter_records`), and one pass selects, verifies and feeds every view:
the selection is decided record by record, remembering only the records something acts on
(`service.targeted`); `chain.jsonl` and `records.jsonl` are spooled to a temporary directory and
hashed as they are written; the text and CSV views are sorted by an external merge sort (sorted
runs of 2,000 records on disk), the text view's tree key placing each action under its target.
`exports.write_package` then writes the zip to a file, the manifest first, each entry copied a
chunk at a time; the bytes are those of a build in memory (`build_package`, kept for tests). Memory
does not grow with the log (a 100,000-entry package peaks at about 4 MiB of Python memory, against
449 MiB built whole); a declared form is a printed document and is still filled in memory. Because
the manifest names every file's hash, the package's own first byte waits for the pass; what
streams from the first batch is a view: `GET /{logbook}/exports/stream?format=jsonl|text|csv`
with the export filters as query parameters (door `attest.http.export_stream`, one read record),
the same bytes as that view in a package. A stored package downloads as a stream
(`exports.download_chunks`). The budget is LS-1's `export_100k_first_bytes`.

Packages are stored through `axiom.infra.storage` (the seam `exports.set_storage`, default the
local provider under the node's state directory) and recorded in `attest_exports` (migration 0011:
`export_id, site_id, logbook, requested_by, filter, formats, counts, status, storage_id, manifest_sha256,
created_at`), which is working state, not evidence. An empty selection, an unknown format, an
unknown log and a log with no chain at the site are refused with the reason; an export writes no
record. `attest.export` (CLI only) builds a package when given a format, a form or a filter, and
keeps its earlier behaviour otherwise; `attest.export_preview` (every surface, a read) renders at
most 200 selected records in memory. Both reads are recorded (X2). Registering a package as a
receipt is not built yet.
- **PDFs** render through the publishing extension's PDF providers
  (`pandoc_pdf`, `latex_pdf`) from the logbook's template.
- **Archives** follow the node's backup policy; restore validation
  (`backup_validate`) includes a chain verification of each logbook.
- **Analytics:** records reach bronze through the data platform's CDC path,
  as other extensions' event logs do. Logbooks project to gold for dashboards,
  annotations and history questions; surfaces receive gold and never
  transform it.

#### Storage shapes (2026-11-10, ADR-251)

Where each copy of a record lives and what it may hold. The record of truth is
the chain row; everything else is derived from the gold view and rebuildable.
Decision: [ADR-251](../adrs/adr-251-indexes-and-context-are-labelled-projections-the-record-is-sealed-never-compacted-one-check-at-every-door.md);
units LD-2 and LD-4 to LD-8 in `docs/working/log-data-placement-units.md`.

| Shape | Where | Key | Holds | Never holds |
|---|---|---|---|---|
| Gold view of records (E5) | `gold.log_records`, one row per signed record (`attest/gold.py`) | `attestation_id`; `(site, logbook, seq)` | Ids, sequence, kind, meaning, entry type, signer, times, target, `content`, interval, digest | Signer keys, signatures, canonical bytes |
| Text-search column and vector (LD-2) | `gold.log_record_index`, one row per record per embedder (`attest/index.py`), read from the view only | `(attestation_id, model, dim)` | A `tsvector` of the title, a seal's summary, the body and field values with credentials redacted; one embedding per record per embedder (`axiom.memory.embedding_registry`); the labels (site, logbook, classification, export-control flag, reader roles), `kind`, `target`, the interval, a redaction flag and the patterns found; `warm_until` on a row rehydrated from an archive (LD-8) | Any text; a second copy of the signed bytes; a chunk spanning records, except a retired period's summary (below) |
| Retired period's summary (LD-8) | The seal's row of `gold.log_record_index` (`attest/summary_index.py`); the only row a retired period keeps | `(seal id, model, dim)` | The seal's own vector (title and summary); a position-stripped `tsvector` of the seal's words and the lexemes of every record of the period that no tombstone hides or removed (LD-6); the log's labels; `kind = seal`; `folded` (what it was folded from) | A row, vector or text of the period's entries; the lexemes of a removed record |
| Attachment blob | The node's object store through `axiom.infra.storage.StorageProvider`, one prefix per site | `sha256:<hex>` | The bytes, once | A record; any path that is not an attest route naming the hash |
| Memory reference fragment (LD-3) | The cross-mem ledger, a `resource` fragment (`axiom.memory.references`); resolved through the door `attest.reference` (`attest/references.py`) | The pointer `axiom://attest/sha256:<digest>` with id, log, sequence and site | The pointer, a one-line summary, provenance, the record's labels at write time | Any of the record's content; a summary served when the door refuses the pointer |
| Attachment reference | Inside the signed record, `evidence.attachments[] = {sha256, media_type, bytes, name?, rendition?, policy_version?, loss?}` (a video carries all three rendition keys) | | The hash the signature covers, so a changed blob fails `verify` | The bytes |
| Extracted text or metadata | The Library's extraction output (ADR-213), written as labelled index rows pointing at `(attestation_id, sha256)` | | Parsed text, OCR or caption, media metadata | A copy of the blob |
| Sealed-period package (LD-5) | Cold storage through the provider abstraction (`attest-archive`); a controlled storage class when the logbook carries the export-control flag; found by `attest_archives` (`attest/archives.py`) | The package digest | `manifest.json` (logbook, site, period, sequence range, seal and head digest, anchors covered, labels, retention rule, storage class, every file's hash, package digest); `records.jsonl` (the period's records to the seal, as chained); `rows.jsonl` (the chain rows' columns, which gold is rebuilt from); `attachments/sha256/<hex>`; `keys.json` (the keys that signed the period and its anchors); `anchors.jsonl` (this log's head and its audit path per anchor); `summary.json` (the L5 seal's summary); `verify.py` and `verify_archive.py` (stdlib only) | Anything the package digest does not cover; another log's head |
| Tombstone (LD-6) | A chained record of kind `tombstone`, meaning `performed`, `target` the seal, signed by a `tombstone_by` role the logbook's retention declares; its switch is `attest_tombstones` (`attest/retention.py`) | `seq` | The seal, the archive and package digest, the covered range, the rule and its due time, every covered record's `seq`, id and digest, the blobs removed and kept, the labels | The removed content; any title, field value or note |
| Cold partition (LD-7) | One table per moved year of one log, `LIKE attest_records INCLUDING ALL`, in the cold tablespace (`AXIOM_ATTEST_COLD_TABLESPACE`), attached to `attest_records` by inheritance so the chain and `gold.log_records` read it unchanged; found by `attest_tier_moves` (`attest/tiers.py`) | `attestation_id`; `(site, logbook, seq)` | The year's chain rows, every column identical to the hot rows they replaced; a catalogue comment with the tier, window and row count | A row of another log or year (a `CHECK` bounds it); a log or site name in its table name or comment; any row its own move did not copy |
| Read record | One recording path every door calls (unit X2); its own retention class | | Principal, surface, record ids or range, the labels at the time | Content |

Rules. A tombstoned record keeps `digest`, `prev_digest`, `node_sig`, `personal_sig`
and the labels, and loses `content` and its blobs; `verify` accepts a content-less
record only when a later tombstone covers its sequence. The hot copy of a sealed
period is retired through the ADR-197 runner, and only after the package's verify
report is stored. When a period is retired, its entries' index rows are removed and
the seal's summary stays indexed with the period's labels, standing for the period
in the one search (a result says it came from the archive). Rehydrating the period
(`attest.rehydrate`) reads it from the package through its log's door, writes a read
record naming the archive, and indexes its records again as warm rows with the same
labels until the node's warm window ends; a warm row past its window is never ranked
and is reaped. Reads from the archive go through the same door as reads from the
chain and write the same read record.
A sealed, archived (verified) year of a log past its hot window moves to a cold
partition through the ADR-197 runner (LD-7): every row and digest proved identical before
the commit, the hot rows removed only for identical cold ones, and nothing that reads the
chain or gold names a tier.

### Offline consoles

Surfaces may queue **drafts and confirmed presentations** in an IndexedDB
outbox when the node is unreachable. They never queue signatures, because a
grant needs the node. On reconnect the surface re-presents each item if the
presentation has expired, obtains a grant and signs. The record's `source` is
`outbox`, and both times are shown.

### Adapting a logbook for a consumer

A consumer extends the log by declaration. The extension points, in the order
a logbook designer meets them:

| Extension point | Declared in | Example (an agronomy consumer's field log) |
|---|---|---|
| Agent name / wake word | Consumer config | the consumer's agent name, e.g. "<agent>, field log …" |
| Accent and evidence word | Tenant tokens | its brand accent; evidence word "proof" |
| Chain partition | `[logbook] partition` | one chain per field |
| Intervals | `[interval.*]` | crop year, opened by planting, closed by harvest |
| Observed vs machine-sourced fields | `observe`, `source` | rate and product observed; as-applied map from equipment |
| Obligations | `[[obligation]]` | application record within 7 days of task completion |
| Signers and assurance | `roles`, `assurance`, `cosign`, `devices` | grower, applicator, advisor, lab |
| Outside readers | share scopes, reviews | landlord, lender, certifier |
| Exports | `[[export]]` | a certifier packet |
| Surfaces | consumer app | a tab in a map-first panel |
| Migration | import | a pre-existing chain imported as `import` records |

**Migrating a pre-existing chain.** Each old entry becomes an `import` record
with its original times, `signer.kind = "unverified"` and the old content hash
kept in `source_ref`. The old chain is verified once during import and the
result recorded, so its integrity claim is carried over honestly without
being re-signed.

### Migration

1. Existing approvals, verdicts and declarations are imported as `import`
   records in their platform logbooks, with `signer.kind = "unverified"`, never
   `human`.
2. From cut-over, new acts sign normally.
3. `TamperEvidentChain` keeps serving the audit chains. Its docstring's Ops
   Log consumer and `AXIOM_OPS_LOG_HMAC_KEY` are removed.

### Surfaces (appkit)

| Component | Use |
|---|---|
| `LogbookView` | Stream + facets for any logbook, extracted from Control's `stream` / `RunRow` / `FacetBar` so Control and logbooks share one feed |
| `EntryForm` | Schema-driven fields from the logbook file; units; pre-fill chips with provenance and age |
| `ConfirmCard` | The presentation at R20 card density on the existing decision card (Control / docket); Sign · Hold · Ask; shows the digest short form |
| `VoiceCapture` | Wake detector + push-to-talk + indicators + read-back player, composed on `useDictation` with its Web Speech layer disabled and `transcribe` injected to the site speech service |
| `RecordThread` | Original + supplements / retractions / cosigns / acks in order |
| `ProofBadge` | Chain status in the platform's `StatusPill` states and glyphs (✓ verified, ✕ broken, ? unverified), with the anchor it matched |
| `ObligationCountdown` | Server-offset countdown with warn and due states and audio |
| `AlarmBand` | The missed/warning state of an obligation, readable across a room: full-width band, hazard pattern, word + glyph, oversized counter and action, slow pulse (off under reduced motion), visible per-console mute |
| `LiveIndicator` + `useLiveStream` | ADR-147 |
| `SealSheet` | Interval or shift summary, open items, seal with grant |
| Print styles | Logbook export templates rendered for print |

### As built: Phase A

| Piece | Where | Notes |
|---|---|---|
| Canonical form, chain, anchors | `axiom.attest` (`canonical`, `chain`, `anchor`) | `normalise()` puts a record in its JSON-native form before sealing, so it round-trips through JSONB with its digest unchanged |
| Standalone verifier | `axiom.attest.tools.verify` | Standard library only; checks records. Checking anchors in it is not built yet |
| Node signing | `axiom.vega.identity.node_key.node_signer` | One custody operation over the node identity key. It fails closed and never generates a key. The key is loaded in process for now; callers depend only on `Signer` |
| Store | `attest` extension, migration `0001` | `attest_records`, `attest_presentations` and `attest_anchors` are append-only through row and TRUNCATE triggers. The downgrade refuses, because it would delete signed records |
| Logbooks | `attest/logbooks.py`, `attest/registry.py` | `[logbook]` and `[[type]]` are validated at load: bus-token id, closed meanings, signing roles, no administration roles, posture floor `attested` or `sso`, field types. Intervals, obligations, cross-checks, predicates, seals and exports are parsed after the types |
| Draft → present → sign | `attest/service.py` | Software drafts but cannot supply an `observe` field. Only the person a draft is for may fill or sign it. A presentation freezes the statement's digest, and `sign` refuses if the draft changed since. `hold` and `ask` record nothing. Signing takes a row lock on the chain head, so concurrent signers get a gapless sequence |
| Roles | `attest/roles.py`, `axi log role grant·revoke·list` | **Interim.** Roles live in `<state_dir>/attest/roles.toml` until the authorization seam carries site relations (ADR-146). Grants and revokes go through the CLI. Every change is appended to `role_changes.jsonl` with who made it and when. A handle must be `@name:context`, a role must be an id, and administration roles are refused (signing would discard them anyway). **Gate roles (#1800, decided by the owner 2026-11-12):** a site declares explicit pairs, gate role to signing role, in the site setting `attest.gate_roles` (`{"<gate role>" = "<signing role>"}`); `roles_for(..., gate_roles=)` adds the paired signing roles for the roles the person's sign-in carries. Nothing is inferred from a role's name (a gate role named like a signing role signs nothing without a pair), and a pair with an administration role on either side is ignored. A person refused for holding no signing role whose sign-in carries unpaired gate roles is told which, and the fix (declare the pair, or grant a role) |
| CLI | `axi log list·validate·anchor`, and per log `axi log <log> new·sign·show·verify·due·export` | `new` and `sign` read the answer at a terminal. With no terminal, nothing is drafted or signed. `verify` also checks the newest anchor that covers the logbook |
| MCP | Skills with `surfaces` including `mcp` | `logbook_list`, `show` and `verify` are read-only. `new`, `sign`, `anchor` and `export` are CLI only |
| Daily anchor | `[[extension.schedule]] attest_daily_anchor` | Runs at UTC midnight until sites declare a time zone. The AEOS manifest schema now admits `[[extension.schedule]]` per spec-axiom-schedule §6.1 |
| Example, template and doctor check | `docs/guides/examples/example_logbook/`, `axi ext init --template logbook` (`cli/ext/templates/logbook.py`), `axi ext doctor` check `logbook.declared` | The example (`example_log`) uses only enforced keys and an `attested` floor. The template writes the compound layout plus the example renamed to the extension, and a parity test keeps the two equal. The doctor check reads the declaration only, never a database: it fails a missing file, bad TOML, a key the loader refuses, a manifest id that differs from the file's, and an id another extension declares, and lists deferred keys as declared, not yet enforced |

### As built: Phase B

**B1, the confirmation core (built):**

- **Confirm policy.** Each `[[type]]` may declare `confirm = { modalities_any,
  modalities_all, voice_confirm_allowed, timeout, read_back }`, validated at
  load. The defaults are conservative: screen, CLI and kiosk only;
  `voice_confirm_allowed = false`; a 15-minute timeout; read-back on voice
  origin.
- **Presenters** (`attest/presenters.py`).
  - A default presenter is built from each type's fields. It renders the four
    densities and speakable text with `<digits>` markup, and lists the
    correctable fields.
  - Content is escaped, so a value cannot inject speech markup.
  - An extension may register its own presenter per type.
- **Presentations** store the presenter as `id@version`, every density, the
  speakable text and an expiry (migration `0002`).
- **Responses.** `respond()` records every answer, `sign`, `hold` or `ask`, in
  the append-only `attest_responses`, with via, transcript, audio digest,
  latency and console.
  - An `ask` carrying a correction applies it as the person's entry and
    returns a new presentation. The old presentation can then no longer be
    answered or signed.
  - A spoken `sign` is refused unless the type allows voice confirmation.
  - An expired presentation cannot be answered.
- **Signing** requires the signer's latest answer to that presentation to be
  `sign`. Every `modalities_all` modality must have presented the same
  digest. The record's `evidence` carries `presented[]` (modality, presenter,
  text, time) and the `response`. `attest_records.response_id` is unique, so
  one answer signs once.

**B2a, signing grants (built):**

- **Types declare** `assurance.fresh_within` (inherited from `[logbook]`),
  `devices = { sign = [...] }` (default: personal, kiosk and tablet, never a
  phone) and `presence = "<location>"`.
- **`grants.mint()`** issues a token for one answered presentation. The token
  is canonical JSON plus the node's signature under
  `axiom/attest/grant/v1\n`, base64url.
  - It binds the digest, person, posture, IdP, `auth_time`, `amr`, device,
    console and location, and lives at most 60 s.
  - It refuses a principal the draft is not for, a posture below the type's
    floor, a sign-in older than `fresh_within` or of unknown age
    (`reauth_required`), and a device class the type does not allow.
- **`sign(..., grant=)`** verifies the token and checks it matches the
  presentation, digest, person, logbook and meaning. It records the use in the
  append-only `attest_grant_uses` table (migration `0003`), where the primary
  key makes a second use fail.
  - The record's `assurance` carries the grant's authentication and device
    facts.
  - A type that needs `fresh_within` or presence, or does not accept a
    personal device, cannot be signed without a grant.

**B2b, devices and presence (built):**

- **Enrolment.** `attest_devices` (migration `0004`) enrols a device per site
  with a class, a location and `fixed` or `portable`, via `axi log device
  enroll|retire|list`.
  - A grant takes the class and location from enrolment, never from the
    caller.
  - An unenrolled device is a personal session with no location.
  - Enrolling is administration and confers no logbook authority.
- **Location code.** A location's secret lives in the vault
  (`attest.location.<site>.<location>`, created by `axi log location init`,
  never overwritten). Its fixed display shows a six-digit code, the RFC 4226
  truncation of HMAC-SHA256 over `location:window`, with a 30 s window
  (`axi log location code`). The current and previous windows are
  accepted. A location with no secret cannot be proven by code.
- **Presence at mint.** A type with `presence` needs a device enrolled at that
  location. A fixed device proves it by enrolment; a portable device proves
  it with the current code. The grant and the record carry
  `presence = {location, proof: enrolment | location_code}`.

**B2c, the gate (built):**

- **Sessions** carry `auth_time` and, when the sign-in route knows it, `amr`:
  `pwd` for the password form and JSON login, `email` for a magic link, and
  the IdP's own `amr` (else `oidc`) for OIDC.
  - An OIDC session takes the IdP's `auth_time`, so a silent SSO over an old
    IdP session does not look fresh.
- **Re-authentication.** `/gate/oidc/login?max_age=N` (0 to 3600) sends
  `prompt=login` and `max_age`. The callback refuses an ID token with no
  `auth_time`, or one older than `max_age` plus 60 s of skew.
- **Device claim.** `axi log device enroll` returns a one-time claim code;
  only its hash is stored, and it lasts 15 minutes (`device reclaim` issues a
  new one).
  - `POST /gate/devices/claim {device_id, code}` spends the code and sets
    `axiom_device`: a node-signed token under `axiom/attest/device/v1\n`,
    HttpOnly, SameSite=Strict, path `/gate`.
  - Enrolment is checked on every grant, so a retired device's cookie stops
    counting.
  - The cookie is a bearer credential. Binding it to a key held by the device
    (WebAuthn) is Phase E.
- **`POST /gate/grants {presentation_id, console_id?, presence_code?}`** mints
  a grant from the gate session and the device cookie.
  - The person is named by `attest/naming.py`, the one rule the attest API
    also uses, so a grant is always for the person the draft is for: the
    session's `site` claim, else the one site the node serves
    (`AXIOM_SERVED_SITES`), else the node's own `AXIOM_SITE` — never one of
    several served sites. Without any, the handle has no context and no role
    can be granted to it.
  - A refusal is 403 with a `code`; `reauth_required` also carries `max_age`
    for the surface to send the person to re-authenticate.
  - No session is 401. An unreadable device cookie is ignored, and the browser
    is treated as a personal session.

**B3, the HTTP API and live stream (built):** `/api/v1/attest`, mounted as the
extension's `api` contribution.

- **Routes:**
  - `GET /logbooks` and `/logbooks/{logbook}`, with everything a surface needs to
    render a type: fields, confirm policy, devices, presence and freshness; and
    `retention` exactly as the declaration states it, or `null` when it states
    none (the Log page then says "retention: not declared"; no default is
    supplied). The table form is enforced from unit LD-6 and no longer listed in
    `not_yet_enforced`; `GET /{logbook}/retention` reports it in force;
  - `POST /drafts`, `GET` and `PUT /drafts/{id}`, and
    `POST /drafts/{id}/present`;
  - `GET /drafts?origin=&status=&logbook=` (the session person's own tray,
    oldest first, each with `created_at` and `held`) and `DELETE /drafts/{id}`
    (discard: the status becomes `discarded`; no record is written);
  - `POST /proposals`, the one route without a gate session (built in L1, see
    `docs/working/design-note-l1-proposals.md`): a Bearer API key whose principal
    is an installed extension (`integration:<name>`) or a roster agent
    (`agent:<name>`), with the scope `attest.propose` and a bound site. A session
    cookie or a body `origin` is refused. The recipient must be a person holding
    a role that may sign the type, and one origin may have at most 25 open
    drafts for one person; `attest.<logbook>.draft_created` is published after
    the commit, best effort;
  - `POST /presentations/{id}/respond`, where an `ask` with a `correction`
    returns `next_presentation`;
  - `POST /sign {presentation_id, grant}`;
  - `GET /{logbook}/records` and `/{logbook}/records/{id}`;
  - `POST /{logbook}/verify`;
  - `GET /{logbook}/stream`.
- **Every route but `/proposals` needs a gate session.** The person is named by
  `attest/naming.py` (see the grant endpoint above), from the session that the
  same resolver receipts uses returns.
  - A person sees only their own drafts; anyone else's answer as 404.
  - Signing over HTTP requires a grant (400 `no_grant` without one).
  - The site is the session's site, narrowed by what the node serves. A
    different site is 403 and is never widened.
- **Events.** `service.sign` publishes `attest.<logbook>.signed`
  (`schema_version: 1`) on the process bus after its commit, from every
  signing path.
  - This is best effort: there is no transactional outbox yet, and the record
    is the truth.
- **Stream (ADR-147).** One SSE event per signed record, with `id` = `seq`.
  - With `Last-Event-ID`, the stream first replays every later record from
    the store, so a reconnect loses nothing.
  - A heartbeat is sent every 10 s (`HEARTBEAT_SECONDS`) as two frames: the
    comment `: heartbeat`, which a proxy keeps an idle connection open on, and
    a named event `event: heartbeat` with `data: {"at": "<server time, ISO 8601, UTC>"}`
    and no `id`. The event is the one a browser can see (`EventSource` never
    surfaces a comment), so the Log page tells a silent link from a quiet chain
    and shows Degraded after 25 s without any event (unit W4); the resume point
    never moves on a heartbeat.
  - `?once=1` ends the stream after the replay.
  - Live events come from the in-process bus, so a node running several
    worker processes delivers live only to clients on the signing process;
    the others catch up on reconnect. A cross-process transport is the event
    bus's Postgres transport (spec-event-bus §155).

**Still to build:** the appkit components (B4: confirm card, record thread,
proof badge, live indicator) and the first tenant logbook (B5).

Not yet built from Phase A's list: registering an anchor as a receipt, and
checking anchors in `verify.py`. The HTTP API, grants and browser signing are
Phase B.

#### Library

The SDK block above is built as thin wrappers over the attest service, per
`docs/working/f1-attest-library-note.md`. `import axiom.attest` never imports
them, so the package stays free of SQLAlchemy for an outside verifier.

- **Built (F1a):** `drafts.create(logbook, entry_type, content, origin,
  for_principal, *, site, meaning, entered_by)` and `drafts.get`, returning a
  frozen `Draft`. `site` defaults to the node's one served site and refuses a
  site the node does not serve; `meaning` defaults to the type's only meaning.
  `origin="human"` needs `entered_by`, the person the draft is for, and
  software origins may not pass one. `query.records(logbook, *, site,
  interval, meanings, text, from_seq)` filters the stored records in `seq`
  order. `verify.chain(site, logbook, from_seq, to_seq, *, public_keys)`
  returns a `VerifyReport`; a slice starts after the stored digest of record
  `from_seq - 1`.
- **Built (L1):** `drafts.create` checks a software origin with
  `proposals.validate_origin`: exactly `agent:<id>`, `integration:<ext>` or
  `rule:<id>`. The skills `attest.propose` (a WRITE on cli, mcp and agent_tool;
  its origin comes from the dispatcher's `ctx.actor`, or `agent:mcp` /
  `agent:chat` from the surface, or `--integration EXT` on the CLI) and
  `attest.drafts` (the caller's tray) are the propose half; nothing in them signs.
- **Built (F1b):** `confirm.present(draft_id, modalities)` presents each
  modality in order and returns the first as a frozen `Presentation` view, the
  others in `.also`; an empty list is refused. `confirm.respond(presentation_id,
  *, principal, answer, via, transcript, latency_ms, console_id, correction)`
  records the person's answer and returns the service `Response`, with
  `.next_presentation` after an `ask` with a correction. `confirm.respond` is
  an addition to the SDK block above. `sign.sign(presentation_id, *, principal,
  grant, occurred_at)` signs the one presentation the person answered `sign`;
  roles come from the node's role source and the key from the node signer, and
  the record says `source = "library"`. No skill on the `mcp` or `agent_tool`
  surface may import `axiom.attest.sign` or call `confirm.respond`
  (`tests/logbook_acceptance/test_agent_rule.py`).
- **Built (L2):** `drafts.supplement(target, reason, content, origin,
  for_principal, *, site, entered_by)` drafts a supplement, and
  `sign.supplement(target, reason, content, grant)` signs it. A grant is minted
  for one presentation, so `sign.supplement` is the last step after
  `drafts.supplement`, `confirm.present` and `confirm.respond`: it refuses unless
  the grant's presentation is of a supplement to `target` for `reason` with
  exactly `content`, and signs as the person the grant names. See "As built:
  entry actions".
- **Built (L4):** `drafts.cosign(target, origin, for_principal, *, site,
  entered_by)` and `sign.cosign(target, grant)`, the last step after present and
  respond, as `sign.supplement` is. No stub remains.

### As built: search and intervals

Unit W3 built the read side the Log page's filter bar, search box and Intervals
table need. Nothing here writes.

- **One filter function.** `axiom.attest.query.records` takes, keyword-only and
  additive, `entry_types`, `signer`, `since` and `until` beside the F1 `interval`,
  `meanings` and `text`; absent filters change nothing. The attest extension's
  `filters.parse_filters` reads each surface's spelling (`entry_type` or `type`,
  `from` or `since`, `q` or `text`, `interval` as `kind:number`) once, and
  `GET /{logbook}/records`, `attest.show` and the exports call it. Time bounds
  are ISO 8601 and inclusive; a naive bound is UTC. A malformed bound or interval
  is 400 (`code: filter`) on the route and a failed skill with the same words; an
  unmatched filter is an empty list. `limit` clamps to 1 to 500 as before.
- **The brief carries `interval`.** `service.brief` adds `interval`
  (`{kind, number[, event]}` or `null`), so record lists and the live stream say
  which interval an entry belongs to.
- **The brief names its signer and carries its fields** (Log views design 2026-11-13, LV-12,
  LV-13). `signer_name` is the name the signer signed as (`signer.display`, `""` when none), so a
  list names a person and never shows a handle; `fields` are the signed values, so a list can say
  an entry's fields in one sentence without reading each record.
- **Intervals.** `intervals.listing(site, logbook, kind=None)` reads the
  `attest_intervals` projection back with, per interval, `state`, `opened_by`,
  `opened_at`, `closed_by`, `closed_at`, `duration_seconds` (null while open), the
  number of `records` signed inside it (from the records' own `interval`) and the
  number of `missed` obligation events in it, plus `gaps` between one interval's
  close and the next's open of the same kind (`after`, `before`, `from`, `to`,
  `seconds`); none before the first or after an open one. The server computes
  every duration and gap. `next_numbers` maps each declared kind to the number
  its next opener would get (`intervals.next_number(site, logbook, kind)`: one
  past the highest used, else the registered seed, else 1), or null while one is
  open, so a composer shows the number before the opener is signed (#1808); it is
  a preview, and the number is still assigned under the lock at signing. `GET /{logbook}/intervals[?kind=]`, the skill
  `attest.intervals` (`cli`, `mcp`, `agent_tool`, read-only) and `axi log L
  intervals [--kind K]` serve it; a logbook that declares no intervals
  gives empty `kinds`, `intervals` and `gaps`. `GET /logbooks/{logbook}` lists the
  declared `intervals` (`kind`, `opens`, `closes`) so a surface can offer the view.
- **Search narrows to a logbook.** `search.query` takes `logbook`
  (`Scope.logbook`): the `logbook` provider then reads that logbook only, still
  inside the asker's site scope; `GET /api/v1/search?logbook=` and `axi search
  --logbook` carry it. The Log page's search box is this call with
  `kinds=logbook`, not a second search.
- **At scale (owner requirement, 2026-11-11).** The Log stays fast with a
  million entries at one site because nothing reads the chain to serve a page:
  - *Keyset paging.* `GET /{logbook}/records` is one page, the newest by
    default, `limit` capped at `service.PAGE_LIMIT` (200) and applied by the
    database (`ORDER BY seq DESC LIMIT n`), `before_seq` for older rows and
    `after_seq` for newer (the direction a live tail reads). The answer carries
    `page` (`limit`, `before_seq`, `after_seq`, `has_more`, `oldest_seq`,
    `newest_seq`); `has_more` comes from reading one row past the page, never
    from a count. There is no exact count on the hot path.
  - *Filters in SQL.* Every W3 filter is a WHERE clause in one statement
    (`service.records_where`, also behind `axiom.attest.query.records`,
    `attest.show` and the exports): entry type, meaning, signer and the time
    window on their columns, the interval on the record's `interval` JSON, the
    text on `attest_records.search_vector`, a generated `tsvector` over the
    signed content's title, body and fields (`to_tsvector('simple', ...)`), read
    as prefix words all required (`pump noted` finds "pumps were noted"). The
    column is an index as a labelled projection of the sealed record (ADR-251),
    kept beside the chain until a gold view of the chain exists for it to move
    to; no signed row is rewritten. Migration 0010 adds it with a GIN index and
    btree indexes on (site, logbook, entry_type, seq), (site, logbook, signer,
    seq), (site, logbook, occurred_at) and the interval expression; the unique
    constraint on (site, logbook, seq) is the keyset index. The node search's
    `logbook` provider reads the same projection.
  - *Thin rows, 304.* A list row is the brief (id, seq, time, type, signer,
    title, kind, target, interval); the record is read on open. A page carries
    an `ETag` over its sequences and digests and answers `304` to
    `If-None-Match`.
  - *A verified slice.* `POST /{logbook}/verify?from_seq=&to_seq=` verifies
    the records a page holds, starting after the stored digest of
    `from_seq - 1` (`axiom.attest.verify.chain`); a surface never walks the
    whole chain (ADR-241 D7). The slice is bounded in the query
    (`service.records(..., to_seq=)`), so it never reads from the slice's start
    to the head (LS-1). Without bounds it is the whole walk, as before.
  - *Budgets.* `tests/logbook_acceptance/test_w3_scale.py` (`@pytest.mark.scale`,
    run by the nightly scale job with `AXIOM_SCALE_TESTS=1`) seeds a million
    fictional entries across twenty logs and holds the newest page, an older
    page and a filtered page under 200 ms p95, a search with two filters and a
    text term under 300 ms p95, server side, and a 10,000-entry `verify` slice
    under 2 s. The limits are `tests/logbook_acceptance/ls1_budgets.toml`.

### As built: entry actions

Unit L2 built the mechanism every action on a signed entry uses: supplements
now; acknowledgements (L3), co-signatures (L4) and seals (L5) extend it and add
no second one. Design: `docs/working/design-note-l2-supplement.md`.

- **Columns (migration 0009, expand only).** `attest_records.target`
  (String 36, null, index `ix_attest_records_target`) copies the signed body's
  `target` for lookup. `attest_drafts.kind` (String 32, not null, default
  `statement`), `attest_drafts.target` (String 36, null) and
  `attest_drafts.reason` (String 16, null) carry the action until it is signed.
  No record row is rewritten; 0009 cannot be downgraded.
- **Drafts.** `service.create_draft` takes keyword-only `kind`, `target` and
  `reason`. Each action has its own `create_<kind>_draft`, which checks the
  target and calls it. An action draft's `entry_type` is the type of the
  statement at the root of the target's thread, so `present`, `respond`,
  `presentation_context`, `grants.mint` and `sign` hold the signer to that
  type's roles, posture floor, freshness, device policy and presence; the
  type's `meanings` list and required fields apply to statements only.
- **Supplements.** `create_supplement_draft(*, site_id, target, reason, content,
  origin, for_principal, logbook=None)`. The target must exist at the site (and
  in `logbook` when named) and be a `statement` or a `supplement`. `reason` is
  one of `SUPPLEMENT_REASONS` = `correction`, `clarification`, `addition`,
  read as the frozen words Correction, Clarification and Addition. The content
  needs a body or at least one field; every field belongs to the target's type;
  a software origin may not offer an `observe` field.
- **Meaning mapping.** `correction` signs as `corrected`; `clarification` and
  `addition` sign as `authored`. No meaning was added.
- **Signed body.** A supplement has `kind = "supplement"`, `entry_type = null`,
  `target`, `target_digest` (the original's digest) and `reason`; the presented
  statement carries the same keys, so the confirmed digest covers them. A
  statement's presented form and body are unchanged (a test pins a digest).
  An action never opens, closes or requires an interval, and with no
  `entry_type` it never meets or resets an obligation (ADR-142 rule 7).
- **Presenter.** `SupplementPresenter` wraps the target type's presenter: "Supplement
  to #<seq> (<first 8 of the digest>), <Reason>", then indented `Label: value`
  lines (`Original: TYPE · title`, `Title` when given, each field, `Note` for
  the body, its later lines indented further), the shape a card is read in.
- **Reading.** `service.thread(attestation_id)` returns the record and every
  later record that acts on it, directly or through a supplement, in chain
  order, as `brief` dicts with `reason` and `content` added; `brief` carries
  `kind` and `target`.
  `GET /{logbook}/records/{id}` returns `thread`. A field's effective value is
  the one in the last record of the thread that carries it.
- **Events.** `attest.<logbook>.signed` for every record, then
  `attest.<logbook>.supplemented` (the brief plus `reason` and
  `target_digest`) for a supplement.
- **Surfaces.** `POST /{logbook}/records/{id}/supplement` `{reason, title?,
  body?, fields?, site?}` drafts one for the session's person (201; 404
  `not_found`, 422 refused); the existing present, respond and `POST /sign`
  finish it. `axi log L supplement ATTESTATION_ID --reason R` (skill
  `attest.supplement`, CLI only) signs at the prompt. `attest.supplement_propose`
  (MCP and agent tool) drafts one for the original signer by default; it never
  signs.
- **Acknowledgements (L3).** `create_ack_draft(*, site_id, target, origin,
  for_principal, logbook=None)` drafts `kind = "ack"`, `meaning =
  "acknowledged"`, content `{title: "Acknowledged: <target title>", fields:
  {}}`, with `target` and `target_digest` in the signed body and `entry_type =
  null`. The target is a statement or a supplement at the same site and log;
  the signer's own entry is refused, and so is a second acknowledgement by the
  same person ("already acknowledged by you at #n"), checked again inside the
  signing transaction. `service.unacknowledged(site_id, logbook, *, by=None,
  since_seq=None)` is the entries no `ack` points at (with `by`, none by that
  person), a query over the records. `AckPresenter`: "Acknowledge #<seq>
  (<digest8>)", then `Original:` and the target's fields, read-only. No new
  event subject: the record rides `attest.<logbook>.signed` with `kind = "ack"`.
  Surfaces: `POST /{logbook}/records/{id}/ack` (201; 404 `not_found`; 422), `GET
  /{logbook}/records?unacknowledged=1`, `axi log L acknowledge ATTESTATION_ID` (skill
  `attest.ack`, CLI only), `attest.unacknowledged` (every surface, `--by @p` or
  `me`). Design: `docs/working/design-note-l3-acknowledge.md`.
- **Co-signatures (L4).** `[[type]] cosign = { roles, assurance = { posture,
  fresh_within }, window?, party? }` parses to `EntryType.cosign: CosignDecl`
  (`roles`, never an administration role; `posture` and `fresh_within_seconds`
  default to the type's own). `window` is X1's. `party` (#1807) names a text
  field of the type whose value is the one person who may co-sign (a handle,
  `@name:context`, or `@name` read in the site's context), e.g. the person
  relieved: `create_cosign_draft` and `sign` (under the chain lock) refuse
  anyone else, and an entry that leaves the field empty cannot be co-signed. A
  `party` that names no text field of the type still loads, is not held, and is
  listed in `not_yet_enforced` as `<TYPE>.cosign.party`. `roles` may be
  `{ site_key, default }` (#1815): `default` is the declared roles, and the
  site's value at `site_key` narrows them (`service.cosign_roles(site, decl)`
  keeps the declared roles the site names, in declared order, never an
  administration role); a site value naming none of them leaves nobody who may
  co-sign. The signing rules, `pending_cosigns`, the co-sign request and its
  notifications use the effective roles; `attest.logbook_list` (with `site`)
  reports each type's `cosign` as `roles`, `site_key`, `party` and
  `effective_roles`. Any other key is refused; `<TYPE>.cosign` itself is enforced. `create_cosign_draft(*,
  site_id, target, origin, for_principal, logbook=None)` drafts `kind = "cosign"`,
  `meaning = "approved"`, content `{title: "Co-signed: <target title>", fields:
  {}}`, with `target` and `target_digest`; the target is a statement whose type
  declares `cosign`; the signer's own entry and a second co-signature are
  refused, again under the chain lock. The rules row: `cosign.roles`,
  `cosign.posture`, `cosign.fresh_within_seconds`, the type's devices minus
  `phone`, the type's presence, so `grants.mint` refuses a stale sign-in with
  `reauth_required` and `max_age` as it does today. `pending_cosigns(site_id,
  logbook, *, for_roles=None, older_than=None)` lists the statements waiting, with
  `age_seconds` and `cosign_roles`; `brief()` gains `cosign: "pending" | "done" |
  None` (a list resolves `done` in one query through `briefs()`; the thread from
  itself). A pending co-signature blocks nothing (ADR-142 rule 7). After the
  commit of a statement that needs one: `attest.<logbook>.cosign_requested`
  (the brief plus `cosign_roles`) and one notification per holder of a co-sign
  role at the site, except the signer, through `notifications.send` with
  `dedup_key = "cosign:<attestation_id>"` (`cosign.set_sender` is the seam;
  delivery is best effort). `attest.<logbook>.cosigned` when the co-signature is
  signed. `CosignPresenter`: "Co-sign #<seq> (<digest8>)", then the entry as
  signed. Surfaces: `POST /{logbook}/records/{id}/cosign` (201; 404; 422), `GET
  /{logbook}/records?cosign=pending`, `axi log L cosign ATTESTATION_ID` (skill
  `attest.cosign`, CLI only; a type with a freshness window needs a grant, so the
  web), `attest.cosign_pending` (every surface), and the library's
  `drafts.cosign` then `sign.cosign(target, grant)` as the last step. Design:
  `docs/working/design-note-l4-cosign.md`.
- **Seals (L5).** `[seal] by_roles, assurance = { posture, fresh_within },
  boundary` parses to `Logbook.seal: SealDecl` (`by_roles` never an
  administration role; `posture` and `fresh_within_seconds` default to the
  log's own; `boundary` names a declared interval kind or `range`, and one that
  names neither still loads and is listed in `not_yet_enforced` as
  `seal.boundary`). `seal` left `_TOP`'s deferred set. `create_seal_draft(*,
  site_id, logbook, summary, origin, for_principal, boundary=None, from_seq=None,
  to_seq=None)` drafts `kind = "seal"`, `meaning = "sealed"`, `entry_type` null
  (the draft's type id is empty: a seal belongs to the log), content `{title,
  summary, seal: {boundary, covers: {from_seq, to_seq, head_seq, head_digest},
  open_items: [{kind, ref, summary}]}}`, `target` = the head record covered,
  `target_digest = head_digest`. An interval boundary's period runs from the
  first unsealed record to the chain head at draft time (a seal's own position
  ends its period); `range` is explicit. The summary may not be blank; an
  unresolvable boundary, an empty range, a range past the head, an overlap with
  an earlier seal and a period with nothing new are refused. `covers` and
  `open_items` are computed again at `present` and a changed period is refused.
  Open items: `pending_cosign`, `unacknowledged`, `missed_obligation`,
  `open_draft`, `open_interval`. Each `summary` reads in words, with no type code
  and no handle ("#13 Replaced the filter on line B waits for a co-signature",
  "A note draft is still open", "Session 4 is still open"), and each item carries
  the parts a page names it by: an entry's `seq` and `title` (its title, else its
  type in words; a co-signature also `cosign_roles`), a draft's `type`, `for` and
  `at`, an obligation's or interval's `title` (Log views design 2026-11-13, LV-27). The rules row: `by_roles`, the seal's posture
  and freshness, every device class but `phone`, no presence. After the commit
  `sign()` calls `anchor_site` and returns the anchor in `SignResult.anchor`
  (`/sign` reports it as `anchor`); `attest.<logbook>.sealed` carries the brief
  plus `covers`. A seal locks nothing: entries and supplements after it are
  accepted, no interval or obligation changes, and nothing seals on a schedule.
  `seal_preview(site_id, logbook, *, boundary, from_seq, to_seq)` is the same
  computation unstored.
- **Clock periods (#1806, decided by the owner 2026-11-12).** `[period.<name>] starts =
  { site_key, default = ["HH:MM", ...] }, grace_minutes = { site_key, default = 30 }`
  declares a period the site's clock defines (a shift): it runs from one start time to the
  next, read in the site's time zone (`site.timezone`, else `$AXIOM_SITE_TZ`; a site that
  names none cannot seal one), never the browser's or the server's (`attest/periods.py`).
  `boundary` may name a period: the seal covers the LAST period that ended, the records
  chained inside it (`recorded_at` in `[start, end)`), and `covers.period` states its name,
  start and end with their offsets. Preview first, as for any seal. An ended period past
  its grace window that holds records and is not sealed is "not closed":
  `service.unsealed_periods(site, logbook, viewer=)`, `GET /{logbook}/seal/due`,
  `attest.seal_due` (read, every surface) and `axi log L seal-due` list it with the action
  (`{seal: {boundary}}`), and only to a person holding one of the seal's `by_roles`; anyone
  else gets an empty list. A period with no records has nothing to close.
  **Named in words (Log views design 2026-11-13, changes 26 to 29).** An optional `names =
  ["day shift", "late shift", ...]` gives each start time's period in words, in the order of
  the sorted start times (one per start; a site whose start times no longer match the count
  gets the id in words, never a wrong name). Every described period carries `label`, and a
  period's close-out is titled `Close out: <label>`, and its preview carries `next`, the period running now (the summary is written for it). A preview with nothing to close (no record
  in the period, or a close-out already covers it) is refused 422 `nothing_to_close` with its
  facts: `period` (the last that ended), `sealed` (`{seq, by, at}`: the close-out, its signer's
  name and its time in the site's zone; null when the period held nothing) and `next` (the
  period running now). `SealPresenter`: the title, then `Period` (a clock period, in the site's
  time with its offset: `Tue 10 Nov 2026, 06:00 to 18:00 (UTC−06:00)`), `Covers` with the
  count (`#4 to #16, 13 entries`), `Chain head` (`#16 e377…09e3`), `Open items`, one `Open
  item` line each and `Summary`. Surfaces: `POST
  /{logbook}/seal`, `GET /{logbook}/seal/preview`, `axi log L seal
  --boundary B --summary "…"` (skill `attest.seal`, CLI only; a declaration with
  a freshness window needs a grant, so the web), `attest.seal_propose` (MCP and
  agent tool: a draft with a proposed summary for a `by_roles` holder; `covers`,
  `open_items` and `head_digest` are refused as parameters) and
  `attest.seal_preview` (every surface). Not built: receipt registration of the
  anchor (no code on main does it). Design: `docs/working/design-note-l5-seal.md`.
- **Signing rules per kind (L3).** `service.SigningRules(roles, posture,
  fresh_within_seconds, sign_devices, presence)` names what a draft asks of the
  person and device, by kind: a statement or supplement takes its entry type's;
  an `ack` takes the union of the log's roles, the log's posture floor, no
  freshness window, every device class (a phone may acknowledge, and still may
  not sign a statement) and no presence rule. `presentation_context()` returns
  them as `assurance`; `grants.mint` and `service.sign` read them and nothing
  else, so a later kind adds one row to `rules_for`.

### As built: who may read a log (unit W1-A9)

A log may declare `readers` in `[logbook]`: roles that may read it without signing in it.
With none declared, anyone signed in at a site the node serves may read it. A person who may
sign any of its types may always read it; platform administration roles confer nothing
(ADR-142 rule 8). `attest/access_rules.py` holds the rule, and the API applies it once at every
door that reads a log: `GET /logbooks` lists only the logs the caller may read and gives each
`can_sign` and `read_only`, with `can_sign` per entry type; `GET /logbooks/{logbook}` and the
records, record, obligations, verify and stream routes answer 404 for a log the caller may not
read, so it does not exist for them. Roles still come from the interim `roles.toml` per site.

### As built: one check at every door (unit LD-1, #1758)

Every way a record or a projection of one leaves the log is a door registered in
`axiom.governance.doors` (the log's rows in `attest/doors.py`): the HTTP read routes, the read
skills on the CLI, MCP and chat, the search provider and the Timeline's attestations lane. Each
asks one check and writes one read record (who, which door, which transport, the ids or a count,
the labels at the time, and the refusal), never content.

- `[logbook] classification` (`public`, `internal`, `regulated` or `controlled`; default
  `internal`) and `[logbook] export_controlled` (default `false`) are the labels every record of
  the log carries. A record whose log has no declaration is unlabeled and refused.
- A read skill now applies the log's `readers` rule and the caller's site scope, as the HTTP
  routes always did; a log a caller may not read answers `not_found` on every transport.
- GUARD decides each read (`data.read` on `site://<site>`, open by default). When it cannot,
  every door answers 503 `policy_unavailable`.

### As built: approvals leave the Log (appkit design 2026-11-18)

A decision is not listed as a log. The records are unchanged: signed `ACTION_DECISION`s in the
`approvals` log, chained and verified like any other. Only where they appear changes:

- `[logbook] shown_in_log = false` (default `true`) keeps a log off `GET /logbooks`, with no
  special case on an id; `approvals.toml` sets it. `logbook list` (CLI, MCP) still lists it, with
  `shown_in_log: false`, and the log's own read, verify and export routes are unchanged.
- **Needs you** gains "To approve" (section `approve`): every pending held action, for a person
  who holds the `approver` role at a site (an administration role never counts), titled by the act
  and linking to its card (`#/control?decide=<id>`). A decided action drops out on the next read.
- `GET /decisions/{action_id}` (above) serves the one drawer's decision view to anyone who can see
  the approved thing, not only readers of the approvals log.
- The journal presents a decision row as subject `attest.approvals.decided` in the
  `attestations` lane, with the summary in the act's words ("Approved: <title>", "Rejected:
  <title>"), `ref.decision` and `ref.action_id`, and the link to `/decisions/{action_id}`. The
  journal's `kind` filter (`?kind=decided`, the last token of a subject; listed in `GET
  /journal/lanes` `filters`) selects such rows on the read and the stream alike.
- Every journal row a surface reads (the query, the stream, the replay) carries `actor_name`, the
  name Team shows for its actor (`actors.directory.names_by_handle`), so the Timeline names a person
  rather than showing a handle; null where nobody here answers to the handle.

### As built: the Log's switches (2026-11-19)

Three permanent switches (ADR-210 flags in the attest manifest, kind `permission`, default `off`;
`switches.py`) let a site choose how much of the Log it uses. Approvals have no switch.

- `shift_logs`: a **shift log** is a log that declares a site-clock period (`[period.<id>]`,
  #1806). While off it does not exist for any reader: `registry.all_logbooks()` and
  `registry.by_handle()` omit it and `registry.get()` raises the not-found a missing log raises,
  so `GET /logbooks`, `logbook list`, search, Needs you, the oversight brief, obligations and
  seal-due all omit it; `GET /logbooks/{id}` and its record routes answer 404 `not_found`; a skill
  naming it reads as for a missing log, and a writing skill, a draft, a presentation, a signature
  or a close-out is refused with "Shift logs are off on this site; an admin can turn them on in
  Settings." Its stored records and drafts are kept and return when the switch is on.
- `log_paper`: the Paper view. The web app reads it; the server only declares it.
- `log_acknowledgements`: while off an acknowledgement (record kind `ack`) is neither drafted nor
  signed ("Log acknowledgements are off on this site; ..."), `unacknowledged` is empty, no
  acknowledgement draft is listed (so none waits in Needs you), and a close-out lists no
  unacknowledged open item. Signed acknowledgements stay readable. On upgrade a node with an ack
  record or an open ack draft, and no override of the flag at any scope, gets one node override
  `on` with the reason "kept on: this site already used log acknowledgements", recorded in the
  action audit as a `flags.set` change; it runs when the attest routes mount and before the first
  read of the switch in a process, and is idempotent.
- A switch is read for this node and the default account and cached for 5 seconds; the
  `AXIOM_FLAG_<KEY>` pin wins.

### As built: asking for access (#1867, the owner's rule of 2026-11-16)

When a person can already know a log exists another way, the node names it and offers the
request path; when they could not, the 404 above stands. A log is knowable to a person at its
site when it declares `listed = true` in `[logbook]`, or when they hold a link to one of its
entries (an entry's id is a random UUID, so holding one means someone sent it). Then
`GET /logbooks` lists it as `{id, display, may_read: false}` and nothing more, and its doors (and
the record door for a linked entry) answer 403 `no_access` with the log's name, who decides
(by name, never a handle) and the person's own request (`open`, `previously_refused` with who,
when and the reason as written). Nothing of any entry is in that answer.

`[logbook] access_by = [roles]` names who decides: the holders of those roles at the site, never
an administration role. `POST /{logbook}/access-request {note?, record?}` asks (a second ask
returns the open request); `GET` shows the person's own; `POST /access-requests/{id}/withdraw`
and `/remind` (once a day) are the requester's; `GET /access-requests` lists what the caller
decides and `POST /access-requests/{id}/answer {approve, reason?}` shares (grants the log's first
`readers` role at the site) or declines (a reason is required). The deciders see each open
request in Needs you, as "Due". The approver role is asked for the same way from the held card
(`POST /approvals/access-request`), and the approvers decide it; `GET /approvals/pending` shows a
member of the site who is not an approver the held actions read-only (`may_decide: false`), with
`approver_access` (who decides, their own request), and the decision door refuses them
(403 `not_approver`). The request rows are the generic ones, `axiom.governance.access.requests`,
in the same `access_requests` table the Library's requests use; `attest/access_requests.py` holds
who may ask, who decides and what a grant gives.

### As built: reads and integrity (unit X2)

**Integrity notices (#1812).** `[logbook] integrity_notify = [roles]` names who
is told when the chain or its newest anchor fails verification. `integrity`
sends one notice per break (key: site, log, first bad sequence and reason, or
the anchor and its reason, remembered in `<state_dir>/attest/integrity_notified.json`)
to each holder of those roles at the site, through `notifications.send` with
that key as `dedup_key` (`integrity.set_sender` is the seam), however many
heartbeats see the break. Not built: the full verification's cadence as a site
setting (it stays weekly).

**Imports (#1804, ADR-262; design note `docs/working/design-note-import-records.md`).**
History from another system is placed on a log's chain by `attest/imports.py`. Input: mapped
JSON Lines, one entry per line (`occurred_at`, `title`, and optionally `body`, `fields`,
`entry_type`, `by`, `original_meaning`, `source_ref`, `interval {kind, number}`, `source_hash`,
`source_prev`); a consumer maps its own source format to it. `dry_run` writes nothing and returns
the counts (`lines`, `new`, `skipped`, `errors`, `warnings`), one decision per line, a warning for
each entry dated after the log's first live entry, the source chain's check (`ok`, `broken at
<ref>`, `none`; `register_source_verifier` is a consumer's seam) and the input's digest.
`commit` writes only for a person holding the `importer` log role now (`roles.holds_log_role`;
granted with `log role grant @p:site importer --log L --until DATE`, refused without `--until`),
only for the dry run's digest and only with no errors, under the chain head's lock. Each new
entry is one record: `kind = "import"`, `meaning = "imported"`, `signer = {kind: "unverified",
display: <by>, principal: null}`, `source = "import"`, `origin = "integration:<source>"`,
`imported_by`, `import_batch`, `source_ref`, `source_digest`, `source_verified`, the original
`occurred_at` and the node's `recorded_at`, and `interval` with no `event`. Its reference goes in
`attest_import_refs` (migration 0014), whose unique partial index `(site_id, logbook,
source_ref) WHERE withdrawn_at IS NULL` makes a batch idempotent under concurrent commits; one
`attest.import_commit` record goes on the action audit chain per batch. `withdraw` (the importer
role, a required reason) appends one `import_withdrawal` record (`meaning = "retracted"`,
`targets`, `withdrawn_by`, `reason`) and marks the batch's references withdrawn, so it can be
imported again; it is refused when any entry carries a supplement. An import is supplemented by
the existing path (an untyped import by any role of the log, at the log's floor); the brief of an
import carries `import {batch, original_time, source_ref, by, imported_by, source,
source_verified, withdrawn}` and `corrected`. Imports never open, close or renumber an interval
(live numbering continues above the highest imported number) and never meet an obligation
(the cadence counts `kind = 'statement'` only). Surfaces: `log L import FILE [--commit DIGEST]`,
`log L imports`, `log L import-withdraw BATCH --reason`; `attest.import_preview` is the agent's
dry run; `POST /attest/{log}/imports/dry-run` and `GET /attest/{log}/imports`; `GET
/logbooks/{log}` carries `may_import` for the session's person. The web commits
only at the gate, `GET|POST /gate/import/commit?prepared_id=` (the session's person, one
button); there is no HTTP route that commits. Views sort by `occurred_at`: `GET
/{log}/records?order=occurred` (cursor `before`/`after` = `<occurred_at>~<seq>`), `log L show`,
and the text, CSV and form exports; the JSON Lines views stay in chain order.

**Record labels (#1802, server half).** `brief()` carries `label`: `{text, tone}` or
null. A record of kind `import` takes the base's "Imported, not signed"; otherwise
a consumer's `Inputs.record_label(logbook, fn)` (`presenters.register_label`)
answers per brief. Only `tone = "info"` and a text of at most 40 characters are
kept; anything else, or a function that fails, gives no label. Every list that
serves briefs (records route, stream, journal) carries it; the page renders it
without knowing what it means.

**Reads are recorded at the door.** Every read of signed records is a record on the
platform's one action audit chain (`axiom.infra.audit_trail`), written by one path
every door calls (`attest/reads.py`): the HTTP routes `GET /{logbook}/records`,
`GET /{logbook}/records/{id}` (with `?site=` like every door; #1886), `GET /{logbook}/intervals` (its counts are read from the
records; added after the end-to-end suite, #1818, found it unrecorded), `POST /{logbook}/verify`
and `GET /{logbook}/stream` (once, when it opens) write
`attest.read.<records|record|intervals|verify|stream>` with the
session's person; the read skills `attest.show`, `attest.verify` and `attest.export`
(chat, MCP and the CLI) are registered as audited reads, so the registry writes their
record (their `side_effects` stays `False`, so the MCP annotation and the READ approval
category are unchanged); the search provider writes `attest.read.search` per logbook
and site it scans. Each record carries an optional `access` key under the same HMAC:
`{what, logbook, site, ids, count, surface, person}`, ids only and never content, the
same shape on every door. `attest.logbook_list`, `attest.obligations` and the logbook
description routes are metadata, not record reads, and are not recorded. **A refused
read is recorded too (#1885):** every read door (records, record, intervals,
obligations, verify, stream, and the exports list and create) writes one
`attest.read.<what>` record with `outcome = "denied"` for a signed-in person it
refuses, its `access` carrying `ids = []`, `count = 0`, `refused` (the answer's code,
`site` or `not_found`) and `status`; `attest.access` lists it with `outcome` and
`refused`. A caller with no session is refused before anyone is known and is not
recorded. A failed audit write never fails the read; it is counted. `attest.access` (`axi log L access
--since 7d`; chat and MCP) lists the reads newest first and is not itself
recorded. Doors that do not exist on main yet wire into the same `reads.record_access`
when they land: W3's search narrowing, L6's export package, J2's Timeline opening a
record, RAG retrieval and memory recall over logbooks, charts and reports.

**The chain is checked on the heartbeat.** See "Harness integration" above. The
incremental check trusts the stored digest of the record before its slice, so an edit
to a record already verified is the full walk's catch (weekly, or `--all`) and a head
rewritten with the node key is the anchor's; both surface as the same WARNING finding.
Nothing blocks, locks or stops anything on a finding (ADR-142 rule 7).

### As built: the `log` noun (unit F5)

ADR-243 and prd-attestation §6b. People type `log`; code keeps `logbook`.

- **Handle.** `[logbook].handle` (and the same optional key on the manifest's
  `kind = "logbook"` entry) is the word a person types after `log`. It matches
  `^[a-z][a-z0-9-]{0,23}$`, defaults to the id with `_` read as `-` (`demo_log` is
  `demo-log` unless it declares `demo`), is unique on the node, and is never a reserved
  word: the noun-level verbs, `platform`, and the old system log verbs (`tail`, `verify`,
  `stats`, `backend`, `sinks`, `export`, `trace`). `logbooks.py` refuses a malformed or
  reserved handle at load; `registry.register` refuses a duplicate and names both logs.
  `registry.by_handle` and `registry.resolve_id` look one up.
- **Dispatch.** `attest/log_cli.py` owns the noun (`kind = "cmd"`, `noun = "log"`). The first
  word is a noun-level verb (`list`, `waiting`, `timeline` (J3's `journal.tail`), `validate`, `anchor`, `due [--tick]`, `access`,
  `verify-all`, `role`, `device`, `location`), `platform`, or a handle, which runs the one
  per-log parser (`about`, `show`, `due`, `verify`, `intervals`, `new`, `sign`, `propose`,
  `supplement`, `acknowledge`, `cosign`, `unacknowledged`, `cosign-pending`, `access`,
  `seal`, `seal-preview`, `export`, `export-preview`, `blank-form`). An unknown word exits 2 with the nearest match; a logbook id where a handle
  belongs names the handle. Every verb calls one skill through `invoke_capability`.
- **Exit codes.** 0 done; 1 refused or a check failed; 2 usage; 3 nothing was signed (`new`
  and `sign` answered hold or ask, or nobody answered at the prompt).
- **Signing at the node's gate (#1669, #1870).** The prompt carries no signing grant, so
  it reaches at most `attested` and proves neither a fresh sign-in nor presence. When a
  draft needs `sso` (for a principal that does not already hold it), a freshness window or
  presence, `new` and `sign` present it and ask at the prompt as always; on `sign` they
  hand the person to the node's own gate (`attest/gate_handoff.py`): a one-time link to
  `GET /gate/cli/sign` is opened, or printed when there is no browser, with a PKCE
  challenge and a listener on 127.0.0.1. Signed in there with the sign-in they have (or
  sent through sign-in again with `max_age` when it is older than the type's window), the
  person presses one button; `POST /gate/cli/sign` mints the grant exactly as the web
  confirm card does (`webgate/api/signing._mint_from_session`: bound to the presentation,
  its digest and the person, with the sign-in time, single use, short-lived), seals it
  under a one-time code (two minutes) and returns the browser to the listener, and records
  `attest.cli_signing_grant` on the action audit chain. `POST /gate/cli/sign/token` trades
  the code and the verifier for the grant once. The command line then signs with it
  (`source = "cli"`, the grant's posture). Fails closed: no proof, no signature; a link
  nobody opens within five minutes, a refusal at the gate (another person, presence, a
  closed draft) or an unreachable gate is said, and the draft stays in the tray. A node
  that names no web address (`AXIOM_PUBLIC_URL`) says to sign in the web app. No code or
  grant is printed, logged or put in argv.
- **Skill map and Tab.** `log_cli.SKILL_FOR_VERB` maps each verb path (`list`,
  `role grant`, `<handle> show`, `platform tail`) to its skill; `cli/command_space.py` reads
  it before joining words. The help tree has one sub-command per handle, and the value kind
  `log` is filled by `attest/completion_values.py` from `attest.logbook_list`. The attest and
  log skills bind into the process-default registry, so help and Tab know each verb's skill
  and risk.
- **Skills.** No skill, MCP tool or route was renamed. A skill that takes `logbook` takes a
  handle too, resolved once where `skills/__init__.py` builds `SPECS`; `attest.logbook_list`
  takes an optional `logbook` (one log, for `about`) and reports each log's `handle`;
  `attest.sign` takes an optional `logbook` and refuses a draft of another log, naming the
  right command.
- **Platform events.** The system log extension no longer provides a `cmd`. Its verbs are
  `log platform tail|verify|stats|backend|sinks|export`, each a thin wrapper over a skill
  `log.*` (`log/skills/platform.py`; CLI only, read). `tail --follow` polls `log.tail` with
  the byte offset the last call returned.
- **Forwarders.** `axi attest` stays registered (tier `internal`, hidden from help) and
  `attest/cli.py` maps every old verb and flag set onto its `log` form, reading a draft's or
  an entry's log when the old form named only an id. `axi log tail|verify|...` forward to
  `axi log platform <verb>`, and J3's `axi log tail --lane` to `axi log timeline --lane`. Each prints one stderr line,
  `"<cli> attest new" is now "<cli> log demo new"; the old form is removed in v0.72.0`
  (`AXI_NO_DEPRECATION_WARNING=1` hides it), and from `log_cli.FORWARDERS_REMOVED_IN` each
  fails with exit 2 and a pointer instead; the old system log verbs stay reserved for good.
  A forwarded `new` or `sign` keeps its old exit code: 0 for an answer of hold or ask, 1 for
  nobody at the prompt.
- **Tests.** LB-F5-A1 to A8 in `tests/logbook_acceptance/test_f5.py`.

### As built: field filters (ADR-268, phase 1)

PRD `prd-attestation.md` §6c, rows LF-A1 to LF-A23; the decision is ADR-268.

- **Declaration.** `[[filter]] field, types?, match?, label?` in the log file, parsed into
  `Logbook.filters` (`logbooks.FilterDecl`; `Logbook.field_filters` are the ones in force).
  Validation refuses a field no type declares, a `types` entry that is unknown or lacks the field,
  an `obligation_ref`, covered types that disagree on type, unit, conversions or choices (a
  subset of one list is allowed), `match` on a non-text field, two filters on one field and type,
  and any unknown key; each message names the filter and the fix. A `readings` filter loads and
  is listed in `not_yet_enforced` as `filter.<field>` (a `datetime` filter is in force from phase 2). A `quantity` field may
  now declare `convert` (#1801), which is the list of units a bound may be given in.
- **One parser.** `filters.parse_filters(raw, logbook)` reads `field.<id>[.contains|.gte|.lte|.unit]`
  keys and the `where` list `[{field, op, value, unit?}]` into `FieldPredicate`s on
  `RecordFilters.fields`. A bound in an accepted unit is converted exactly into the declared unit;
  any other unit, an undeclared field or a wrong operation is a `ValueError` with words the route
  answers as 400 `filter`, the skills fail with (`value.code = "filter"`) and the CLI exits 2
  with. `RecordFilters.apply` brings the chain's index to its head, then
  `service.records_where` adds one `seq IN (…)` per predicate. The route, `attest.show`, the
  export selection and the export preview share it.
- **Index.** Migration 0015: `attest_field_values` (one row per entry, field, instrument and
  source record; `value_text`, `value_words` tsvector, `value_num` numeric, `value_unit`,
  `value_at`, `source_*` with the digest, `current`) and `attest_field_watermarks` (per chain:
  `indexed_seq`, projector `version`). Partial indexes on `current`: (site, log, field,
  value_text, entry_seq), (site, log, field, value_unit, value_num, entry_seq) and a GIN on
  `value_words`. `field_index.catch_up` projects records past the watermark under a per-chain
  advisory lock (`pg_advisory_xact_lock(hashtext(...))`) in one transaction; a correction moves
  `current` from the old rows to the restated ones on the root entry. It runs after each signing
  path's bus publish (`after_append`, never waits for the lock) and before every field-filtered
  read. Every scalar field is indexed, filter or not. A quantity entered in another unit is
  compared by the `converted` value it carries, else by the field's declared exact conversion,
  else it never matches a range. `reindex` deletes a chain's rows and watermark and projects
  again; a new `PROJECTOR_VERSION` does the same.
- **Surfaces.** `GET /logbooks/{logbook}` and `attest.logbook_list` (`log L about`) list
  `filters`; `attest.filters` (MCP `axiom_attest__filters`) and `GET /{logbook}/filters` add the
  values; `attest.reindex` (`log L reindex`, CLI only) rebuilds; `log L show|export|export-preview
  --where` takes `NAME=VALUE`, `NAME>=N [UNIT]`, `NAME<=N [UNIT]`, `NAME~WORDS`, turned into the
  same keys (`log_cli.where_keys`). Tab completes `--where` from the `log_filter` value kind.
- **Doors (LD-1).** `GET /{logbook}/filters` is the door `attest.http.filters` and the skill
  `attest.filters` its skill door (both serve `filters`), each admitted by the one check like the
  records door. The records, show and export doors carry `field.<id>` and `where` as parameter
  rows (`doors.add_param`), so the generated conformance matrix drives them; no second check.
- **Doctor.** `logbook.declared` names the filters; `logbook.filters` reports, per site, a
  watermark more than `CATCH_UP_BOUND` behind the head, numeric values indexed as text only,
  values in a unit no filter compares, and rows whose source digest no longer matches; each with
  its fix. A healthy index adds no row.

### As built: field filters, phase 2 (ADR-268)

PRD §6c rows LF-A24 to LF-A27.

- **`datetime` filters.** `field.<id>.gte` / `.lte` take ISO 8601 instants, parsed by
  `query.parse_time` (a naive bound is UTC, as `from` and `to` are) into `FieldPredicate`s with
  `field_type = "datetime"`; `field_index.seq_clause` compares `value_at`. A unit, an equality or
  a `contains` on a time is refused (400 `filter`). The projector reads a stored value without an
  offset (the entry form's `datetime-local` box signs the person's wall time) in the site's zone,
  `periods.site_zone` (`site.timezone`), else UTC (`PROJECTOR_VERSION` 2, so every chain is
  reprojected once; a site that changes its zone reindexes). A value that is not a time is
  indexed as text only and doctor counts it. Migration 0016 adds the partial index
  (site, log, field, value_at, entry_seq) on `current`. `--where 'due>=2026-11-01T08:00Z'` passes
  the time through (`log_cli._BOUND` no longer reads a date as a number and a unit).
- **Lowest and highest.** `field_index.describe` with a site adds `range` to each number or
  quantity filter: `min`/`max` of `value_num` over the current rows at that site, for the covered
  types, in the declared unit only (a value in a unit no filter compares is never part of it),
  as plain decimals; null when no readable entry has one. It is read after the door's one check,
  under the same predicates as suggestions; nothing is cached.
- **Projection batches.** `catch_up` writes each batch of records' rows in multi-row inserts
  (`INSERT_ROWS` per statement), writing what is pending before a correction moves `current`.
- **Scale (LF-A24).** The scale fixture's logs carry an `area` choice (`scale_fixture.AREAS`, a
  quarter of the entries each) declared as a filter. `tests/logbook_acceptance/test_lf2.py`
  seeds 100,000 entries in one log, builds the index, and times the first 200-entry page with
  `field.area=North` as `field_filter_first_page` (limit 200 ms, enforced in the nightly job).

### As built: retention enforced with tombstones (unit LD-6, #1763)

`[logbook].retention = { live_days, archive, class, delete_after_days, tombstone_by }` is
enforced (`attest/retention.py`; the full account is LD-6 "As built" in
`docs/working/log-data-placement-units.md`). Deletion happens only where the table declares
`delete_after_days` at or beyond its class's platform floor (`axiom.governance.retention`), never
under a hold (`legal_hold`, or the site's `retention.<log>.hold`), never before the period is
due, and only for a sealed period archived and committed (LD-5). It is a signed record of kind
`tombstone` (meaning `performed`), proposed by software or a person, signed by a person in a
`tombstone_by` role (administration roles never), followed by a switch on the ADR-197 runner:
commit hides the content from every read; a named approver's retire records the deletion on the
action chain first, then removes the covered rows' `content` and `evidence` (the record keeps
`erased = {"tombstone": <id>}`, its digest, link, signatures and labels), their drafts',
presentations' and answers' text, their index rows, field values and attachment index rows, every
blob no live record names, the archived package, the memory fragments that point at them and the
journal's words. Migration 0019's guard allows exactly that change and refuses every other edit
or delete. `verify` accepts a content-less record only when a later, verified tombstone names its
sequence, id and digest (`content_removed_uncovered` otherwise), in the node and in the stdlib
verifier. `GET /{logbook}/retention`, the skill `attest.retention` and `log <log> retention`
report declared, effective and next due. Journal month partitions are dropped whole, only past
every lane's effective retention, by the same runner (`journal/prune.py`).

### As built: change since the previous signed value (unit L7)

Design note `docs/working/design-note-l7-change.md` (approved 2026-11-12). `attest/changes.py`:

- **Previous** is the latest earlier signed value of the same field (per instrument for
  `readings`), in the same log, at the same site, for the same entry type, across intervals,
  after corrections: the last `correction` supplement in the entry's thread that restates the
  field replaces it. Signed records only; a keyset read on `seq`, newest first, bounded
  (`previous_value`). Fields: `quantity`, `number`, `readings`.
- **Exact**: `compare` works on `Decimal` (a float is refused), keeps the larger number of decimal
  places of the two inputs, and gives `up`, `down`, `no_change` or `unit_changed` (no number).
- **A change** is `{field, instrument, label, kind, delta, previous: {value, unit},
  previous_ref: {attestation_id, seq, occurred_at, interval, corrected_by}, current: {value,
  unit}, text, detail}`, every number a decimal string. `text` is the default phrase, only when
  the value moved (`up 450 kW`); `detail` is one step away (`from 500 kW, #412, 06:58, in run
  41`; `same as last, ...`). A unit mismatch says `unit differs from the last entry (kW)` in
  `text` at confirmation only; on a record `text` is empty and the two values sit in `detail`.
- **At confirmation**: `present()` computes the changes for the values the draft holds (a field
  with none has none) and returns `Presentation.changes`; the "Change since previous" block is
  appended to the `card` and `page` forms, so the stored presentation, and the record's evidence,
  keep what the signer saw. The statement and its digest are unchanged.
- **On a record**: `GET /{logbook}/records/{id}` and `attest.show` (with an id) return `changes`,
  read now; the presentation JSON returns `changes`; `log <log> show ID` prints the block.
- Nothing before entry: the log's description, an empty draft and list views carry no previous
  value.

### As built: plain logs (ADR-290)

- `[logbook].signed` (boolean). Absent, the log is plain, unless it uses a signing-only feature, in
  which case it is signed by inference (`Logbook.signed_by_inference`, `Logbook.signed_because`).
  `signed = false` with such a feature raises `LogbookError` naming it. The features are those
  `logbooks._signing_only_features` lists. A `Logbook` built by hand is signed.
- `service.record_entry(site_id, logbook, entry_type, content, by, ...)` writes one entry for a
  plain log: the person's posture must meet the type's, they must hold a role the type lists, the
  fields are checked (unknown, required), `occurred_at` may not be in the future. It chains and
  seals under the head lock like `sign`, with `signer.kind = "session"`, `source` of `entry`,
  `cli` or `screen`, and no `assurance` or `evidence`. A signed log raises `AttestRefused`
  ("is a signed log"); `create_draft` raises for a plain log ("is a plain log").
- A log whose newest entry has `signer.kind = "human"` refuses `record_entry` (ADR-290 D4).
- `POST /api/v1/attest/{logbook}/entries` (201 with `record` and `uri`; 403 no role or posture;
  404 unknown log; 422 anything else refused). The `log <log> new` verb calls `record_entry` for a
  plain log, with no prompt, and signs at the prompt for a signed one.
- The bus subject for a written entry is `attest.<log>.signed`, its historical name, so the live
  stream needs no change.
- `attest.logbook_validate` and `attest.logbook_list` carry `signed`, `signed_by_inference` and
  `signed_because`; the CLI prints them.
- `verify` checks the chain and the node seal; a plain entry has no person's signature to check.
- An entry is at most `service.MAX_PLAIN_ENTRY_BYTES` (64 KiB) and must be canonical (no floats); both are refusals, HTTP 422, never a crash. A plain log is sealed (`service.record_seal`), archived (LD-5) and tombstoned (`service.record_tombstone`, LD-6) like a signed one; both acts are signed by the accountable actor (`accountability.resolve`, ADR-290 D8) and need no draft.
- The erase step (`retention.erase`) holds a person approving it to a `tombstone_by` role, and an agent or machine approver (`approver_kind`) to the declared rule, the hold and the retention floor (LB-AA-A11).
- The scheduled driver (`attest/archival.py`, skill `attest.archival_tick`, schedule `attest_archival`, daily 02:15 UTC) walks every log with a seal. A period past `live_days` is packaged, verified and its archive switch committed; an archived period past the effective `delete_after_days` is tombstoned (`record_tombstone`, `actor_kind = "machine"`, actor `@scheduler:<site>`) and the tombstone committed, so reads hide it. Both are reversible (`log archive rollback`, `log retention rollback`). It never tombstones a held log, does nothing twice, and reports one period's refusal without stopping the rest (LB-AD-A1 to A6).
- Erasing under storage pressure (`archival.relieve_pressure`, the same daily skill, now `risk = "destructive"`). Only when the log store's `attest_` tables exceed `AXIOM_LOG_BUDGET_BYTES` (unset: never). It erases, oldest first and stopping as soon as the store is under budget: first committed tombstones, then due periods with no tombstone, an archived one through its archive and a never-archived one with a tombstone whose `archive` is `{"archive_id": null, "reason": "no archive: erased under storage pressure past the declared rule"}` (`attest_tombstones.archive_id` nullable, migration 0023). It never erases content inside its declared `delete_after_days` or a held log; it overrides the erasure's soak with the pressure as the recorded reason, and when nothing more is due it reports that the store is still over budget (LB-AP-A1 to A6).
- A plain write needs a signing posture (`attested` or `sso`), refuses the meanings `imported` and `reviewed`, checks `subjects` and the shape of `content`, and answers 503, with nothing written, when the node key is unavailable.
- `service.record_supplement(site_id, logbook, target, reason, content, by, ...)` is a plain log's
  edit (ADR-290 D7): a `supplement` record linked to `target` with `reason`, written in one step by a
  person holding a role of the original's type, with the signed log's refusals (no such record, not
  an entry, bad reason, nothing to say, undeclared field). `POST /{logbook}/records/{id}/supplement`
  calls it for a plain log and answers 201 with `record` and `uri`; for a signed log it still makes
  a draft. Acknowledgement and co-signature drafts are refused for a plain log.
- Tests: `tests/logbook_acceptance/test_plain.py` (LB-PL-A1 to A23).

### Testing

- Shared canonicalisation vectors, consumed by the SDK and `verify.py`.
- Chain tamper tests against real Postgres as superuser: update, delete, and
  reorder.
- A guard test at each migration head.
- Refusal tests:
  - non-human signer;
  - digest mismatch;
  - expired or reused grant;
  - assurance below the logbook's requirement;
  - no confirm response.
- Presenter speakable-text tests: digits, units, identifiers, and
  homophones such as "fifteen" and "fifty".
- The voice path end to end with recorded room noise. Assert no audio request
  leaves the node's origin.
- The obligation evaluator on an injected clock, including restart back-fill.
- Logbook validation tests on every shipped logbook and on a synthetic logbook using
  every feature.
- Scale (LS-1, #1780): `tests/logbook_acceptance/test_ls1_scale.py` seeds the journal (10,000
  rows on every pull request; `AXIOM_SCALE_ROWS`, default 1,000,000, under `AXIOM_SCALE_TESTS=1`
  with the `scale` marker) and holds the Timeline's first, older, Mine, agent and level pages and
  the Tail's forward page under a 200 ms p95; `test_w3_scale.py` does the same for a log's pages
  and search. A static guard refuses `OFFSET` and a whole result sliced in Python in the attest
  and journal read paths; the unacknowledged and pending co-signature lists read their newest
  page with a `LIMIT` (`newest=`).
- The scale fixture (LS-1): `<cli> log seed --scale N [--seed S] [--site X] [--declare]`
  (skill `attest.scale_seed`, CLI only, dev only) writes N fictional entries across twenty logs
  (`attest.scale_fixture`: gapless linked chains, numbered sessions, attachments named by hash,
  three sealed periods per log) and the matching Timeline rows (`journal.scale_fixture`) in one
  `INSERT ... SELECT generate_series` each, deterministic from the seed and idempotent. It refuses
  a production or staging mode, a bound node, and any database that is not a lane's own
  (`axiom_lane_*`) or a test run's (`axiom_test_*`). `--declare` writes the logs as a
  project-local extension so a dev node in the checkout lists them.
- Budgets as data: `tests/logbook_acceptance/ls1_budgets.toml` holds every LS-1 budget (limit,
  stored baseline, status enforced, tracked or pending, and the test or what it needs; LF-A24's
  field-filter row is pending until that lane lands it). The `Scale Nightly` workflow (schedule and
  manual only) runs the `scale` tests at a million entries on its own Postgres service, writes the
  numbers to an artifact and the step summary (`scripts/ls1_scale_report.py`), and fails on a
  number over its limit or more than 20% (and more than 5 ms) over its baseline. The export of a
  100,000-entry log is tracked, not budgeted: the package is built whole in memory today, so its
  "first bytes under 1 s, constant memory" budget waits for a streaming export.

## Decisions

ADR-142 (the primitive), ADR-143 (signed chain), ADR-144 (confirmation),
ADR-145 (voice), ADR-146 (browser signing), ADR-147 (SSE). This spec follows
ADR-052 (schema per extension), ADR-114 (no agent path to sign), ADR-123
(appkit), ADR-126 (typed decisions reference attestations), ADR-135 (autonomy
changes are signed).

## Open questions

| Question | Owner |
|---|---|
| Key custody out of process: the `sign` interface exists (`node_signer`), but the key still loads into the signing process | Identity / vault |
| IdP support for `max_age` / `prompt=login` at UT and partner sites | Identity |
| Wake-phrase engine choice under ≤ Apache-2.0 with our own trained phrase models; measured rates per room | Platform + first site |
| Speech models for the node: size vs CPU budget at console volumes; licence review of each voice | Platform |
| Whether sites may disable read-back for low-risk entry types, and the floor they may not go below | Logbook designers + site |
| Federation: can a logbook's chain be verified by a peer node, and does a fleet signer attest across sites (Phase F) | Federation |
