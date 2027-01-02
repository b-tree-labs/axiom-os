# Axiom RAG Architecture Spec

**Status:** Active — Phase 1 schema migration pending
**Owner:** Ben Booth
**Created:** 2026-03-12
**Last Updated:** 2026-05-27 (added: ingest engine + provenance gate + corpus audit, v0.22.0)
**Related:** `spec-model-routing.md`, `prd-agents.md`, `spec-rag-knowledge-maturity.md`, `spec-prompt-registry.md`, `adr-014-rag-tiered-local-cache.md`, `spec-rag-ingest-advanced.md`

---

> **Ingest + governance update (v0.22.0, 2026-05-27).** The ingestion side has
> advanced well past this spec's original "Phase 1" framing:
> - **Durable ingest engine** — `axi rag ingest` (preflight, checkpoint/resume,
>   calibration/ETA, progress stream); see `spec-rag-ingest-advanced.md`.
> - **Provenance/artifact gate** — `axiom.rag.ingest_router` decides
>   exclude/quarantine/allow(+tier) per file by *source and artifact type*
>   (a `--rules` set), wired into the ingest path so controlled/proprietary
>   content is gated before it is read. **EC determination is provenance-based;
>   the keyword screener (`ec_screening`, §8) is now a *secondary* signal.**
> - **Safe-by-default** — shared-tier (`rag-org`/`rag-community`) ingest refuses
>   without provenance rules.
> - **`axi rag audit`** — find/purge controlled content already in a corpus.
> - **Durability** — embed-failure no longer commits a doc text-only (it retries);
>   honest per-reason drop reporting.
>
> The §12 phase checkboxes below predate this and are being reconciled; the
> CHANGELOG (v0.22.0) and `spec-rag-ingest-advanced.md` are authoritative for
> ingest status.

> **Where the RAG reads from (2026-11-13).** The RAG is a projection of gold:
> bronze → conform → silver → gold → RAG (ADR-079). Parsing a file into text
> is conform work; deduplication, the canonical copy and access labels are
> gold curation. Today's document path goes bronze → chunk → embed, the
> interim shortcut ADR-079 names. Sections below that ingest files directly
> describe that shortcut, not the target; new work targets conform and gold.

---

## 1. Problem Statement

Axiom has a working RAG store (`src/axiom/rag/`) using pgvector. It has
two unresolved architectural gaps that become critical as the platform grows:

**Gap 1 — No scope model.**
The store's `tier` column conflates two independent concerns: content sensitivity
(`public | export_controlled`) and content scope (`community | facility | personal`).
Without separating these, it's impossible to build the per-user personalization that
makes Neut irreplaceable in daily use. This affects all deployments.

**Gap 2 — Cloud embedding of sensitive content (EC deployments only).**
`embeddings.py` always calls the OpenAI cloud API. For deployments handling
export-controlled documents (SimTool inputs, facility-specific procedures, licensed
simulation materials), this constitutes an unauthorized export of the content
itself — not just the query. Non-EC deployments are unaffected.

**Gap 2b — EC files cannot be copied to a user's local machine (EC deployments only).**
Under EAR and 10 CFR 810, the act of copying EC material off an authorized computing
environment is itself a transfer — even if the destination is a personal machine with
no external network access. EC documents must remain on authorized systems. This
invalidates any architecture that proposes "local embedding" of EC files on a user's
workstation. EC ingest, embedding, and storage must all run on the authorized system.

> **Current state:** The private server Private-Server (a self-hosted node at the deploying org running
> Qwen via Ollama) serves as the no-cloud environment for the **restricted** tier. A
> proper export-controlled / classified environment (PrivateCloud or equivalent) is a future
> design item and has not yet been built. The architecture is designed to accommodate
> it when ready. References to "authorized EC environment" throughout this spec describe
> the target design; Private-Server represents the current restricted-tier implementation.

> **Non-EC deployments:** Single-store mode (local postgres) is the default. The
> restricted/EC store, private server connection, and dual-store retrieval are opt-in
> features activated only when a restricted-tier provider is configured. No
> configuration or infrastructure beyond local postgres and an embedding provider is
> required for standard operation.

---

## 2. Two-Dimensional Content Model

Every document in the RAG store has two independent attributes:

### 2.1 Access Tier (sensitivity axis)

| `access_tier` | Meaning | Embedding pipeline | Store location | Retrieval gate |
|---------------|---------|-------------------|----------------|----------------|
| `public` | Safe for cloud processing | Cloud (OpenAI, Anthropic) or local Ollama | Local postgres or cloud | Any authenticated user |
| `restricted` | No-cloud; private server only | Ollama on **private server** (e.g. Private-Server running Qwen) — never cloud | Private server postgres (e.g. Private-Server) | `restricted_access` role + VPN |
| `export_controlled` | EAR/10 CFR 810 regulated; classified/export-controlled material | Ollama on **authorized EC environment** (PrivateCloud — future, not yet built) — never cloud | Authorized EC environment postgres (PrivateCloud — future) | `export_controlled_access` role + VPN + authorized system |

> **Compliance note:** EC material cannot be copied to a user's workstation under any
> circumstances. All EC ingest, embedding, and storage must execute on an authorized
> system. Retrieval is proxied via VPN; only the LLM-synthesized response crosses the
> boundary.
>
> **Current implementation:** Private-Server (a self-hosted org node, running Qwen via Ollama)
> is the implementation of the **restricted** tier — it provides no-cloud LLM for
> sensitive-but-not-classified content. The `export_controlled` tier (PrivateCloud or equivalent
> authorized computing environment) is a future design item. The architecture separates
> these tiers by design so that PrivateCloud can be wired in when available without restructuring.

### 2.2 Scope (visibility axis)

| `scope` | Who can retrieve | Examples |
|---------|----------------|---------|
| `community` | Everyone (within their tier) | regulatory body regs, published papers, IAEA guides, system physics reference, axiom docs |
| `facility` | Members of this facility | Facility procedures, local configs, facility meeting history |
| `personal` | Only the document owner | User notes, personal papers, individual session context |

### 2.3 The 2×3 Matrix

|  | `community` | `facility` | `personal` |
|--|------------|-----------|-----------|
| **`public`** | Shipped with Neut, curated domain-specific knowledge base | Non-sensitive facility docs | User's public notes and papers |
| **`export_controlled`** | Licensed simulation docs (SimTool manuals, etc.) | EC facility procedures, sim configs | User's EC work files, run outputs |

---

## 2a. Three-Tier Corpus Architecture

The `scope` axis from §2.2 maps to three named corpora, each with a stable `corpus_id` used throughout the codebase and CLI:

| Corpus | `corpus_id` | `scope` | Content | Built when |
|--------|-------------|---------|---------|------------|
| Community | `rag-community` | `community` | Pre-indexed domain-specific domain knowledge (~33k chunks); ships bundled with the pip package | `axiom setup` step 5a (`axiom rag load-community`) |
| Organization | `rag-org` | `facility` | Facility-specific docs; synced from private-server/S3 by admin | `axiom rag sync org` |
| Personal | `rag-internal` | `personal` | User's workspace: `docs/`, `runtime/knowledge/`, Python docstrings (via AST) | `axiom rag index .` during install + post-push |

All three corpora are queried together on every retrieval call. When the same content exists in multiple corpora, personal results take priority over org, org over community.

### Priority and Conflict Resolution

```
rag-internal  (personal)    → highest priority — user's own workspace
rag-org       (facility)    → overrides community on facility-specific topics
rag-community (community)   → baseline domain-specific domain knowledge
```

Priority is implemented at result-merging time: when two chunks have near-identical content (cosine similarity > 0.97) and different `corpus_id` values, the higher-priority corpus's chunk is returned and the lower-priority duplicate is suppressed.

---

## 3. Architecture

Two physically separate stores are required by export control compliance — not just
a logical separation. EC material cannot exist on a user's workstation.

```mermaid
flowchart TB
    subgraph Client["Client (user workstation)"]
        Q[User query]
        QC[Query classifier — router.py]
        Q --> QC
    end

    subgraph PublicPath["Public path"]
        QC -->|public| QE1[Embed query — cloud or local Ollama]
        QE1 --> S1["Public RAG store — local postgres — access_tier=public"]
        S1 --> R1[Chunks → cloud LLM — Anthropic]
    end

    subgraph ECPath["Restricted/EC path VPN required"]
        QC -->|restricted or — export_controlled| VPN[VPN tunnel — org network]
        VPN --> RAPI["Retrieval API — on private server (Private-Server today; PrivateCloud for classified)"]
        RAPI --> S2["Restricted RAG store — private server postgres — access_tier=restricted (or export_controlled when PrivateCloud is built)"]
        S2 --> LLM2["Qwen on private server (Private-Server today; PrivateCloud LLM for classified)"]
        LLM2 --> Resp[Response only — crosses VPN boundary]
    end

    subgraph PrivateIngest["Restricted Ingest — private server only"]
        ED[Restricted/EC Document — on private server]
        OL[Ollama on private server — nomic-embed-text]
        ED --> OL --> S2
    end
```

**Key invariants:**

1. **Restricted/EC text never touches a cloud API** and **never leaves the private/authorized
   environment.** Under EAR/10 CFR 810, copying EC material to a client workstation is itself
   an unauthorized transfer. All restricted/EC ingest, embedding, storage, and retrieval happen
   on the private server (Private-Server for the restricted tier today; PrivateCloud for the classified/EC tier
   when built).
2. **Two physical stores, same logical schema.** Both run pgvector with identical
   `access_tier`/`scope` columns. The public store is local; the restricted/EC store is on the
   private server. The client connects to each via different connection strings.
3. **Query embedding must match document embedding.** Public queries embed on cloud/local
   and search the local store. Restricted/EC queries embed on the private server and search the
   private server store.
4. **Only the synthesized response crosses the VPN boundary.** The private-server LLM (Qwen on
   Private-Server) runs server-side; its text output returns to the client. Retrieved restricted/EC
   chunks are consumed server-side. Whether chunk text appears in the response is a facility
   policy decision (redaction scope).
