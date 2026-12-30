# ADR-20261210-2040: An extension declares the documents and search it contributes, and the platform indexes and bounds them

**Status:** Accepted
**Related:** ADR-079 (data-modality routing; the RAG is a projection of gold), ADR-094 (permission-aware retrieval), ADR-070 (knowledge architecture), `docs/specs/spec-aeos-0.1.md` (capability kinds), `docs/specs/spec-rag-architecture.md`, `docs/specs/spec-chat-command-catalog-and-predicted-cards.md` (the `[menu]` convention this follows)

## Context

A node's search and its retrieval-augmented answers are only as good as what reaches them, and
today an extension has no declared way to contribute to either.

- **Documents reach the RAG three ways, none declared by the extension.** A person uploads a file to
  the Library. A connector or kit source lands records in bronze, and the interim shortcut ADR-079
  names (`axi rag ingest`, `embed_bronze_record`) chunks and embeds them. Or a knowledge pack is
  published to the shared corpora. An extension that holds documents has to wire one of these by
  hand, and nothing reports that it did not.
- **Search asks a fixed list of providers.** `search/engine.py` names conversations, logbooks, the
  RAG corpus, Library items, charts, people and setting names. An extension cannot add a provider;
  its content is findable only if it happens to land in one of those.
- **Nothing says what is missing.** A node that moved its chat from one serving path to another
  lost a site's whole document corpus and its own reading tools without any check failing,
  because no declaration said those contributions were expected. The same gap applies to
  documents and search: a contribution that is never declared cannot be found missing.

The command catalog has just been given the opposite shape: a verb declares how it appears in
the "/" menu (`[menu]`), the platform builds the menu from the declarations, names are namespaced
automatically and reserved names are refused at authoring time. Documents and search should
follow the same rule.

## Decision

**An extension declares the documents and the search it contributes in its manifest, and the
platform indexes, namespaces and bounds them; an extension never writes to a corpus or a search
index directly.**

1. **A `corpus` contribution.** It names a source (a connector or kit source the extension already
   declares), the gold document object that source conforms to, the access labels its documents
   carry (tier and classification, or the rule that assigns them), and its target corpus. The
   target defaults to the tenant's own corpus; a shared corpus (`rag-org`, `rag-community`) is
   allowed only where the existing ingest rules allow it and is refused for controlled content.
   The platform projects the gold object into the RAG (ADR-079): duplicate removal, the canonical
   copy and the access labels are decided once, in gold. The interim bronze shortcut is not a
   contribution path.
2. **A `search` contribution.** It registers a provider through the same bounded interface the
   built-in providers use: a provider receives the asker and the query, returns hits in the shared
   row shape, says whether each matched by name or in contents, and applies the asker's access and
   site in its own query (the same scope rules every gold read now applies). The engine still
   counts only rows returned after every bound, so a hidden row is never hinted at. A provider
   that is slow declares so and is left out of the per-keystroke palette.
3. **Names are namespaced automatically.** A contributed corpus and a contributed search kind carry
   the extension's namespace (`<namespace>:<name>`), filled in from the manifest; platform names
   are reserved, as for commands.
4. **Authoring and CI catch mistakes.** `axi ext init` writes both sections; `axi ext lint` checks
   them (a corpus with no access labels, a shared target for controlled content, a provider
   without a site bound, a reserved name) and runs in the standard extension CI
   (`actions/ext-check`).
5. **The node says what is missing.** A `doctor` check lists every declared contribution and
   whether it is live: a corpus with no indexed documents, a source whose gold object is empty, a
   provider that failed to register. Declared and absent is a finding, not a silence.

## Options considered

- **Keep hand-wiring (today).** Lost: nothing can report a missing contribution, and each extension
  re-decides access labels and corpus choice, which is where leaks and silent gaps come from.
- **Let an extension write chunks into a corpus directly.** Lost: it bypasses gold curation and
  the access labels ADR-079 puts there, and it reintroduces per-extension retrieval logic the one
  retrieval path removed.
- **A search provider as arbitrary code with no shared bound.** Lost: every provider would have to
  get access and site scope right on its own; the shared interface makes the bound a property of
  the seam, as the corpus provider already relies on the retrieval filter.

## Consequences

- An extension's documents and search become declarations a reviewer can read and a check can
  verify, with the same namespacing and reserved names as its commands.
- Access and site scope for contributed content are enforced by the platform's seams, not
  re-implemented per extension.
- Follow-up work: the two manifest sections and their schema in the AEOS spec; the gold document
  object and its RAG projection for contributed sources (this depends on ADR-079's projection
  being built for documents, which today still take the interim path); the provider interface
  exported from the search engine with a test that a provider cannot return a row the asker may
  not read; lint rules and the `ext-check` action; the `doctor` check; migrating the built-in
  providers onto the same interface so there is one, not two.
