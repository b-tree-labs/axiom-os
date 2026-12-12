# ADR-20261202-2240: Labels are automatic: public unless a rule or a person tags export control, and every label names its labeller

**Status:** Accepted (2026-12-02, deciders: platform owner)
**Extends:** [ADR-304](adr-304-provenance-decides-the-route-a-labelled-request-stays-local-the-cloud-needs-proof-of-public-and-the-classifier-is-a-tripwire.md). It replaces ADR-304 rule 3.3's "declared `public` by the source's curator, not merely defaulted" with the rule below, and decides the two follow-ups ADR-304 left open (who declared a stored label; tool results as sources). Every other part of ADR-304 stands.
**Related:** [ADR-175](adr-175-export-control-is-enforced-at-the-code-not-read-from-result-text.md) (labels decide), [ADR-213](adr-213-upload-is-a-composable-extraction-pipeline.md) D9 (the library's hold), [ADR-293](adr-293-local-only-mode-is-declared-a-failed-classifier-routes-local-and-the-classifier-holds.md) (local-only workspaces), `docs/specs/spec-model-routing.md` §15.4 and §16; issue [#2528](https://github.com/b-tree-labs/axiom-os-private/issues/2528)

## Context

ADR-304 made the route follow labels and asked the cloud for proof of public. Read strictly, its rule 3.3
asks a curator to declare every public source by hand, and nothing declares the tier of a tool's result.
On a node in the export-control tier that keeps almost every turn local, which makes public frontier
models a chore to use. The owner's direction (2026-12-02): using public models must be hassle-free, and
labelling must be automatic. Everything is public unless something tagged it export-controlled.

What made "defaulted public" unsafe in ADR-304 was not the default itself but that nobody could tell a
default from a decision. Recording who or what set each label fixes that, and lets the default be public.

## Decision

1. **A labeller labels every source by rule, at ingest and again at use.** Its input is the source's
   provenance: the connector, the corpus, the repository, the path, the data tier, the library's
   export-control hold or label, the workspace or project's local-only declaration, and the node's enclave
   paths. Rules only tighten. The built-in rules, strictest wins:
   - `enclave-path`: under a node-local enclave path (ADR-304 §5): export-controlled;
   - `ec-workspace`: ingested or used in a local-only workspace, project or process: export-controlled;
   - `library-ec-hold`: a library item that is held, or labelled export-controlled: export-controlled;
   - `data-tier`: a data tier that declares export control: export-controlled;
   - `node-rule:<id>`: a rule in the node-local config matching connector, corpus, repository or path:
     the tier it names;
   - `stored`: a label already stored keeps its value and its labeller;
   - `default-public`: everything else is public.
2. **Every label names its labeller:** a rule id (`rule:<id>`) or a person, and when. A default is
   `rule:default-public`, so it is distinguishable from a declaration. A stored label with no recorded
   labeller reads `unrecorded`. A rule's label never overwrites a person's tighter one, and a default never
   overwrites any declaration.
3. **Rule 3.3 of ADR-304 becomes: every source carries a public label from the labeller.** A default
   public label counts. Proof of public still needs no taint, no enclave, every source public, and the
   tripwire's PUBLIC verdict. An `unknown` label is not public.
4. **Each tool declares the tier of what it returns, by rule.** `public` for pure computation or the node's
   own non-controlled state; `passthrough` for a tool that reads labelled stores, whose result carries its
   sources' labels; `export_controlled` for a tool whose output is controlled by construction. Whatever the
   declaration, labels found in a result (an access tier, a classification, a library hold or label) are
   sources of the call. On a node in the export-control tier an undeclared tool's result is `unknown`, so
   the call stays local, and the gap is logged once per tool so it gets declared. Off the tier an undeclared
   tool changes nothing.
5. **A delegated turn's sources belong to the turn that asked.** What a delegate read taints the asker.
6. **Evidence names the rule.** Each source in the signed audit record carries its labeller.
7. **Existing content is brought in line once.** A backfill applies the rules to every stored document and
   records the labeller: a dry run first that reports counts, then an apply that writes only tightenings
   and labellers, never a loosening.

## Options considered

- **Keep ADR-304's declared-only public.** Safe, but every corpus and tool needs a person's declaration
  before a public model can be used, which the owner rejected.
- **Default every unlabelled source to unknown.** The same cost, with less visibility than a recorded
  default.
- **Label tool results by reading their text.** Wording again; rejected by ADR-304.

## Consequences

- On a tier node most ordinary work is provably public and can use public models with no setup; what is
  tagged stays local, and an undeclared tool is the one remaining reason for an unexpected local turn,
  with a log line naming it.
- The RAG store records `labelled_by` and `labelled_at` per document (two added columns, expand only).
- A wrong rule is found and fixed in one place, and its id is in every audit record it decided.
- Follow-up: connectors that write their own declared labels should pass `connector:<name>` as labeller;
  data-platform tables carry their data tier to the labeller when they become sources.