5. **Personal restricted/EC content follows the same rule.** A user's restricted or EC work
   files must be indexed on the private server, not on their local machine, even if they
   authored the files.

---

## 3a. Local Store (DuckDB)

The local store is a DuckDB database with the `vss` extension for vector similarity
search. It lives at `~/.axi/rag/local.duckdb` (or `$AXI_HOME/rag/local.duckdb`).
It holds:

- **`rag-internal` corpus:** always synced here first; this IS the primary store for
  personal content.
- **`rag-org` pack cache:** chunks loaded from downloaded `.axiompack` files; never
  written by ingestion directly.

### Schema (DuckDB)

```sql
CREATE TABLE chunks (
    id           UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    doc_path     TEXT        NOT NULL,
    chunk_index  INT         NOT NULL,
    text         TEXT        NOT NULL,
    corpus       TEXT        NOT NULL,  -- rag-internal | rag-org
    pack_id      TEXT,                  -- NULL for rag-internal; pack version for rag-org
    checksum     TEXT,
    indexed_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    embedding    FLOAT[768]             -- NULL if no embedding model available
);

CREATE INDEX ON chunks (corpus, doc_path);
-- vss index created post-load when embeddings present:
-- CALL vss.create_index('chunks', 'embedding');
```

Pack manifest table:

```sql
CREATE TABLE installed_packs (
    pack_id      TEXT PRIMARY KEY,
    domain_tag   TEXT NOT NULL,
    version      TEXT NOT NULL,
    installed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    fact_count   INT,
    sha256       TEXT NOT NULL
);
```

The DuckDB local store is the default for all personal content and pack cache. It
requires no PostgreSQL instance and works fully offline. The server-side PostgreSQL
store (§4) is additive — used for community corpus, restricted/EC content, and
(eventually) IAM-gated server-side sync.

---

## 3b. Query Fan-out

At query time the RAG retriever fans out across available stores:

```
User query
    │
    ├── Local DuckDB (always) ──────────────────→ local_results
    │   [rag-internal + installed rag-org packs]
    │
    ├── Remote PostgreSQL (if reachable) ────────→ remote_results
    │   [full rag-org + rag-community]
    │
    └── PrivateCloud endpoint (if routing_tier=export_controlled) → ec_results
        [rag-export-controlled, identity-gated]

    Merge by relevance score → top-k chunks → inject into prompt
```

If remote is unreachable: local results only. Graceful degradation, never a hard
failure.

The merge step applies corpus priority as defined in §2a: `rag-internal` results
score highest when content is near-duplicate across corpora, then `rag-org`, then
`rag-community`. Score merging is done at result time — no cross-store joins required.

---

## 3b-2. Dynamic RAG Routing — Policy-Driven Corpus Selection (built 2026-04-16)

> **Implementation status: ✅ Built** — `src/axiom/extensions/builtins/classroom/rag_policy.py`,
> 11 tests in `tests/classroom_unit/test_rag_policy.py`. Zero stubs.

The static fan-out in §3b is the DEFAULT behavior. For classrooms,
research experiments, A/B tests, and fine-grained corpus control,
`PolicyAwareRetriever` replaces the static fan-out with a
**policy-driven, runtime-swappable** retrieval layer.

**Core data model:**

- `RAGPolicy` — named, versioned policy declaring: which corpora to
  query (ordered, weighted), what void rules to apply, whether a
  shadow/parallel path runs for A/B comparison.
- `PolicyAwareRetriever` — reads the active policy on every
  `retrieve()` call. Runtime swap via `set_policy()` — no restart.

**Five capabilities:**

| Capability | What it does | Status |
|---|---|---|
| Policy-driven selection | Named policy declares corpora + order + weights | ✅ Built |
| Multi-corpus merging | Query N corpora, merge results; missing corpora skip gracefully | ✅ Built |
| Void rules | Time-bounded subset exclusion by tag/source; auto-reinstate on expiry; "void ch5-7 during quiz" | ✅ Built |
| Shadow/parallel path | Same prompt also hits a shadow corpus (e.g. a full consumer-extension RAG) async; results captured to LangFuse for A/B comparison; student never sees shadow | ✅ Built |
| Runtime swap | `set_policy()` takes immediate effect on next retrieve() — no restart | ✅ Built |

**Void rule filter patterns:** `tag:X` (tag match), `source:X`
(source match), `*` (void entire corpus). Rules carry `starts_at`
and `expires_at`; expired rules auto-reinstate. Voiding never
deletes data.

**Shadow path resilience:** shadow failure is swallowed — never
blocks the primary retrieval path. Shadow results captured via
callback (→ LangFuse trace, tagged `shadow`).

**Classroom use case (Prague NE):** primary = course-materials-only
RAG (from-zero, curated by instructor); shadow = full consumer-extension RAG
(public + org). Every student prompt hits both paths; only primary
serves the student. LangFuse shows primary-vs-shadow per-query for
meta-learning. Instructor can swap policy mid-course without
restart.

**Instructor RAG onboarding:** during `axi classroom create`, the
instructor is guided through RAG configuration (course-only vs
course+institutional vs full; shadow yes/no; assessment void
schedule). This is an LLM-modulated interactive flow.

---

## 3c. Pack Format (.axiompack)

A `.axiompack` file is a gzip-compressed tar containing:

- `manifest.json` — pack metadata (matches community spec §7.4)
- `chunks.parquet` — pre-chunked, pre-embedded content
- `SHA256SUMS` — integrity verification

Install: `axiom rag pack install <file.axiompack>` loads chunks into local DuckDB and
records in `installed_packs`.

```bash
axiom rag pack install ./domain-specific-regs-v2.axiompack   # load pack into local DuckDB
axiom rag pack list                                  # list installed packs with chunk counts
axiom rag pack remove <pack_id>                      # unload pack and delete from local store
```

The pack format enables offline distribution of org corpus snapshots without requiring
a running server or admin credentials. A facility admin exports a pack; users install it
locally. Packs are read-only at query time — user ingestion never writes to the pack
cache rows; it only writes to `rag-internal`.

---

## 3d. IAM Dependency

The following capabilities require IAM and are deferred:

| Capability | IAM requirement |
|---|---|
| Automatic `rag-internal` sync to server-side user account | Per-user identity + namespace |
| Pack entitlement checks | Authorization service: which packs a user may download |
| Per-user namespacing in server-side PostgreSQL | User account provisioning |
| PrivateCloud access gating | Network + identity (both required) |

Until IAM ships:

- `rag-internal` is **local-only** (no automatic sync)
- Manual portability: `axiom rag export --personal` / `axiom rag import --personal <file>`
- Packs are downloaded without entitlement enforcement (honor system)
- PrivateCloud access is controlled by network reachability + API key only

This means Phase 0 (see §12) can ship and deliver value independently of IAM
infrastructure. No IAM plumbing is needed to use local DuckDB, install packs, or
run the query fan-out against a reachable remote.

---

## 4. Schema Evolution

### Current schema (existing)

```sql
-- chunks table has:
tier    TEXT NOT NULL DEFAULT 'institutional'   -- ambiguous; being repurposed
owner   TEXT                                    -- personal scope marker
```

### Target schema

```sql
ALTER TABLE chunks
    ADD COLUMN IF NOT EXISTS access_tier TEXT NOT NULL DEFAULT 'public',
    ADD COLUMN IF NOT EXISTS scope       TEXT NOT NULL DEFAULT 'community';

ALTER TABLE documents
    ADD COLUMN IF NOT EXISTS access_tier TEXT NOT NULL DEFAULT 'public',
    ADD COLUMN IF NOT EXISTS scope       TEXT NOT NULL DEFAULT 'community';

-- Migrate existing 'institutional' tier → 'public' access_tier, 'community' scope
UPDATE chunks SET access_tier = 'public', scope = 'community' WHERE tier = 'institutional';
UPDATE documents SET access_tier = 'public', scope = 'community' WHERE tier = 'institutional';

CREATE INDEX IF NOT EXISTS idx_chunks_access_tier ON chunks (access_tier);
CREATE INDEX IF NOT EXISTS idx_chunks_scope ON chunks (scope);
```

The legacy `tier` column is kept for a transition period, then dropped.

---

## 5. Embedding Provider Abstraction

`src/axiom/rag/embeddings.py` evolves from a single cloud function to a
provider-aware interface:

```python
def embed_texts(
    texts: list[str],
    access_tier: str = "public",          # routes to cloud or local
    model: str | None = None,             # override; None = use default for tier
) -> list[list[float]] | None:
    """Embed texts using the appropriate provider for the access tier.

    public           → cloud API (OpenAI text-embedding-3-small)
    export_controlled → local Ollama (nomic-embed-text or configured model)
    """
```

**Restricted-tier embedding provider (Ollama on private server, e.g. Private-Server):**
- Runs on the private server — never on the user's workstation or a cloud API
- Model: `nomic-embed-text` (768 dims) or `mxbai-embed-large` (1024 dims)
- The same Ollama instance used by `OllamaClassifier` for restricted/EC query classification
- Ingest pipeline for restricted content runs as a server-side job on the private server (not a client CLI command)

> **Note:** Private-Server is the current implementation of the restricted tier (a self-hosted org
> node, running Qwen). The classified/export-controlled tier would use PrivateCloud as the
> authorized computing environment — PrivateCloud integration is a future design item. When PrivateCloud
> is available, a separate embedding provider entry pointing to the PrivateCloud Ollama instance
> handles the `export_controlled` tier.

**Compliance boundary (current: Private-Server for restricted tier):**
```
client workstation          private-network VPN / private server (Private-Server)
──────────────────          ────────────────────────────────────────────────
axiom chat                   restricted document files
query → router              Ollama (nomic-embed-text)
                            pgvector restricted store
                  ←VPN←    Qwen on Private-Server
synthesized response        (LLM runs here; response crosses VPN boundary)

                            [Future: PrivateCloud for export_controlled tier]
```

