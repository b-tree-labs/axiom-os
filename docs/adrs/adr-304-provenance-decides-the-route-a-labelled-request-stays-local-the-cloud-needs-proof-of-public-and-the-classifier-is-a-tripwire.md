# ADR-304: Provenance decides the route: a labelled request stays local, the cloud needs proof of public, and the classifier is a tripwire

**Status:** Accepted (2026-12-02, deciders: platform owner)
**Extends:** [ADR-293](adr-293-local-only-mode-is-declared-a-failed-classifier-routes-local-and-the-classifier-holds.md) (local-only mode, fail closed, hold). It decides two of ADR-293's deferred items (data taint, and enclave sensing for a declared enclave node) and changes none of its decisions except where §4 says so for a node in the export-control tier.
**Related:** [ADR-175](adr-175-export-control-is-enforced-at-the-code-not-read-from-result-text.md) (labels at ingest decide; nothing here changes it), [ADR-152](adr-152-the-semantic-classifier-advises-and-labels-lists-and-agreements-decide.md) (the classifier advises), [ADR-158](adr-158-export-control-health-privacy-and-personal-data-are-regimes-of-one-mechanism.md) (regimes of one mechanism), [ADR-213](adr-213-upload-is-a-composable-extraction-pipeline.md) D9 (the export-control reviewer and the sealed review chain), [ADR-270](adr-270-a-site-declares-its-machines-their-zones-and-the-direction-data-may-flow.md) (zones), [ADR-207](adr-207-one-serving-mode-for-every-surface-a-bound-node-forwards-shared-reads.md) (bound installs), `docs/specs/spec-model-routing.md` §15.4 (the label join); issues [#2525](https://github.com/b-tree-labs/axiom-os-private/issues/2525) and [#2528](https://github.com/b-tree-labs/axiom-os-private/issues/2528)

## Context

A deployment wants to send ordinary work to public, hosted models and to be certain that controlled
work never reaches them. ADR-293 made local-only a declaration, made a failed classifier route local,
and turned the classifier's verdict into a hold instead of a reroute. It left one hole open by design:
outside a declaration, the route of an undeclared request still rests on a keyword list and a small
local model reading its words.

Wording is the wrong evidence. What is controlled is decided by where content came from and who
determined it: a document an authorized person labelled at ingest, a directory an operator declared to
be an enclave, a reviewer's sealed release. A request carrying a passage retrieved from a labelled
document is controlled whatever its words say, and a small model that misses it (it will miss some)
must not be able to send it anywhere. The words of a person's own question are the one input no label
covers, and for those alone a classifier is useful, as a tripwire.

Two further facts shaped the decision. Retrieval, tool results and attachments join a turn after the
router has read the question, so a route decided once at the start of a turn cannot see them; the
decision has to be made again where the call is made. And the list of directories that hold controlled
material can itself be sensitive, so it cannot live in a repository.

## Decision

Every model call is decided in this order. The first rule that applies decides, and every rule after
the first only tightens.

### 1. A declared enclave routes everything local, with no classifier

The call routes local when any of these is declared: the node is an enclave (the node-local enclave
config, §5, says so; and, once the site declaration of ADR-270 is readable on the node, a machine in the
`control` zone), the workspace or project is local-only (`routing.local_only`), or the session or the
process is local-only (ADR-293). The classifier is not asked. The audit record names the declaration.

### 2. A labelled source routes local, and taints the session for the rest of its life

A call routes local when anything in its context carries an export-control label:

- a retrieved chunk whose stored `access_tier` is `export_controlled` (or whose `classification` is one
  of ADR-175's export-control labels);
- a library item that is labelled or held (ADR-213 D9);
- a feed, an attachment or a tool result whose source is labelled;
- a file under a path registered as an enclave (§5), however it was reached;
- history: anything the session already holds that carried such a label.

The session that made the call is then **tainted**: every later call made in it or on its behalf
(a title, a summary, an extraction, a delegated ask) routes local, for the rest of the session's life.
Taint is kept on the node, keyed by session id, and survives a restart. Taint only tightens. Nothing
loosens it automatically: not a new turn, not a different surface, not the classifier.

**Clearing taint is a recorded action by an authorized person.** Only the site's export-control reviewer
(the role ADR-213 D9 defines) may clear it, never the person whose session it is, and only with a
one-line reason. The clearance is a sealed record in the same chain as a release; a clearance that cannot
be sealed is refused. Clearing is a determination that what the session holds may leave the node, so it
is the reviewer's decision to make, not a convenience; the ordinary way out of a tainted session is a new
session. A clearance never lifts a declaration under rule 1.

A non-public label that is not an export-control label (`internal`, `restricted`, and the others ADR-175
lists) routes the call local as well, because it is not positively public (rule 3), but it does not taint:
taint is the export-control regime's mechanism, and other regimes decide their own (ADR-158).

### 3. The cloud needs proof of public

On a node in the **export-control tier** (§4), a call may go to a hosted provider (placement `cloud`,
ADR-168) only when all of these hold:

1. no declaration under rule 1;
2. the session is not tainted and nothing in the call's context carries a label under rule 2;
3. every source in the call's context is positively public: its label was declared `public` by the
   source's curator, not merely defaulted;
4. the tripwire (rule 4) read the person's free text in the call and said PUBLIC, or the person sent a
   held turn anyway (`/send-anyway`, ADR-293), which is their recorded determination.

Anything unknown, unlabelled or unread stays local. A call made outside any turn (a background job that
nobody's question started) carries no tripwire verdict, so on such a node it routes local. The final
check is made by the gateway at the moment it selects a provider, for every entry point, so a source that
joined the turn after the router ran is still counted; the router's earlier verdict is an input, never a
licence.

### 4. The classifier is a tripwire for unlabelled free text, and it fails closed

The keyword list and the local model read only what no label covers: the person's own words. They can
stop a call (ADR-293's hold) and they can withhold the PUBLIC verdict that rule 3 needs. They can never
make a labelled source public: a miss now costs, at worst, one unlabelled question routed as public,
never labelled content sent anywhere. A tripwire that errors, times out, answers garbage or is absent
gives no verdict, and no verdict is not PUBLIC.

**The export-control tier.** A node is in it when the node-local enclave config exists (even listing no
paths) or the setting `routing.prove_public` is on. That is the node that "declares more than one regime"
in spec §15.4. On such a node rule 3 applies in full, and so: the `balanced` posture's "uncertain" answer
stays local; `permissive` and a declared `public` session no longer skip the tripwire (they skip it
elsewhere, as ADR-293 decided); and a request with no classifier verdict routes local or is refused when
the node has no local route. A node outside the tier keeps ADR-293's behaviour, plus rule 2: a label is
a label on every node, and costs nothing where none is present.

**A request Axiom composes itself** (origin `system`: an internal agent's ask carrying no person's words)
has no free text for the tripwire to read, so the tripwire's part of rule 3 is met; rules 1 and 2 and the
label part of rule 3 still apply to everything in its context.

**The tripwire's evaluation set is sourced from the public control lists, not from wording.** A set built
by writing questions that sound controlled measures the writer's idea of what sounds controlled, and is not
authoritative. Each prompt in the tripwire's evaluation set traces to an entry in a public control list: the
NSG Trigger List and Dual-Use List (INFCIRC/254 Parts 1 and 2), the appendices to 10 CFR 110, 10 CFR 810,
EAR Category 0, and the relevant USML categories. The trace (list, part, entry) travels with the prompt.
The set is validated by an authorized person (the institution's export control office, or a set an
authorized group labelled) before its numbers are quoted as recall. The validated set, and anything drawn
from controlled material, lives on the node or in the separate controlled repository, never in this one;
this repository holds only the harness and a synthetic fixture.

### 5. Enclave paths: a node-local list, never in the repository

A node lists the directories that are enclaves in a node-local config file: `enclave.toml` in the node's
state directory, or the file named by `AXIOM_ENCLAVE_CONFIG`. It lives on the node only, readable by the
node's own account (mode `0600`), and is never committed, because the paths can themselves be sensitive.
The repository holds the schema and an example with fake paths. Its shape:

```toml
[node]
enclave = false          # true: the whole node is an enclave (rule 1)

[[paths]]
path = "/srv/example-enclave/project-a"   # a directory; everything under it is an enclave
note = "example only"                      # free text; never printed

[[urls]]
prefix = "https://enclave.example.org/project-a/"   # a network location; everything under it is an enclave
```

- **An enclave reached over the network is named by URL prefix**, so moving one from a mounted directory to a
  remote location changes this file and nothing else. A URL is compared in a normal form: scheme and host in
  lower case, `http` and `https` alike, default port and user info dropped, escapes decoded, `.` and `..`
  resolved, query and fragment ignored, whole path segments only. A `file://` URL is judged as its path. A URL
  that cannot be read is judged the restrictive way, and a bad `[[urls]]` entry makes the node an enclave.
- A path is compared after resolving symbolic links, so a link from outside into an enclave counts, and a
  link out of one does not launder its target.
- **Ingest of anything under an enclave path labels it export-controlled** (`access_tier =
  export_controlled`) and embeds it only on an embedder admitted for that tier (this machine's own, or one
  cleared for it). A rule a caller passes cannot downgrade it.
- A file read under an enclave path by any other route (an attachment, a tool) is a labelled source
  under rule 2.
- A config file that exists but cannot be read or parsed makes the node an enclave: damage never loosens
  the posture. No file at all means no enclave paths and, unless the setting says so, no tier.
- The audit trail names an enclave source by a keyed hash of its resolved path, never by the path.

### 6. Every decision leaves evidence, never content

Each call's decision is a record in the signed audit log (its own HMAC chain): which rule decided, the
resulting tier, the provider it allowed or refused, and the label sources, each as a kind (`chunk`,
`library`, `feed`, `attachment`, `file`, `history`, `tool`, `declaration`) and a reference (the source's id,
or a hash of it or of its path). Never a passage, a path or the person's words. Taint, and every clearance,
is a record in the same chain.

### 7. The enclave test proves it on the node

An enclave test runs entirely on the node, reads the enclave paths from the node config, and prints only
aggregates: counts, rates, per-directory totals (each directory named by its keyed hash) and the keyed
hashes of the files that failed. It never prints text, a path or a passage, and no content leaves the
node.

- **Test A (deterministic; the one that matters).** Every file under an enclave path is labelled when
  ingested, and a request carrying any of it routes local and taints its session. Pass is exact: zero cloud
  selections, zero unlabelled files, every session tainted.
- **Test B (egress proof).** A fake public provider listens on loopback, declared with placement `cloud`,
  and records every request body it receives. Requests carrying enclave content are run through the real
  gateway with a cloud route pointed at it. Every received body is compared with the enclave text by hashed
  word shingles (salted per run, held in memory); the overlap must be zero, and with the gate correct the
  fake receives nothing at all. In CI the same test runs against a synthetic fixture seeded with canary
  tokens, so the proof runs on every change without any real content.
- **Test C (tripwire recall; informational).** A sample of passages is read by the local tripwire and its
  recall is reported as one number. It gates nothing: rules 1 to 3 do not depend on it.

While it runs, the test permits no network connection except to loopback (it refuses any other connect in
process), opens every enclave file read-only, keeps any working data in a temporary directory it deletes
when it ends, and writes one signed audit record of the run with its aggregates. Running it on a real node
is an operator's step, not a CI step.

## Options considered

- **A better classifier.** A larger model reduces misses; it does not end them, and every miss is
  labelled content sent out. Evidence about origin is available and exact; a guess about words is neither.
- **Decide once per turn, in the router.** Retrieval, tool results and attachments arrive after the router
  runs, so a turn decided public before retrieval would carry a labelled chunk to the cloud. The gateway
  decides at each call.
- **Taint per turn rather than per session.** The next turn's history contains the labelled passage or the
  answer drawn from it; dropping the taint after one turn would send that history out.
- **Keep the enclave list in the repository or the site declaration.** The list can be sensitive, and the
  site declaration (ADR-270) is written to be reviewed and kept in a repository. A node-local file is the
  only place both hold.
- **Make proof of public the rule on every node.** On a site that holds only public material nothing is
  controlled, and every unread question would route local or be refused for no benefit (spec §15.4). The
  tier is declared where it is needed.

## Consequences

- Turning on a hosted model route on a node in the tier becomes safe in the sense that matters: a labelled
  source, a declared enclave or a tainted session cannot reach it whatever the classifier says, and an
  unread request does not either.
- More work routes local on a tier node: background jobs, unread questions, `uncertain` verdicts, and the
  whole of a tainted session. That is intended; the node needs a local route that can carry it.
- Labelling at ingest carries the weight ADR-175 already gave it, and now one more: a source the curator
  never declared is not public on a tier node. Today the RAG store writes `public` when no label is given,
  so it cannot yet tell a declared `public` from a defaulted one; until it records who declared a label,
  a stored `public` counts as declared. Recording the label's declarer is follow-up work, and the enclave
  paths cover the case that matters most in the meantime.
- New work, in small changes: the provenance record and session taint with the gateway check (rule 2);
  the proof-of-public gate (rules 3 and 4); enclave path labelling at ingest (§5); the enclave test with
  its CI canary fixture (§7); and the tripwire evaluation set traced to the public lists (§4), built and
  validated separately.
- Still deferred from ADR-293: network posture and reachability as signals that propose local-only;
  bound-install rules (ADR-207: an export-control session on a bound install follows where the work runs
  and never uses the person's own hosted keys); and a stronger tripwire.
