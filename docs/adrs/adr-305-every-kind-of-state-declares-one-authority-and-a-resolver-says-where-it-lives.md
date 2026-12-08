# ADR-305: Every kind of state declares one authority, and a resolver says where it lives

**Status:** Proposed (2026-12-02)
**Related:** [ADR-195](adr-195-a-node-has-a-binding-and-a-sandbox.md) (a node has a binding; a read follows it), [ADR-248](adr-248-one-writer-per-program-bound-installs-read.md) (one writer per program), [ADR-196](adr-196-a-follow-up-is-a-tracked-commitment-clerk-owns-it-the-scheduler-keeps-the-clock-and-herald-delivers.md) (follow-ups are private to their owner), [ADR-207](adr-207-one-serving-mode-for-every-surface-a-bound-node-forwards-shared-reads.md) (the forwarded reads), [ADR-260](adr-260-a-sites-feature-flags-live-on-its-site-node-and-a-console-coordinates-sites.md) (flags: the site node is the record), [ADR-284](adr-284-a-site-keeps-its-decisions-in-one-settings-file-with-a-section-per-extension.md) (settings), [ADR-037](adr-037-federation-state-propagation.md) (federation records), [PRD: State authority](../prds/prd-state-authority.md)

## Context

Each extension has decided for itself what happens to its state when an install is bound to a remote node. The decisions do not agree, and several were never made.

- A program has one writer (ADR-248), but only when the program names it. Without the key every install writes.
- A data read follows the binding (ADR-195) and the library relays to the node ([ADR-212](adr-212-a-library-upload-is-filed-on-the-node-that-holds-the-library-and-a-delete-keeps-the-bytes.md)), but a person's follow-ups, which are private to them (ADR-196), have no bound-read path, so two installs hold two lists.
- Flags say the site node is the record and other machines refuse writes (ADR-260). No code that refuses them was found.
- Only one unbind rule exists in the whole platform: the in-memory forwarded cache is cleared when the binding changes (ADR-207, rule 9). For every other kind of state, bind-then-unbind is undefined.
- ADR-195 describes one binding. Nothing says what a second binding means.

An inventory of origin/main on 2026-12-02 found about twenty kinds of persisted state, six places where two installs can both write the same thing, and seven kinds that fit none of the single-home models. The status of each ADR was read, not its implementation, so "accepted" below means decided.

## Decision

**Every kind of state declares its authority, once, in its extension's manifest. Axiom resolves where the state lives from that declaration and the install's bindings. An extension never decides this for itself.**

### D1. The declaration

A declaration has six fields.

| Field | Says |
|---|---|
| scope | per site, per program, per principal, per node, or per layer (D2, layered) |
| home | who the single writer is and where it is named (a setting, a record, the node that holds the data) |
| replica | read through to the home, a cached read-only copy with an age limit, a retained copy with a source label, or none |
| offline | queue and replay without duplicates, read-only, or refuse |
| unbind | keep a dated read-only copy, drop the copy, hand it over, or no effect |
| sensitivity | whether the state may leave its home at all (personal follow-ups and export-controlled data may not) |

Every record of every kind has a stable identity created at its origin, so replay and merge never duplicate it. A copy names its source and the age of its source.

### D2. The classes

The classes are the combinations the inventory found, with the declaration filled in for each.

| Class | Home | Others |
|---|---|---|
| site-owned | the one named writer | read through |
| principal-owned | one home the person chooses | clients, with an offline queue |
| node-local | the node | never leaves |
| leased | the node that granted it | a copy with a grant and an expiry that ends at unbind |
| retained copy | the node it was pulled from | kept on purpose, with a source label and an age |
| append-only log | the install that wrote the entry | entries ship to the home, are attributed, and are never edited |
| derived | none of its own | rebuilt from its sources and labelled with their age |
| held secret | the vault | a reference, never the value |
| observed | where it first landed | a correction is a new record pointing at the old one |
| policy and configuration | one writer, recorded revisions | read the current revision and cite its version when acting on it |
| many reporters, one aggregator | the aggregator owns the view | each reporter owns only its own entry |
| eventually consistent peers | each peer for its own records | signed copies with an age; the owner's revocation wins |
| layered | per layer (the declaration names the precedence) | each layer follows its own class |

Two further names are reserved and have no mechanism yet: shared-edit (many people editing one thing at once) and proposal or queue (work waiting for a person). The first declaration to need one proposes its mechanism.

### D3. The resolver

Axiom provides one resolver. An extension asks it for a state kind, a scope and the install's current bindings, and gets back a home and a mode, or a refusal that names the conflict. The rules are fixed:

1. **Never a silent fallback.** An install with no usable home for a kind reports "not bound" or "no home", and does not quietly use a local copy.
2. **Two claimants for one home.** The state is read-only until one claim is withdrawn.
3. **Two bindings and no choice made.** The call fails and names both. A binding may be named per call or per state kind.
4. **Unbinding.** The declared unbind rule applies. Nothing is deleted on either side. A kept copy is read-only and says "as of <date>, no longer updated". Changes made afterwards are local and marked unsynced.
5. **Rebinding the same node.** Queued changes replay with no duplicates. Where both sides changed, the home's version wins and the conflicts are listed for the person.
6. **Rebinding a different node.** This is a move. It shows what would move and waits for the person's confirmation.
7. **The writer of a site-owned state never follows a binding.** A binding or an unbinding never makes an install the writer (this restates ADR-248).

Each answer records which authority served it, so any value can say where it came from.

### D4. Conformance

Every extension that persists state must have a declaration, and a conformance test per declared kind checks that a write from an install that is not the home is refused, that unbind behaves as declared, and that offline replay is idempotent. A kind with no declaration fails the extension's conformance check. Existing kinds are declared by follow-up changes, one per row of the inventory; this ADR changes no behaviour by itself.

## Options considered

- **Decide per extension.** What happened. Seven kinds of state were left with no rule and the rest disagree. Each new extension repeats the question.
- **All state lives on the node; the laptop holds nothing.** Simple, and wrong for personal state, offline work, and anything sensitive that must not leave its home.
- **Sync and merge everywhere.** Gives every install a full copy, but needs a merge protocol per kind and moves sensitive state to places it should not be.

## Consequences

- ADR-248 and ADR-195's binding rule become the first two uses of the resolver. They are not edited.
- The six places where two installs can both write the same thing are the first migration targets, each its own change: programs with no writer named, flags, the library and its siblings on an unbound install, the settings ledger against its signed file, the user and key stores, and the memory planes.
- A follow-up's home becomes a person's choice of node, with the declared offline queue. The CLERK change that stores `approved` as a state (ADR-298) needs this before two installs can both hold a person's list.
- A new extension cannot ship state without saying where it lives.

## Open questions for the owner

1. May an install hold two bindings at all? The proposal is yes for reads, with an explicit choice per call or per state kind, and no for principal-owned state, which keeps one home.
2. Where does a person's follow-up list live by default: the node they are bound to, or the install they use? The proposal is the bound node, with local as a client.
3. Whether flags and the settings ledger enforce their own single-writer rule before this ADR lands, or only through the resolver afterwards.