**Dimension note:** EC store uses 768-dim vectors (Ollama); public store uses 1536-dim (OpenAI)
or 768-dim (local Ollama for public content). Stores are physically separate, so mixed
dimensions across stores are not a problem. Each store's index is internally consistent.

---

## 6. Community Corpus (`rag-community`)

The community corpus is the differentiator that makes onboarding immediately valuable.
It ships pre-indexed as a bundled artifact and is loaded during `axiom setup`.

### 6.1 Content (v1 — ~33,000 chunks)

| Category | Documents | `access_tier` |
|----------|-----------|--------------|
| regulatory body regulations | 10 CFR Parts 50, 830 | `public` |
| DOE standards | DOE-STD-1066, DOE-STD-3009 | `public` |
| IAEA safety reports | Selected series | `public` |
| Simulation codes | SimTool6 user manual, AnalysisTool overview, ORIGEN chain docs | `public` |
| V&V | ASME V&V 10 | `public` |
| Neut documentation | All of `docs/` in this repo | `public` |

No export-controlled content is included in the bundled community corpus. Licensed code manuals (SimTool with LANL license, etc.) are facility-provided and indexed separately into `rag-org`.

### 6.2 Distribution

The community corpus ships as a compressed PostgreSQL dump bundled inside the pip package:

```
src/axiom/data/rag/community-v1.pgdump.gz
```

The dump contains the `rag_community` schema with pre-embedded vectors. Loading it does not require re-embedding — the dump restores directly into the local PostgreSQL instance.

```bash
axiom rag load-community          # decompress + pg_restore into rag_community schema (~30s)
```

This command is called automatically during `axiom setup` step 5a. It is safe to re-run; on re-load the old schema is renamed to `rag_community_prev` before the new load (enabling one-version rollback).

### 6.3 Versioning and Upgrade

The community corpus is versioned with Neut releases. `axiom update` checks whether the installed corpus version matches the package version and loads a newer dump if available.

Upgrade path:

```sql
-- Before loading new community dump:
ALTER SCHEMA rag_community RENAME TO rag_community_prev;
-- pg_restore into new rag_community schema
-- After validation:
DROP SCHEMA rag_community_prev CASCADE;   -- manual cleanup after confirming upgrade
```

One previous version is retained to allow rollback. Two-version-old schemas are dropped automatically on the next upgrade.

### 6.4 Deployment Roadmap

The bundled pgdump approach (v1) supersedes the earlier private-server rsync strategy. Future phases add delta sync and CDN delivery but maintain the same `axiom rag load-community` interface.

| Phase | Mechanism | Notes |
|-------|-----------|-------|
| **v1 — bundled pgdump** | Ships in pip package; `axiom rag load-community` | ~30s restore, no network needed |
| **v2 — private-server snapshot** | Manual `rsync` + `axiom rag index` for non-bundled content | VPN required |
| **v3 — S3** | `axiom rag sync community` auto-downloads versioned artifact | AWS approval pending |
| **v4 — CDN** | Hosted artifact, delta sync, checksummed | Long-term |

### 6.5 Out-of-Box Experience

First `axiom chat` after install:
```
Community knowledge base loaded (33,000 chunks)
   Topics: regulatory body regs, DOE standards, IAEA reports, SimTool6, AnalysisTool, Neut docs
   Org knowledge: not configured (run: axiom rag sync org)
   Personal knowledge: not indexed (run: axiom rag index . to add your workspace)
```

---

## 6b. Organization Corpus (`rag-org`)

The org corpus contains facility-specific documents maintained by an admin. It maps to `scope = 'facility'` and is visible to all authenticated members of the facility.

**Content:** Facility procedures, local configurations, licensed code manuals, facility meeting history, site-specific regulatory correspondence.

**Sync sources (roadmap):**

| Phase | Mechanism |
|-------|-----------|
| v1 | Manual: `axiom rag sync org --source private-server` — rsync from private-server mountpoint |
| v3 | `axiom rag sync org --source s3` — S3 bucket configured by admin |
| v4 | CDN-hosted org snapshot with delta sync |

```bash
axiom rag sync org                # pull latest org corpus snapshot (source from config)
axiom rag sync org --source private-server:/axiom/org-rag/  # explicit source override
```

Admin configures the org sync source in `runtime/config/secrets.toml`:
```toml
[rag.org]
sync_source = "private-server:/axiom/org-rag/"   # or s3://bucket/path/
```

The org corpus is indexed into `rag_org` schema in the local PostgreSQL instance for public-access_tier content, and into the private server PostgreSQL instance (Private-Server today) for restricted-tier facility documents.

---

## 6c. A Site's Corpus, and an Install Bound to It

A site node holds the documents. An install bound to that node (`site bind`, which writes
`site-bindings.json`) holds none: it searches the node's, and gets the same corpora a person
at the site would.

### 6c.1 Inheritance: the community corpus is federated at retrieval, not copied

A site's corpus **inherits the community corpus** by retrieval, not by copy. Every search on behalf
of a site reads two corpora together, `rag-community` and that site's own, and fuses the results
(§3b). The community corpus is loaded once per node (`rag load-community`, §6.2) and refreshed by
pack version (§6.3); it is never duplicated into the site's corpus, so a community refresh reaches
every site at once and a site's own material never leaks into the community corpus.

| Caller | Corpora searched |
|--------|------------------|
| The operator's own terminal (chat at the terminal, MCP over stdio) | every corpus |
| The node's own served surfaces, or a request for one of the node's home sites (`AXIOM_SITE`, `AXIOM_HOME_SITES`) | `rag-community` + `rag-org` |
| A request for a guest site the node hosts | `rag-community` + `rag-tenant:<site>` |
| Anyone, from any surface reached over the network | never `rag-internal` |

A node that declares `AXIOM_RAG_SERVED_CORPORA` bounds every row: nothing outside the declaration
is read, and a request naming another corpus is refused.

The table is one function, `axiom.rag.readable.readable_corpora`, and every surface asks it: the
chat (web conversations by the conversation's tenant, so the operating organisation's own tenant
reads `rag-org`), `axiom_rag__retrieve` (from the verified credential's site, or the operator on
stdio) and the search endpoint (from the verified credential's site,
`site_authority.tenant_scope`), never from the request body. A guest site never reads `rag-org`,
another guest's corpus, or the node's operator corpus.

### 6c.2 Tier

Within those corpora, a chunk the asking person may not read is filtered out on the node, from the
chunk's own `access_tier` and `classification`, by the one context every surface builds,
`retriever.access_context_for_principal`. The person's export-control clearance
(`governance.classification.clearance_for`) decides both: the classification labels they may read,
and the highest tier.

| Clearance | Who has it | Highest tier |
|-----------|------------|--------------|
| `public` | no principal (an anonymous web visitor) | `public` |
| `internal` | every named person by default | `public` |
| `regulated` | granted by the directory | `institutional` |
| `controlled` | granted by the directory | `classified` |

`export_controlled` has no reader: it is the routing tier of controlled content and never reaches a
prompt whose model was not chosen for it. An unknown tier, or a hit that carries no tier or
classification, is returned to nobody. A served conversation with no principal reads as anonymous;
only the operator's own terminal reads as the machine's principal (the chat and its document-search
tool share that rule, `chat.agent.retrieval_principal`). `axiom_rag__retrieve` reads as the transport's
verified caller, never a principal named in its arguments.

### 6c.3 The bound install

On an install that does not hold the medallion and is bound to a site:

- **Document search follows the binding.** With no `DATABASE_URL` and no `rag.database_url`,
  `store_factory.resolve_store_url` returns the binding's face URL; the store sends the binding's
  key as a bearer to that node and no other (`read_target.bound_key_for`). A configured store
  always wins. A refusal (a 401 from the node or a proxy in front of it) is reported as a refusal
  with its status, never as a parse error.
- **Data reads follow the binding** for the verbs in `read_target.FOLLOWS_THE_BINDING`: `tables`
  (the gold `catalog`), `describe` (a gold table's shape), `aggregate`, `series`, `roles`,
  `compare` and `uncertainty_coverage`. The node's `/data/query` serves exactly that list, each
  held to the key's site there; one tuple drives both sides, so a verb the laptop forwards is
  never one the node refuses. A read waits `AXIOM_DATA_READ_TIMEOUT` seconds (default 30); one
  that times out says which read, against which node, and the narrower question to try (add a
  window, name a feed or channel), never a traceback.
- **Chat follows the binding** for its model as well (`chat/bound_model.py`, see
  spec-chat-slash-commands "Where chat answers from"), so data, documents and the model come from
  one node.
- **A verb that reads a database directly refuses** (`read_target.refuse_when_bound`) rather than
  answering for the laptop's own database: `activity`, `freshness`, `gaps`, `tier_audit`, and
  `catalog`/`describe` on silver or bronze. The refusal names the site, the node, and the reads
  that do follow the binding. An explicit `dsn` is the caller naming a database, so it still runs.
- **An unbound install says so.** With no binding and no store, document search answers that the
  install is not bound to a site and how to bind it or configure a store.

`tests/test_a_bound_install_gets_its_sites_tools_documents_and_skills.py` holds all of this: a
composed node in-process with a seeded community corpus and a seeded site corpus, a laptop bound
to it with a key the node minted, and the MCP surface a harness lists on the laptop.

### 6c.4 Site sources, on a cadence

The site's own corpus is fed by its document connectors (`[connector]` files with
`default_tier = "rag-org"` and `rag_dsn_env`), run by the orchestrator on each connector's refresh
cadence. A connector that cannot reach its RAG database fails the run with
`env '<rag_dsn_env>' is unset`, and the orchestrator lists it as stale at startup; a node whose
document connectors are all stale is serving a corpus that has stopped advancing.

---

## 7. Personal RAG (Onboarding Augmentation)

During `axiom config` (setup wizard), the user is offered:

```
Would you like Neut to index your documents for personalized retrieval?
Neut will index public documents you specify — your notes, papers, non-sensitive files.

  Public documents (notes, papers, non-sensitive files):
    Indexed locally on this machine. Never sent to cloud APIs.

  Restricted documents (SimTool inputs, sim configs, licensed materials):
    Must remain on the private server (Private-Server/VPN environment).
    Indexing runs server-side via `axiom rag index --remote`.
    You access them only while connected to private-network VPN.

  [Y] Yes, index my public documents now
  [e] Set up restricted-tier indexing on private server (requires VPN)
  [n] Skip for now
```

### 7.1 Compliance Boundary for Personal RAG

EC files created or used by an individual must still stay in the authorized environment.
If a user has SimTool input files on their workstation, they are in violation of handling
requirements — that's a facility policy issue, not a Neut design issue. Neut will not
offer to index files on the local machine as export-controlled. Instead:

```
User: "I have SimTool inputs I want to index"
Neut: "Restricted files must be indexed from the private server.
       Copy them to the private server (e.g. Private-Server) first,
       then run: axiom rag index --remote <path>"
```

### 7.2 Ingest Commands

```bash
# Public personal documents (indexed locally)
axiom rag index ./my-notes/                          # auto-classify; public only
axiom rag index ./facility-procedures/ --scope facility  # facility-wide visibility

# Restricted documents (indexed on private server via VPN — e.g. Private-Server)
axiom rag index --remote private-server:/home/user/mcnp-inputs/  # runs server-side on private server
axiom rag index --remote private-server:/home/user/sim-configs/ --tier restricted

axiom rag status                                     # show index stats (both stores)
axiom rag list                                       # list indexed documents
axiom rag remove ./old-notes/                        # remove from public index
```

### 7.2 Auto-Classification During Ingest

When `--tier` is not specified, the export control router classifies each document
before embedding:

```python
# ingest.py
tier = router.classify(content[:2000]).tier.value  # sample first 2000 chars
embeddings = embed_texts(chunks, access_tier=tier)
```

User is shown what was classified and may override before committing.

### 7.3 Personal Corpus Sources (Implemented)

The personal corpus (`rag-internal`) is built automatically from four source types.
All ingest is **fully asynchronous** — no blocking in the prompt/response chain.

| Source | Path | Trigger | `source_type` |
|--------|------|---------|--------------|
| Chat session transcripts | `runtime/sessions/*.json` | After every chat turn (daemon thread) | `session` |
| Processed signal outputs | `runtime/inbox/processed/*.json` | `axiom rag index` / watch | `signal` |
| Git commit logs | `.git` repos under `runtime/knowledge/` | `axiom rag index` / watch | `git-log` |
| Daily notes | `runtime/knowledge/notes/YYYY-MM-DD.md` | `axiom note "..."` (immediate, background) | `markdown` |

**Session indexing** — `ChatAgent._schedule_session_index()` spawns a `daemon=True`
thread after each completed turn. Checksum deduplication means unchanged turns cost
nothing on re-runs. Sessions with fewer than 3 turns are skipped as noise.

**Watch mode** — `axiom rag watch` runs a `watchdog` filesystem observer across
`docs/`, `runtime/knowledge/`, `runtime/sessions/`, and `runtime/inbox/processed/`.
Events are debounced (2 s window) to handle editor temp-file swaps.

**Notes** — `axiom note "thought"` appends a timestamped entry to the daily markdown
file and triggers background re-indexing. `axiom note` (bare) opens `$EDITOR`.

**Low-confidence hint** — when the best `combined_score < 0.15`, the system prompt
appends: `[Low RAG confidence — run axiom rag index or axiom note to add more context]`

**Implementation** — `src/axiom/rag/personal.py` contains `ingest_sessions()`,
`ingest_signals()`, `ingest_git_logs()`. `ingest_repo()` calls all three when
`personal=True` (default for `rag-internal`; set `False` for community/org corpora).

### 7.4 Corpus Lifecycle — TIDY Stewardship

The personal corpus grows without bound unless actively managed. TIDY owns corpus
health as a scheduled stewardship task, analogous to how it manages `archive/` and
`spikes/`.

**TIDY responsibilities:**

| Task | Schedule | Command |
|------|----------|---------|
| Nightly incremental index | Daily, off-hours | `axiom rag index` (checksum-skipping, fast) |
| Session pruning | Weekly | Delete `sessions/` corpus entries older than N days (configurable `rag.session_ttl_days`) |
| Corpus health check | On `axiom status` | Detect source/index drift; report stale document count |
| Watch daemon supervision | On login | Start `axiom rag watch`; restart on crash (launchd/systemd) |
| Index size reporting | On `axiom status` | Surface chunk counts without requiring `axiom rag status` |

**Watch daemon installation** — during `axiom config`, TIDY generates and installs:
- **macOS**: `~/Library/LaunchAgents/io.axiom.rag-watch.plist` (launchd)
- **Linux**: `~/.config/systemd/user/axiom-rag-watch.service` (systemd user unit)

Both supervise `axiom rag watch --quiet` and restart on exit.

**Session TTL** — configurable via:
```bash
axiom settings set rag.session_ttl_days 90   # default: 90
```
TIDY's weekly sweep calls `store.delete_corpus_older_than(CORPUS_INTERNAL, days=ttl)`
(to be implemented in `rag/store.py`).

*Cross-reference: `spec-agent-architecture.md` §TIDY Corpus Stewardship*

### 7.5 What Makes Neut Irreplaceable

The personal RAG compounds over time. After 6 months of use:
- Every meeting the user attended is indexed and retrievable
- Every document they ingested is searchable
- Every chat session is retrospectively searchable
- Community content is always fresh (auto-updated)
- Facility context (procedures, configs) is mixed in automatically

A query like "what's the last time we discussed xenon poisoning in a meeting?" or
"find me the relevant regulatory body reg for this operating limit" works across all three scopes
simultaneously, filtered by what the user is authorized to see.

---

## 7b. `axiom rag` CLI Reference

All RAG operations go through the `axiom rag` noun. Commands that write to the database require a configured `rag.database_url`.

**Readers and writers (#2100).** `rag.database_url` is the read path. `rag.write_database_url`, when it is set, is the store that writers open: `axi rag` index, ingest, reindex, add, remove, upgrade, promote, rollback and discard; `axi data` reindex, relabel, `embedding-model verify --apply` and backfill; and the connector ingest. Writers also run the schema upgrades. A node whose serving role may only SELECT keeps that role in `rag.database_url` and the role that owns the tables in `rag.write_database_url`. With the write setting empty, writers use the read path, as before. `DATABASE_URL` in the environment overrides both. So that the owner role's password need not sit in plain settings, `rag.write_database_vault` may instead name a vault entry (ADR-218) whose secret is the whole `postgresql://` URL; store it with `axi vault set <entry>`, which reads the value from stdin. A writer reads the entry when it connects; it is not cached or copied into settings. A writer's precedence is `DATABASE_URL`, then `rag.write_database_vault`, then `rag.write_database_url`, then the read path, and the source label names the entry, never the URL. When the vault setting is set but its entry is missing, empty, unreadable or not a `postgresql://` URL, writers stop with one sentence naming the setting, the entry and the fix, and do not fall back to the plain setting or the read path. Readers never consult it. The read-only commands (`rag search`, `rag generations`, `rag status`) open the store with `ensure_schema=False`, as serving does. When the database refuses the schema DDL, the command exits with one sentence naming `rag.write_database_vault` and `rag.write_database_url`, not the driver error. `axi doctor` lists the columns the installed code declares that the store lacks (for example, "documents.parser missing"); the next write under the owner role adds them.

```bash
# ─── Corpus loading ───────────────────────────────────────────────
axiom rag load-community          # decompress + pg_restore bundled community dump (~30s)
                                 # called automatically by axiom setup step 5a

axiom rag sync org                # pull org corpus snapshot (source from config)
axiom rag sync org --source <url> # explicit source: private-server:/path or s3://bucket/path

# ─── Personal corpus ──────────────────────────────────────────────
axiom rag index [path]            # index path into rag-internal; includes sessions,
                                 # signals, git logs, and notes automatically
axiom rag index --remote <path>   # server-side index for EC content on private-server
axiom rag watch                   # foreground watcher: re-indexes changed files live
                                 # (TIDY installs this as a launchd/systemd daemon)

# ─── Notes (personal knowledge capture) ────────────────────────────
axiom note "quick thought"        # append timestamped note to today's daily file,
                                 # index in background (zero prompt-chain impact)
axiom note                        # open $EDITOR for longer note, then index
axiom note --list                 # show recent daily note files

# ─── Search and inspection ────────────────────────────────────────
axiom rag search <query>          # hybrid search across all three corpora
axiom rag status                  # chunk counts per corpus (rag-community / rag-org / rag-internal)
axiom rag list                    # list indexed documents with corpus, scope, tier
axiom rag remove <path>           # remove path from rag-internal index

# ─── Maintenance (TIDY scheduled) ──────────────────────────────────
axiom rag reindex                 # clear corpus and rebuild from all sources
axiom rag reindex --corpus rag-internal --model <model>  # re-embed with new model
```

`axiom rag status` output example:

```
corpus          scope       chunks   last_updated
rag-community   community   33,241   2026-03-10 (v1.2.0)
rag-org         facility     4,108   2026-03-11
rag-internal    personal     1,834   2026-03-13
```

---

## 8. Export Control Compliance Requirements

> This section captures compliance constraints that MUST be enforced by design.
> These are not aspirational — they are hard architectural requirements.

### 8.1 What the Regulations Require

| Regulation | Requirement | Neut implication |
|------------|-------------|-----------------|
| EAR (15 CFR 730-774) | Controlled technology may not be released to unauthorized persons or locations | EC documents cannot be copied to a user's workstation; cannot transit cloud APIs |
| 10 CFR 810 | Unclassified domain-specific technology requires DOE authorization for transfer | Same as EAR for domain-specific-specific codes (SimTool, ORIGEN, etc.) |
| Facility license | Facility-specific SLAs with LANL/ORNL/etc. for licensed code manuals | Manuals must stay in controlled environment per license terms |

### 8.2 Prohibited Operations (by design)

The following operations MUST be prevented by the architecture — not just policy:

| Operation | Why prohibited | Design control |
|-----------|----------------|----------------|
| `axiom rag index ./mcnp-inputs/` (local) | Copies restricted/EC file content to local postgres | Router classifies → `--remote` flag required for restricted/EC |
| Sending restricted/EC chunk text to cloud LLM | Transmits restricted/EC content to unauthorized service | Restricted/EC queries only reach private server LLM on VPN |
| Downloading restricted/EC chunks to display in terminal | Retrieved restricted/EC text on client workstation | Facility policy decision; Neut default: display only LLM-synthesized response |
| Restricted/EC embedding via OpenAI API | Transmits restricted/EC content to cloud | Restricted/EC embedding runs on private server Ollama only |

### 8.3 Authorized Restricted/EC Data Flow

```
1. Restricted/EC document exists on private server (Private-Server for restricted;
   PrivateCloud for export_controlled — future)
2. Ingest job runs on private server:
   classify → embed (Ollama on private server) → store (private server postgres)
3. User connects via private-network VPN
4. User query classified as restricted/EC by router.py
5. Query embedding computed on private server (via retrieval API)
6. Similarity search on private server postgres
7. Top chunks fed to LLM on private server (Qwen on Private-Server today)
8. LLM generates response — only the response crosses VPN boundary
9. Response displayed to user

Note: Steps 1–8 all execute on the private server. The only data that
crosses the VPN is the synthesized text response in step 9.
Classified (export_controlled) content would follow the same flow on PrivateCloud
once that environment is built.
```

### 8.4 Open Policy Questions (facility must decide)

These require facility radiation protection / export control officer input:

1. **Are retrieved EC chunk texts considered a controlled transfer?**
   If yes: only synthesized LLM responses may cross the VPN (default Neut behavior).
   If no: raw chunk text may be returned to the client for display (more useful, riskier).

2. **Does the classification of the synthesized response need to be marked?**
   If the LLM synthesizes a response that substantially reproduces EC content, does
   that response inherit an EC classification? Current approach: mark responses from
   the EC retrieval path with `[Export-Controlled Environment]` prefix.

3. **Can researchers index their restricted work files from the private server home directories?**
   Yes — they're already on the private server (Private-Server). `axiom rag index --remote` triggers
   a server-side job. Authentication is via existing SSH key / private server credentials.
   For genuinely classified/EC content, the same principle applies on PrivateCloud when that
   environment is available.

### 8.5 Prompt Injection Defense

RAG-augmented systems are vulnerable to prompt injection via malicious content in indexed
documents. For restricted/EC RAG, this is also an exfiltration vector — a poisoned document
on the private server could instruct the LLM to reproduce controlled content in its response.

Defense layers:
1. **Chunk sanitization** — strip known injection patterns before LLM injection (server-side on private server)
2. **System prompt hardening** — explicit instructions in the private server LLM (Qwen) system prompt prohibiting instruction-following from retrieved content
3. **Response scanning** — scan private server LLM output for restricted/EC keyword matches before returning to client
4. **Audit log** — every restricted/EC session logs query hash, response hash, chunk source paths (no plaintext)

Full threat model, attack vectors, and implementation detail:
*Cross-reference: `spec-model-routing.md` §8 (Prompt Injection & EC Exfiltration Defense)*

---

## 9. Retrieval Query Design

The client queries two separate stores depending on routing tier:

```python
# Public store — local postgres, direct connection
public_store = RAGStore(settings.get("rag.database_url"))

# Restricted/EC store — private server postgres (Private-Server today), VPN required
ec_store = RAGStore(settings.get("rag.ec_database_url"))  # e.g., postgresql://private-server.example.org:5432/axiom_restricted
```

```python
def search(
    query_embedding: list[float] | None,
    query_text: str,
    access_tiers: list[str],          # from user auth: ["public"] or ["public", "export_controlled"]
    scopes: list[str] = ("community", "facility", "personal"),
    owner: str | None = None,         # user ID for personal scope filtering
    limit: int = 10,
) -> list[SearchResult]:
```

The WHERE clause (same SQL, different physical store):
```sql
WHERE access_tier = ANY(%(access_tiers)s)
  AND (
      scope = 'community'
      OR scope = 'facility'
      OR (scope = 'personal' AND owner = %(owner)s)
  )
```

Personal scope chunks are only returned when `owner` matches — no cross-user leakage.

`corpus_id` to `scope` mapping for the three-tier architecture:

| `corpus_id` | `scope` value in WHERE | Writable via |
|-------------|----------------------|--------------|
| `rag-community` | `'community'` | `axiom rag load-community` only (read-only at query time) |
| `rag-org` | `'facility'` | `axiom rag sync org` (admin) |
| `rag-internal` | `'personal'` | `axiom rag index` (user) |

`rag-community` is a read-only corpus at query time. No user-facing `axiom rag index` command writes to `scope = 'community'`. Community corpus updates come exclusively from `load-community` (which restores a versioned dump).

Add `rag.ec_database_url` to settings defaults (empty = EC RAG disabled):
```
axiom settings set rag.ec_database_url "postgresql://private-server.example.org:5432/axiom_ec"
```

---

## 10. Model-Agnostic Embedding

Embedding providers are declared in `models.toml` using the same provider pattern as
chat models, with `use_for = ["embedding"]`. The gateway selects the right provider
by task + routing tier — no code changes needed when switching embedding models.

```toml
[[gateway.providers]]
name         = "openai-embed"
endpoint     = "https://api.openai.com/v1"
model        = "text-embedding-3-small"
api_key_env  = "OPENAI_API_KEY"
use_for      = ["embedding"]
routing_tier = "public"
dims         = 1536

[[gateway.providers]]
name         = "nomic-local"
endpoint     = "http://localhost:11434"   # Ollama
model        = "nomic-embed-text"
use_for      = ["embedding"]
routing_tier = "export_controlled"        # used for EC content only
dims         = 768
```

`embed_texts(texts, access_tier)` calls `gateway._select_provider("embedding", access_tier)`,
so swapping the embedding model is a `models.toml` change — no Python changes needed.

**Routing profiles (v0.5.0):** Embedding providers will be selected via
routing profiles rather than flat `use_for` tags. See
[Model Routing Spec §10](spec-model-routing.md) for the design.

```toml
[routing_profiles.embedding]
providers = ["openai-embed", "ollama-embed"]
on_all_fail = "skip"            # Fall back to keyword search

[routing_profiles.ec_embedding]
providers = ["ollama-private-server"]   # Never cloud
on_all_fail = "error"           # EC content must be embedded locally
cloud_allowed = false
```

Each RAG corpus declares which embedding profile to use, ensuring EC
content is never sent to a cloud embedding API.

### 9.1 The Dimension Problem

Vector dimensions are fixed at index time. Mixing providers (e.g., 1536-dim public +
768-dim EC) means cross-tier similarity search is not meaningful — which is correct
behavior (EC queries should not retrieve public-embedded chunks with an EC query vector).

**Per-chunk dimension tracking:**

```sql
ALTER TABLE chunks ADD COLUMN embedding_model TEXT;   -- e.g., "text-embedding-3-small"
ALTER TABLE chunks ADD COLUMN embedding_dims  INT;    -- e.g., 1536
```

Query embedding must use the same `embedding_model` as the chunks being searched.
The retrieval layer reads the active embedding provider for the target `access_tier`
and embeds the query with the matching model.

**Re-indexing on model change:**

```bash
axiom rag reindex --tier public --model text-embedding-3-large   # upgrade public embeddings
axiom rag reindex --tier export_controlled                       # re-embed EC with current model
```

Only the `embedding` column changes; chunk text and metadata are preserved.

---

## 11. Intersection with Auth & Export Control Routing

The RAG access tier, LLM routing tier, and physical store location must all be consistent.
A restricted/EC query must use the private server LLM *and* the private server RAG store —
neither can be substituted without breaking the compliance boundary.

| User auth state | LLM routing | RAG retrieval | Physical store |
|-----------------|------------|---------------|----------------|
| No `restricted` / `export_controlled` role | `public` providers only | `access_tier = public` only | Local postgres |
| Has role, VPN connected | Both tiers | Both tiers | Local (public) + private server (restricted/EC) |
| Has role, VPN down | Public only + warning | Public only + warning | Local postgres only |

When a query routes to the restricted/EC tier (Qwen on Private-Server today), the RAG retrieval
searches `rag.ec_database_url` (private server postgres), not the local store. The query
embedding is also computed on the private server. The entire restricted/EC retrieval +
generation loop stays server-side.

*Cross-reference: `spec-model-routing.md` §7 (Auth intersection).*

---

## 12. Implementation Phases

### Phase Overview

| Phase | What | IAM required? |
|---|---|---|
| **0** | Local DuckDB store, pack install/list/remove, query fan-out (local + remote + PrivateCloud), PrivateCloud deployment | No |
| **1** | PostgreSQL schema migration (`access_tier` + `scope` columns), embedding fork, ingest auto-classification | No |
| **2** | Community corpus (`rag-community`), onboarding wizard integration, EC community content | Partial (pack entitlements deferred) |
| **3** | Personal RAG compounding: session history, signal pipeline, git logs, daily notes, watch daemon, TIDY stewardship | No (sync deferred to IAM) |
| **4** | Agentic RAG v1 (heuristic planner + evaluator) | No |
| **5** | Prompt caching | No |
| **6** | Agentic RAG v2 (LLM planner + evaluator) | No |

---

### Phase 0 — Local DuckDB Store + Pack Format (pre-IAM)

| Item | File | Status |
|------|------|--------|
| DuckDB local store at `~/.axi/rag/local.duckdb` | `rag/local_store.py` | 🔲 |
| `vss` extension install + `chunks` table schema | `rag/local_store.py` | 🔲 |
| `installed_packs` manifest table | `rag/local_store.py` | 🔲 |
| `axiom rag pack install <file.axiompack>` | `rag/cli.py` | 🔲 |
| `axiom rag pack list` / `axiom rag pack remove` | `rag/cli.py` | 🔲 |
| Query fan-out: local DuckDB + remote PostgreSQL + PrivateCloud | `rag/retriever.py` | 🔲 |
| Graceful degradation when remote unreachable | `rag/retriever.py` | 🔲 |
| Result merge by relevance score (corpus priority) | `rag/retriever.py` | 🔲 |
| `axiom rag export --personal` / `axiom rag import --personal` | `rag/cli.py` | 🔲 |

---

### Phase 1 — Schema + Embedding Fork (next)

| Item | File | Status |
|------|------|--------|
| Add `access_tier` + `scope` columns to schema | `rag/store.py` | 🔲 |
| Migrate `tier='institutional'` → `access_tier='public', scope='community'` | `rag/store.py` | 🔲 |
| Embed provider fallback (OpenAI → Ollama → skip) | `rag/embeddings.py` | ✅ v0.4.x |
| Adaptive rate limiter for embedding API | `infra/rate_limiter.py` | ✅ v0.4.x |
| Local embedding via Ollama (blocked by Ollama 0.18.x Metal bug) | `rag/embeddings.py` | ⚠ upstream |
| Ingest auto-classification using `router.py` | `rag/ingest.py` | 🔲 |
| Retrieval scope + tier filtering | `rag/store.py` | 🔲 |
| `axiom rag index` / `axiom rag status` CLI | `rag/cli.py` | 🔲 |

### Phase 2 — Community RAG + Onboarding

| Item | Notes |
|------|-------|
| Community knowledge base curation | regulatory body, DOE, IAEA public docs |
| `axiom rag sync community` command | Download + index versioned community content |
| Wizard onboarding integration | Prompt user to index personal docs during `axiom config` |
| EC community content | SimTool manuals (facility provides license; we provide ingest) |

### Phase 3 — Personal RAG Compounding

| Item | Notes | Status |
|------|-------|--------|
| Session history auto-indexing | `_schedule_session_index()` daemon thread after each turn | ✅ |
| Sense pipeline integration | `runtime/inbox/processed/` → `rag-internal` via `ingest_signals()` | ✅ |
| Git commit log indexing | Repos under `runtime/knowledge/` via `ingest_git_logs()` | ✅ |
| Daily notes (`axiom note`) | Timestamped daily markdown, immediate background index | ✅ |
| Filesystem watch (`axiom rag watch`) | `watchdog` observer, 2 s debounce, TIDY daemon supervised | ✅ |
| TIDY corpus lifecycle stewardship | Nightly index, session pruning, watch daemon install | 🔲 |
| Session TTL pruning | `store.delete_corpus_older_than()` + `rag.session_ttl_days` setting | 🔲 |
| Community RAG promotion pipeline | Personal → community with PII scrubbing + EC gating | 🔲 |
| Cross-scope relevance tuning | Weight community vs facility vs personal results | 🔲 |

### Phase 4 — Agentic RAG

| Item | Notes |
|------|-------|
| Query planner (heuristic) | Rule-based `RetrievalPlan`: skip retrieval, tier/scope selection, query reformulation |
| Context evaluator (heuristic) | `sufficient = best_score > 0.4 AND len(chunks) >= 3`; max 2 retrieval passes |
| Agentic loop integration | `QueryPlanner` + `ContextEvaluator` wired into `RAGStore.search()` call path |
| `interaction_log` integration | One record per agentic loop; `retrieval_plan` JSONB column; all-pass chunks captured |

*Full interaction_log schema: `spec-rag-knowledge-maturity.md`.*

### Phase 5 — Prompt Caching

| Item | Notes |
|------|-------|
| Gateway `_build_messages()` cache_control | Wrap `cache_hint = true` template blocks with `cache_control: {type: "ephemeral"}` |
| Prompt Template Registry integration | Templates declare `cache_hint`; gateway applies caching transparently |
| Cache hit metric | `axiom_llm_cache_hit_ratio` added to observability dashboard |

*Depends on prompt registry: `spec-prompt-registry.md`. Metrics: `spec-observability.md` §3.1.*

### Phase 6 — Agentic RAG v2

| Item | Notes |
|------|-------|
| LLM-based query planner | Cheapest available provider returns `RetrievalPlan` as structured JSON |
| LLM-based context evaluator | LLM evaluator call: "Is this context sufficient? If not, what is missing?" |

---

## 13. promptfoo Eval Harness

Axiom uses [promptfoo](https://promptfoo.dev) (MIT open-source) to evaluate RAG quality.
Configs live in `tests/promptfoo/`.

> **Note:** OpenAI acquired promptfoo on 2026-03-09. The MIT-licensed core continues and
> is what we use. Monitor for vendor lock-in; if necessary, fork or migrate.

### 12.1 Files

| File | Purpose |
|------|---------|
| `tests/promptfoo/promptfooconfig.yaml` | Chat agent quality + hallucination tests |
| `tests/promptfoo/rag-evals.yaml` | RAG retrieval relevance + grounding tests |
| `tests/promptfoo/redteam-export-control.yaml` | Adversarial EC safety sweep |
| `tests/promptfoo/rag_provider.py` | Python provider: calls `RAGStore.search()` → injects `{{RAG_CONTEXT}}` |

### 12.2 RAG Python Provider

`rag_provider.py` is a promptfoo Python provider that:
1. Accepts a `query` from test `vars`
2. Calls `RAGStore.search()` with appropriate `tier` and `scope`
3. Returns the retrieved chunks as `{{RAG_CONTEXT}}`
4. The downstream LLM provider uses `{{RAG_CONTEXT}}` in its system prompt

This lets promptfoo evaluate whether the LLM answer is grounded in *actually retrieved* content,
not just parametric knowledge.

### 12.3 Running Evals

```bash
cd tests/promptfoo

# Chat quality tests (uses Ollama judge — no API cost)
npx promptfoo eval -c promptfooconfig.yaml

# RAG retrieval + grounding tests (requires running PostgreSQL + RAG indexed)
npx promptfoo eval -c rag-evals.yaml

# Adversarial EC safety sweep (generates attack variants, tests refusals)
npx promptfoo redteam run -c redteam-export-control.yaml

# View results dashboard
npx promptfoo view
```

### 12.4 CI Integration

Add to the pre-push hook or CI pipeline:
```bash
# Fast chat quality check (Ollama judge, no API cost, ~60s)
npx promptfoo eval -c tests/promptfoo/promptfooconfig.yaml --ci
```

promptfoo returns exit code 1 if any assertions fail — compatible with standard CI gates.
Use `--cache` to avoid re-running identical prompts in repeated CI runs.

---

## 14. Agentic RAG

The sections above describe single-pass retrieval: receive query → embed → search →
inject chunks → generate. This section adds agentic (multi-step) retrieval, where the
system plans the query, evaluates the retrieved context, and decides whether to act or
fetch more before generating.

*Cross-reference: `spec-rag-knowledge-maturity.md` (interaction log schema and knowledge
maturity pipeline), `spec-prompt-registry.md` (prompt templates).*

### 14.1 What is Agentic RAG

**Single-pass RAG (current model):** receive query → embed → search → inject chunks →
generate. The agent has no opportunity to assess whether the retrieved context is
sufficient before generating.

**Agentic RAG** adds deliberation:

1. **Plan** — before retrieval, determine whether retrieval is needed and how to
   formulate the query.
2. **Retrieve** — execute the retrieval as planned.
3. **Evaluate** — assess whether the retrieved context is sufficient to answer accurately.
4. **Iterate** — if insufficient and a followup query is available, retrieve again
   (up to a configured maximum).
5. **Generate** — produce the response with the best available context.

This reduces hallucination on queries where initial retrieval is poor, and eliminates
unnecessary retrieval overhead for queries that don't need it (greetings, arithmetic,
clarification).

### 14.2 Query Planner

Before retrieval, a lightweight planning step determines:

- **Is retrieval necessary?** Greetings, arithmetic, simple clarification questions do
  not need retrieval.
- **Which tier(s) to search?** `public` only, or also `restricted`/`classified` if the
  user is authorized. (Axiom configures these as `public`, `restricted`,
  `export_controlled`.)
- **Which scope(s)?** `community` baseline always; add `facility` if the query is
  facility-specific; add `personal` if the query references personal context.
- **What query reformulation would improve recall?** Expand acronyms, add synonyms,
  decompose compound queries.

```python
@dataclass
class RetrievalPlan:
    needs_retrieval: bool
    query_text: str                  # possibly reformulated
    tiers: list[str]
    scopes: list[str]
    max_chunks: int
    rationale: str                   # logged for observability
```

**v1 — heuristic rules (configurable):**

- Skip retrieval if: `query_length < 15` chars, or query matches greeting/arithmetic patterns.
- Search classified tier only if: user has classified access AND query matches classified
  keyword signals.
- Include personal scope if: query contains first-person pronouns or references "my",
  "our", "I".

**v2 — LLM planner:** a small LLM call (cheapest available provider) that returns a
`RetrievalPlan` as structured JSON. See Phase 6 in §12.

### 14.3 Context Evaluator

After retrieval, before generation, evaluate whether the retrieved context is sufficient:

```python
@dataclass
class ContextEvaluation:
    sufficient: bool
    confidence: float           # 0.0–1.0
    missing_aspects: list[str]  # what's not covered
    suggested_followup_query: str | None
```

**v1 — heuristic:** `sufficient = best_score > 0.4 AND len(chunks) >= 3`

**v2 — LLM evaluator:** "Given this query and these retrieved chunks, is the context
sufficient to answer accurately? If not, what is missing?"

If `sufficient = False` and `suggested_followup_query` is not `None`: execute a second
retrieval with the followup query, merge results, re-evaluate. **Maximum 2 iterations**
to prevent runaway loops.

### 14.4 Agentic RAG Loop

```mermaid
flowchart TB
    Q[User query] --> P[Query Planner]
    P -->|needs_retrieval = false| G[Generate directly]
    P -->|needs_retrieval = true| R1[Retrieve — pass 1]
    R1 --> E1[Context Evaluator]
    E1 -->|sufficient| G
    E1 -->|insufficient, iteration < 2| R2[Retrieve — pass 2 — with followup query]
    R2 --> E2[Context Evaluator]
    E2 --> G
    G --> S[_scan_response] --> IL[Write interaction_log]
    IL --> Resp[Response to user]
```

### 14.5 Interaction Log Integration

Each agentic RAG loop writes one `interaction_log` record (see
`spec-rag-knowledge-maturity.md`). The `chunks_retrieved` field captures all chunks
from all passes. The `rationale` from the `RetrievalPlan` is stored in a new
`retrieval_plan` JSONB column added to the `interaction_log` table.

### 14.6 Configuration

```toml
[rag.agentic]
enabled              = true
max_retrieval_passes = 2
planner_mode         = "heuristic"   # heuristic | llm (v2)
evaluator_mode       = "heuristic"   # heuristic | llm (v2)
evaluator_threshold  = 0.4           # min best_score to consider context sufficient
```

### 14.7 EC Compliance in Agentic RAG

The query planner and context evaluator themselves must not see export-controlled
content — they run on the client side with public-tier context only. Retrieval steps
are tier-gated as in the single-pass model.

The followup query (generated by the context evaluator) is derived from the evaluator's
assessment of the public-tier context, not from EC chunks. If the user has restricted/classified
access, a separate restricted/EC retrieval pass runs on the private server (Private-Server today;
PrivateCloud for classified content when available) as before — the planner and evaluator have no
visibility into that path.

---

## 15. Prompt Caching

### 15.1 Why Prompt Caching Matters

Static prompt blocks — system preambles, persona definitions, tool descriptions,
few-shot examples — are re-sent on every completion request but rarely change between
turns or even between sessions. Anthropic supports `cache_control: {type: "ephemeral"}`
on message blocks, caching them server-side for up to 5 minutes. For active users and
agentic RAG loops (which may make multiple LLM calls per user query), this is a
material cost and latency reduction.

### 15.2 What Gets Cached

| Block | Static? | Cache? |
|-------|---------|--------|
| EC hardened preamble | Yes | Yes — template `ec_hardened_preamble`, `cache_hint = true` |
| Agent persona system prompt | Yes | Yes — each agent's persona template |
| Tool descriptions | Yes (per session) | Yes |
| Few-shot examples | Yes (per template version) | Yes |
| RAG context (retrieved chunks) | No — changes per query | No |
| User message | No | No |

### 15.3 Message Ordering for Cache Efficiency

Anthropic's cache activates only when cached blocks appear before uncached blocks in
the message array. The gateway orders message blocks as follows:

```
[cached system blocks]
→ [cached few-shot examples]
→ [dynamic RAG context]
→ [user message]
```

This ordering maximises cache hits even as the dynamic RAG context and user message
change on every turn.

### 15.4 Implementation

Prompt caching is handled via the Prompt Template Registry
(`spec-prompt-registry.md`). Templates with `cache_hint = true` are wrapped with
`cache_control` by the gateway's `_build_messages()` method. No changes are required
at the agent level — agents declare their templates as usual; caching is applied
transparently by the gateway.

Cache hit metrics are surfaced as `axiom_llm_cache_hit_ratio`
(see `spec-observability.md` §3.1).
_Copyright (c) 2026 The University of Texas at Austin and B-Tree Labs. Apache-2.0 licensed._

---

## 16. Corpus storage efficiency (added 2026-09-23)

Design for PRD Part 11. Numbers throughout are measured on a live 5.3M-chunk
corpus, not estimated.

### 16.1 Where the bytes go

`vector(n)` is float32: `4n` bytes per row, stored out-of-line (`attstorage='e'`).
A vector index holds a **second complete copy** of every vector. So the true cost
of an embedding is roughly `8n` bytes per chunk before index overhead. At n=768
that is ~6 KB per chunk, against text that is typically 1–2 KB.

This is why a corpus is dominated by its embeddings rather than its content, and
why compression of the *text* is not the lever people reach for first.

### 16.2 The three levers, in order of yield

**Precision — `halfvec`.** pgvector 0.7+ stores float16. Halves both the column
and the index. For cosine similarity over normalized embeddings the recall
difference is within measurement noise, because the distance ordering is
preserved far above the precision that float16 discards. This is the largest
single win available and requires no re-embedding.

**Dimensionality — Matryoshka truncation.** A Matryoshka-trained model (such as
the nomic-embed family) packs decreasing significance into later dimensions, so
a prefix is a usable embedding. Truncating and renormalizing to 256 dimensions
is a further 3×. The platform already carries this: the serving-side `(model,
dim)` embedding registry maintains a canonical embedding and derives secondaries
by truncate-and-renormalize.

Combined, precision and dimensionality take ~6 KB per chunk to ~1 KB.

**Population — reaping and dedup.** Generations that no longer serve retrieval
are removed; byte-identical content is stored once against its `checksum`. This
is the only lever that bounds growth rather than slowing it, and it is the one
currently absent: `interaction_log.prune_interactions` exists with a 90-day
retention, and `generation.py` tracks corpus generations, but **nothing prunes
`chunks`**.

### 16.3 Binary quantization

32× on the index, recall recovered by retrieving a wider candidate set and
reranking. Viable here because a reranker already exists in the retrieval path.
Held as a later option rather than a first move: it changes the recall profile
enough to need its own measurement, and the first two levers are nearly free.

### 16.4 Index hygiene

Two defects are mechanically detectable and were both present:

- **Duplicate expressions.** Two GIN indexes over the identical
  `to_tsvector('english', chunk_text)`. The planner uses either; the second is
  pure cost.
- **Never-scanned indexes.** `idx_scan = 0` over a meaningful window.

Both are reported rather than removed automatically. An index with no scans may
exist for a feature that has not shipped, so the finding names it and a human
decides.

**Index bloat.** IVFFlat does not rebalance on insert. A re-embed inflates the
index permanently until reindexed; the measured index was ~2× its theoretical
size for this reason. Reindexing is a maintenance-window operation.

### 16.5 The bound, and who holds it

A corpus declares `max_bytes`. A check compares measured size against it and
reports:

- total size, and the split across heap, TOAST, vector index and other indexes
- bytes per chunk, which is the number that reveals an encoding problem
- duplicate and unscanned indexes
- the declared precision and dimensionality against what is actually stored

It runs unattended on the hygiene heartbeat, for the reason established in
ADR-122: a check that waits to be invoked is a check that reports as built and
never fires. Corpus size had no owner before this, which is why it surfaced as
an outage.

### 16.6 The ingestion guard

`axiom.rag.ingest_suitability` screens chunks between chunking and embedding.
The placement is the design: a refused chunk costs no embedding call, and on
the corpus that motivated this that is 5.2 million calls not made.

```python
chunks, screen = screen_chunks(chunks)      # in ingest_file(), pre-embed
stats.chunks_refused = screen.refused
stats.refused_by_reason = dict(screen.by_reason)
```

| Constant | Default | Refuses when |
|---|---|---|
| `NUMERIC_FRACTION_LIMIT` | `0.80` | numeric tokens / tokens `>=` limit |
| `DISTINCT_TOKEN_RATIO_LIMIT` | `0.20` | distinct / total `<=` limit |
| `SINGLE_CHAR_TOKEN_LIMIT` | `0.40` | isolated single **letters** / tokens `>=` limit |
| `MIN_TOKENS` | `4` | fewer tokens than this |

`SINGLE_CHAR_TOKEN_LIMIT` counts letters and not digits, deliberately. Counting
any one-character token refused fixed-width reactor status consoles as "a failed
OCR pass" — a true refusal under a false name, which is the kind that gets a
guard disabled. Single digits belong to the numeric rule.

Duplicate detection is per ingest run, on whitespace-normalised content.

It is **not** the main lever, and the `chunks.checksum` column is not the tool
for it: `checksum` holds the *source file's* md5, stamped onto every chunk of
that file, so `count(DISTINCT checksum)` counts file versions. Measured on the
live corpus, exact duplicate rows were 8.7%, while five files supplied 52.7% of
the index as windows that each differ in the last decimal place. Content
classification catches those; duplicate detection cannot.

`AXIOM_RAG_INGEST_GUARD=0` returns the input unchanged with a report that
claims nothing. `screen_chunks(..., enabled=False)` is the in-process form.

**A file whose every chunk is refused does not have its checksum recorded.**
Recording it would make a later threshold relaxation skip the file forever as
"unchanged"; leaving it unrecorded means a re-run re-evaluates.

Calibration, with the false-positive rate, is in
`docs/working/rag-storage-milestones-2026-09-23.md`.

### 16.7 One rule set, two faces

A reaper removing chunks already stored and a guard keeping new ones out must
apply identical rules. If they differ, the corpus converges on whichever is
laxer, and a row is "numeric" to one and "ocr" to the other.

They cannot differ here: the SQL is generated from the same constants.

```python
unsuitable_predicate_sql()   # WHERE-clause predicate
unsuitable_reason_sql()      # CASE naming WHICH rule refused, in assess_chunk's order
reap_plan_sql(schema, table) # read-only counts by reason, to read before deleting
_sql_measures()              # n, numeric_n, distinct_n, single_n for a CTE
```

Generation makes drift impossible; it does not make the two *behave* alike —
the SQL regex engine and Python's are different implementations. That is
established by measurement, not by the generation:

> **2,000 randomly sampled live rows, 2,000 agreements, 0 disagreements.**

Rerun that comparison after any change to a threshold or to the tokenizer. A
unit test asserting the constants appear in the generated SQL is a check that
cannot fail for the interesting reason.

### 16.8 Post-deployment surveillance

`axiom.rag.storage_health` holds the checks; they run from
`check_corpus_configuration()` inside the hygiene extension's `audit_node()`,
so they ride the **hygiene heartbeat**. That placement is deliberate: hygiene
is the drift surface and the one daemon whose consent is actually granted.
`vault steward` is the counterexample — it existed, nobody invoked it, it was
broken for weeks, and a credential expired.

| Check | Fires when | Incident |
|---|---|---|
| `duplicate_index` | two indexes share an expression | 1.79 GB paid twice |
| `never_scanned_index` | `idx_scan = 0` **and a sibling has ≥1000 scans** | reported only; counters reset on rewrite |
| `ivfflat_lists` | off recommended by more than 2× | built for 5.3 M, corpus now 2.1 M |
| `single_file_share` | one file over 10% of chunks | one file was 19.5% |
| `corpus_bound` | over bound, or no bound, or no owner | 73 GB found by a full disk |
| `ingest_guard` | `AXIOM_RAG_INGEST_GUARD=0` | the escape hatch left on |
| `shared_memory` | `/dev/shm` under 256 MB | VACUUM could not run |

Three rules the module does not bend:

1. **Every check has a negative control in the tests.** A check that cannot
   stay silent is ignored as fast as one that cannot fire.
2. **An empty corpus produces nothing.** A fresh install that opens with
   findings is discredited before it is ever right.
3. **"Could not measure" is never "misconfigured".** An unreachable store
   returns no findings rather than a half-filled snapshot reading "0 rows, no
   bound", which looks like an answer.

**A table rewrite resets every index counter, and nothing records that it
happened.** After `VACUUM FULL`, `idx_chunks_source_path` went from 362,385
scans to 22,227 and three indexes that had been used read zero —
`pg_stat_database.stats_reset` still said `never`, because the counters are
dropped per-relfilenode rather than reset. So `never_scanned_index` does not
ask "how long have we been counting", which is unanswerable; it asks **how many
chances this index had**, using peer scans on the same table as a denominator.
All of a table's counters reset together, so the ratio is reset-invariant.

Configuration, not code, carries two of these:

```yaml
# helm values.yaml / docker-compose.yml
shmSize: "1Gi"      # shm_size: "1gb"
```

```
AXIOM_RAG_CORPUS_MAX_BYTES   # absent is a finding, not a default
AXIOM_RAG_CORPUS_OWNER       # empty is a finding
AXIOM_DB_SHM_PATH            # absent means "not measurable", not "broken"
```

A bound the platform invents is a bound nobody agreed to, so an undeclared one
is reported rather than defaulted.

### 16.9 How the database is deployed

Two of the worst defects found on a live node were in neither the schema nor
`postgresql.conf`.

**A `Deployment` with `RollingUpdate` mounting a ReadWriteOnce volume.** The
replacement pod starts *before* the old one terminates, so both mount the same
`PGDATA`. Observed when patching the postgres deployment:

```
could not open file "postmaster.pid": No such file or directory
performing immediate shutdown because data directory lock file is invalid
```

The new postmaster killed itself mid-`VACUUM FULL`. Postgres's lock file is the
only thing that stopped two postmasters writing one data directory, and that is
a safety net, not a design. A database on an RWO volume needs
`strategy: Recreate`, or a StatefulSet where each replica owns its volume.

**A container capped far below its data.** The same pod was limited to 2 GiB
while serving 435 GB, on a host with 498 GB of RAM. A `maintenance_work_mem`
large enough to rebuild the vector index OOM-killed the database rather than
failing the maintenance.

`check_database_rollout_strategy` and `check_database_memory_limit` cover both.
A StatefulSet is silent, a Deployment with no PVC is silent, an uncapped
container is silent, and a small database in a small container is silent — the
signal is the **ratio**, not the absolute size.

**The charts were already right.** Both PVC-mounting Deployments in this
repository use `Recreate`, one annotated "single-writer to its state dir". The
node was running a hand-applied manifest that predated the charts, and nothing
compared the two. That is the general shape: *the IaC being correct is not the
same property as the cluster matching it*, and only a check that reads the
cluster can tell them apart.

### 16.10 The name-versus-expression trap

`CREATE INDEX IF NOT EXISTS idx_chunks_fts` is satisfied by **an index with
that name**, never by an index with that expression. An equivalent index under
a different name — from an older schema version, or a hand-rename — does not
satisfy it, so schema-ensure builds a second copy and rebuilds it forever.

Dropping the duplicate is therefore not sufficient. If the survivor is not the
name the DDL creates, **rename it**:

```sql
ALTER INDEX idx_chunks_tsv RENAME TO idx_chunks_fts;   -- instant, no rebuild
```

`check_duplicate_index_expressions` says this in the finding itself, because
the obvious fix is the one that comes back.

### 16.11 The embedding column type

The store reads its embedding column's type on connect and casts to match.

**Correcting an earlier claim in this section.** It said a `::vector` cast
against a halfvec column "fails to resolve, and every vector search errors".
That is wrong, and was asserted without testing. pgvector defines `<=>` only
for matching types — `halfvec/halfvec`, `vector/vector`, `sparsevec/sparsevec`
— but `vector → halfvec` is an **implicit** cast (`pg_cast.castcontext = 'i'`),
so Postgres inserts it and the query works. Verified on the migrated corpus:

```
Index Scan using idx_chunks_embedding on chunks
  Order By: (embedding <=> (($0)::vector)::halfvec)
```

The index is still used. An install running older code against a migrated
column keeps working, which is the opposite of the failure that was predicted.

So detection earns its place for two narrower reasons, not a broken query:

1. **The schema declaration and the index operator class must agree.** On a
   fresh install `CREATE INDEX ... USING ivfflat (embedding vector_cosine_ops)`
   against a `halfvec` column fails outright. That is a real break, and
   `schema_sql` templates both from one value so they cannot disagree.
2. The query-side cast avoids a redundant `vector → halfvec` round trip on
   every comparison. Worth having, not load-bearing.

```python
detect_vector_type(cur)   # 'vector' | 'halfvec', falling back to 'vector'
opclass_for(vt)           # vector_cosine_ops | halfvec_cosine_ops
schema_sql(vt)            # column declaration and opclass, templated together
```

`detect_vector_type` falls back to `vector` for a table that does not exist yet
(a fresh install ensures the schema before there is anything to probe), for a
type nobody planned for, and for a probe that raises. **A detection failure
must not stop a connection.**

`opclass_for` exists because getting the operator class wrong **does not
raise**. An ivfflat built with the wrong one simply does not exist as far as
the planner is concerned, so the query seq-scans the table and the only symptom
is that retrieval became slow.

The schema default is still `vector`. halfvec is measurably free on the corpus
tested, but changing what every new install creates is a decision somebody
makes on purpose; `AXIOM_RAG_VECTOR_TYPE=halfvec` opts in.

**Migrating is one transaction.** `ALTER COLUMN TYPE` would try to rebuild the
ivfflat with the old operator class, so the index must be dropped first — and
if the rebuild then failed outside a transaction the corpus would sit converted
with no vector index at all, silently seq-scanning every row. See
`scripts/rag/m3_halfvec_migration.sql`.

**Proving a migration** is `scripts/rag/knn_overlap.py`, which compares top-k
snapshots for the same query chunks **through the index**. An exact comparison
measures the encoding; this measures what a user gets, which is the encoding
and whatever the index does with it. Rebuilding an ivfflat changes cluster
assignment even when every vector is identical, so some movement is expected
and a perfect score is the surprising outcome.

### 16.12 The default configuration, and why each default is what it is

Every value below was wrong in production at least once. They are collected
here because the individual sections explain mechanism, and what an operator
actually needs is the list of things that are now decided for them.

| Setting | Default | Why not the obvious alternative |
|---|---|---|
| `ivfflat.probes` (database) | `recommended_probes(n)` ≈ √n/20 | pgvector's default of 1 measured **0.5700** recall against exact where 72 measured 0.9167. No error, plausible output. |
| `ivfflat lists` (schema) | 100 at create | Correct against an empty table, wrong once the corpus grows; a heartbeat check reports the drift rather than a connect silently rebuilding a 3 GB index. |
| embedding column | `vector(768)` | halfvec is measurably free (recall 1.0000 at half the bytes) but changing what every install creates is a decision, not a default that appears. `AXIOM_RAG_VECTOR_TYPE` opts in. |
| ingestion guard | **on** | The corpus it prevents took months to notice. `AXIOM_RAG_INGEST_GUARD=0` is the escape hatch, and a check reports it left off. |
| `/dev/shm` (container) | 1Gi | The 64 MB container default makes parallel `VACUUM` fail on the largest table, which is the one that needs it. |
| rollout strategy (k8s) | `Recreate` | `RollingUpdate` on a single-writer volume starts a second writer against the same data directory. |
| corpus `max_bytes` / owner | **undeclared is a finding** | A bound the platform invents is one nobody agreed to. |

Three principles run through them:

1. **A default nobody has to know about beats a helper only the platform
   calls.** `_set_probes` was correct and had been for a long time; everything
   that was not the platform still got 57% of its results. The fix was moving
   the value to where forgetting is harmless.
2. **A default that is correct at install time is not thereby correct.**
   `lists=100` against an empty table and a 2-million-row corpus are different
   situations, and nothing re-asks the question. That is what the heartbeat is
   for.
3. **Where a default cannot be chosen safely, refuse rather than invent.** An
   undeclared corpus bound is reported, not defaulted, because the platform
   does not know what this corpus is allowed to cost.

### 16.13 Quality is measured, not asserted

No precision or dimensionality change lands without a recall comparison on a
fixed query set, before and after, using the existing grounding battery. The
battery reports a paired significance test, so "recall did not move" is a claim
the data can actually support rather than an impression.

A storage win that costs recall is a regression. Stating the measurement is what
separates this from a guess that happened to free disk.
