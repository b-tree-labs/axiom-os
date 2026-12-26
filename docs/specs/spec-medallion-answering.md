# Spec: Medallion Answering — generic gold-tier query capabilities

**Status:** Draft (2026-09-18) · **Decision:** ADR-115 · **Product:** [prd-data-platform.md → Generic answering surface](../prds/prd-data-platform.md) · **Related:** ADR-049 (cross-extension reads ride the data platform), ADR-052 (schema-per-extension), ADR-056 (skills), ADR-072/073 (capability projection / registry-driven surfaces), ADR-113 (deterministic quantitative answering), ADR-114 (identity + effect gates), [spec-analytics-tool.md](spec-analytics-tool.md), [spec-output-provenance-gate.md](spec-output-provenance-gate.md).

## 1. Purpose

Give a **base Axiom install** the ability to answer quantitative questions about whatever data
the operator has loaded into the gold tier — deterministically, provenance-stamped, access-gated
— with **zero domain code**. Domain packs specialize this surface by *declaration*, not by
hand-writing per-quantity SQL.

## 2. The four capabilities

All are ADR-056 skills in the `data_platform` extension, declared `side_effects=False` and
projected via `surfaces=("cli","mcp","agent_tool")`.

**Namespace:** `data.*`, not `gold.*`. An extension owns exactly one skill namespace — its
CLI noun (`authz`→`audit`, `publishing`→`press`, `data_platform`→`data`) — so these live under
`data`, and the MCP tool names are `axiom_data__aggregate` and friends. (Corrected from the
first draft of this spec, which proposed a second namespace.) The verbs were `data.gold_*` until
the tier became an argument: `aggregate` and `series` take `tier`, and `catalog` / `describe`
answer for every tier, so a caller does not have to know which medallion they are on before
they can phrase the question.

| Capability | Inputs | Returns (envelope §3) |
|---|---|---|
| `data.catalog` | `tier?` | the tier's tables/views (`axi data tables` is the gold spelling) |
| `data.describe` | `object, tier?` | columns: name, type |
| `data.aggregate` | `table, column, fn, window?, filter?, group_by?, allow_mixed?, allow_mixed_units?, include_synthetic?, tier?` | one scalar; `fn ∈ {sum, mean, min, max, std, count}` — or one scalar per group |
| `data.series` | `table, column, bucket, time_column, fn?, window?, filter?, group_by?, allow_mixed?, allow_mixed_units?, include_synthetic?, tier?` | bucketed series `[{t, value}]` — or one named line per group, the analytics tool's input shape |
| `data.roles` | `include_synthetic?` | which quantities the fleet can answer, and which sites answer each |
| `data.compare` | `role, bucket, sites?, fn?, window?, include_synthetic?, allow_mixed_units?` | one quantity across sites on a shared time axis |

Grammar decision (ADR-115): **one verb with a `table` argument**, not per-table projected verbs.
Rationale: tool-count stays constant as data grows; discoverability comes from `gold.tables` +
`gold.describe` (the model lists, then asks). A domain pack MAY additionally project named verbs
(§5) where curation matters.

`filter` is a **restricted predicate grammar** (column ⟨op⟩ literal, AND-joined; ops
`= != < > <= >= in`), compiled to parameterized SQL — never string-spliced, never raw SQL from
the caller. Identifiers are validated against the introspected schema (unknown table/column →
typed error, not SQL error); literals must be quoted strings or numbers, so a bare identifier
cannot smuggle a column reference past the grammar.

`between` is deliberately **absent**: `>=` plus `<=` expresses the same range without an
AND-ambiguity in the parser, and a smaller grammar is a smaller attack surface. `bucket` is
likewise validated against a closed interval grammar (`<n> <unit>`) before it is bound.

### 2.0 The everyday verbs

The capabilities above are exact, and exactness is a lot to type. A newcomer asks "what
channels are there?", "what are the newest values?" and "show me fluid temperature", and
should not need a table, a value column, a time column, a feed, a filter and an ISO window
to do it. Three more skills answer in those terms. Each is a **composition of the verbs
above**, written as an ADR-056 skill function with the CLI as a thin wrapper, so a bound
reader gets them from a node that has never heard of them: they ask the node only for
`data.aggregate`, `data.series` and `data.roles`.

| Command | Question | Defaults it works out |
|---|---|---|
| `axi data roles` | which quantities exist, and where | (existing verb; text output now ends in `next:`) |
| `axi data channels [--site S] [--role R]` | what channels does a site have: feed, unit, role, first and last reading | the site; the role of each channel |
| `axi data latest [--site S] [--role R \| --channel C]` | what is the newest value of each channel | the site; each channel is read at its own last timestamp, so a stopped channel still answers |
| `axi data show <role-or-channel> [--site S] [--feed F] [window] [--every 1h] [--fn mean]` | show me a series | site, table, value column, time column, feed, window and bucket |

`gold.signal_catalogue` holds one row per (site, feed, channel): unit, row count, first and
last reading, and (#2683) the channel's `role`, `model_ref` and a `selftest` flag. Conform
writes each row as it writes readings and a conform pass fills the three new columns once for
channels catalogued before them (`catalogue.backfill`: one newest-reading probe per channel).
`channels`, `latest`, the role lookup in `show`, `data.roles` and `gold.ingest_freshness` read
this table and never group the readings, so they answer in milliseconds at any number of
readings. A data verb whose query the database cancels logs a WARNING naming the verb, the
object it read and the elapsed time.

On a node whose catalogue predates the `role` column (a bound reader of an older node), the
role is read from the readings over a bounded window instead.
`channels` and `latest` then keep a site's role map in the process for
`data_platform.channel_roles_cache_seconds` (default 900; 0 reads it every time), and a listing
waits for a map that is not yet kept for at most `data_platform.channel_roles_wait_seconds`
(default 3). Past that the listing answers from the catalogue with the roles blank and a note,
and the roles are on the next listing once the read finishes. A role read that failed is kept
with its note for the same period, so the same failing read is not repeated on every listing.

How `show` decides, in order:

1. **Site.** `--site`, else the current binding's site, else the only site the catalogue
   holds. With several sites and no binding it asks which, and lists them.
2. **What the name is.** A name that matches a channel in `signal_catalogue` is a channel;
   otherwise it is looked up as a role. A channel is resolved to its feed through the
   catalogue and the read always names that feed: a channel filter without its feed scans
   every feed and times out. A channel present in two feeds needs `--feed`.
3. **Window.** Whatever the window flags say; otherwise the most recent UTC day that has
   readings for that role or channel (from the catalogue's `last_ts`), never "now". A
   role's channels come from the catalogue (on an older node, from widening windows that
   end at the site's latest reading, so the read is always bounded).
4. **Bucket.** `--every` (`15m`, `1h`, `1d`, or `15 minutes`), else chosen from the
   window's length to give roughly 50 to 100 points.

**One window vocabulary.** Every verb that takes a window (`aggregate`, `series`, `compare`,
`show`, `kit-snapshot`, `kit-pull`) takes the same flags, and `--start/--end` and
`--from/--to` are the same flags:

| Flag | Meaning |
|---|---|
| `--start`, `--from` | inclusive start, a date or an instant |
| `--end`, `--to` | exclusive end |
| `--day YYYY-MM-DD` | that UTC day |
| `--yesterday` | the previous UTC day |
| `--last 90m \| 36h \| 7d \| 2w` | the window ending now |

Naming a window two ways at once is an error. Existing spellings keep working unchanged.

**Errors that suggest.** A name the catalogue does not hold is answered with the nearest
one that it does, and an empty window with the last reading and the flag that reaches it:

```text
no role 'fluid_temp' at example-site; did you mean fluid_temperature?
no readings at example-site for role fluid_temperature between 2026-10-25T00:00:00Z and
2026-10-26T00:00:00Z; its last reading was 2026-07-22; try --day 2026-07-22
```

**Predicted next commands.** In `--format text`, `roles`, `channels`, `latest` and `show`
end with one block titled `next:` of two or three ready-to-run lines built from real values
in the answer (a role, a channel and a day that exist). Nothing is added to `--format json`,
`csv` or `ndjson` (or to the global `--json`), so a pipe or a script reads exactly the
result.

Roles are read from rows that carry one, in a bounded look-back before the site's latest
reading, because the catalogue does not yet record a channel's role. If that read fails,
`channels` still lists the channels and says the roles were not read.

### 2.0.1 Statistics over a window (`data.stats`)

One read skill, `data.stats`, behind the terminal verb (`axi data stats`), the model's tool
(`data__stats`), the MCP tool and the chat "/" menu entry ("Statistics over a window"). All four
return the same result. It is its own skill because `aggregate` answers one number for one
column, `series` answers buckets that never overlap and computes them in the database, and `show`
is `series` asked the short way: none of them can return a rate of change, overlapping rolling
windows, the spread of several channels around their mean, or a ranking of windows, and none of
them sees how many stored readings a statistic rests on.

```text
axi data stats <role | channel | channel,channel> --start <t> --end <t>
               [--window 60s --step 10s] [--min-readings 5] [--rank '<json>'] [--population]
```

**What it reads.** The stored readings of the named channels over `[start, end)` from gold
(`gold.signals`, `gold_query.window_readings`), with each reading's declared derivation, quality,
uncertainty magnitude and, from the companion table, its declared uncertainty sources. The read
always names one site, each channel's feed, the channels and both ends of the span, which are the
columns of the readings' index; a call missing one is refused before anything is executed, with
what to add. A span is required (`start` and `end`, or `day`, `last`, `yesterday`). A bound install
sends the whole verb to its node; the readings stay there.

**What it computes** (`window_stats.compute`, no database and no model):

| For | Returned |
|---|---|
| each channel, over the span | `n`, `mean`, `std`, `variance` (sample, n-1, unless `population`), `min`, `max`, `first_ts`, `last_ts`, `slope` (`value`, `unit` per second, `stderr`), `uncertainty` (of the mean), `withheld` |
| several channels | `across`: the mean of the channels' means, `max_deviation` (the channel farthest from it), `std` across channels |
| `window` and `step` | `windows`: one entry per window, each with the per-channel statistics and `across` |
| `rank` | `ranking`: `best` (the passing windows, each with the `reasons` it passed), and `merged` (each run of adjacent passing windows as one longer span, with its own statistics) |

**Bounds.** At most 1,000 windows and 200,000 readings in one call (`MAX_WINDOWS`,
`MAX_READINGS`). Over either the call is refused with the limit and how to narrow (a longer step,
a shorter span, fewer channels). Nothing is sampled or cut short.

**Too few readings.** A standard deviation, a variance or a slope that would rest on fewer than
`min_readings` readings (default 5, never less than 3) is `null`, with
`{statistic, reason: "too_few_readings", n, minimum}` in `withheld`, and the summary says so in
words. Two readings never yield a standard deviation.

**What a reading is.** Every channel carries its `feed`, its `derivation` label exactly as its
rows declare it, and its `cadence` (`seconds_per_reading`, `readings_per_second`, and `basis`:
the catalogue records no cadence, so it is the median gap between stored readings, labelled
"measured from this span"). `what_a_reading_is` says it in a sentence built only from those: for
a feed that stores one row a minute under a declared rule, "one stored reading every 60 s
(measured from this span); each is what the feed declares as "<label>", which is not stated to be
a mean". A feed with no label is said to declare none. `data.show` says the same beside its
bucketed points (`data.stored`, `data.what_a_reading_is`), from the composition its series read
reports: a bucketed mean of a feed that does not store means says both facts, and a bucket that
holds one stored reading says no mean was taken.

**Uncertainty.** The mean's uncertainty goes through `axiom.uncertainty.serving`: a source the
readings declare as shared adds across readings (and across channels that name the same symbol)
and does not average away; a per-reading source adds in quadrature; a magnitude with no sources
gives a range with its premise; readings that declared nothing give `claimable: false`. The
scatter of the readings (`std`, `variance`) is reported under its own name and is never offered
as the mean's uncertainty.

**The ranking rule is data.** `rank` is a mapping of any of `target` and `tolerance`,
`max_abs_slope`, `max_spread`, `min_n`, with optional `channel` (the channel the target and slope
are judged on; default the mean across channels and every channel's slope), `top` (default 5) and
`order_by` (`deviation`, `abs_slope`, `spread`, `n`). No threshold lives in the platform.

**A wrong name.** A role or channel the site does not have is answered with the same words as
`show`, and as data: `value.did_you_mean.candidates` and `unmet[0].hints` list each real name
with its kind, units, feeds and (for a role) channels, and the call that uses it. A site may
declare other names for its roles and channels in `<state_dir>/role-aliases/<site>.json`
(`{"aliases": {"<name people say>": "<role or channel>"}}`, matched ignoring case and
punctuation; `role_aliases`); `stats` and `show` follow one, and the result says so in
`data.resolved`. The platform ships no alias.

**What a person sees.** `text` is the shared table (`scidisplay.table_spec.tabulate`, with
`spec`) followed by the plain lines in `summary`: the terminal prints it, chat shows it as the
tool's answer, MCP returns it.

### 2.1 The population guard

A gold table may carry columns that say what a value **is** rather than what it measures:
`unit`, `source_class`, `model_ref`, `role`, `derivation`, `quality`. Where it does, two rows
can look identical and mean different things — one came off an instrument, the other out of a
model — and an aggregate that blends them is indistinguishable from a real one once it leaves
this module.

`aggregate` and `series` therefore compute the **composition** of the matched rows
over those columns before answering, and split them in two:

- **Mixing-hostile — `unit`, `source_class`.** More than one distinct value and the verb
  **refuses**, raising `MixedPopulation` instead of returning a number. A mean over degC and K
  is not a temperature; a mean over a measurement and a prediction is not a measurement of
  anything, and that is the exact failure the source manifest's mandatory `model_ref` exists to
  prevent. NULL counts as a distinct value: "unit unstated" is a different population from
  "unit degC", and collapsing them is how a unitless value gets served as though it carried one.
- **Mixing-notable — `model_ref`, `derivation`, `role`, `quality`.** Reported as a provenance
  note, not refused. Two models averaged together is one number attributable to neither; a
  `derived` channel summed beside the `raw` channels it was computed from counts that physics
  twice. Both change what the number means without making it nonsense.

Three ways through a refusal, and the error message names all three because a caller given only
"no" reaches for raw SQL, which has no guard at all:

1. **`group_by`** — split the answer so each value summarises one population. `group_by=
   ["source_class"]` on `aggregate` *is* the measured-versus-predicted comparison; on
   `series` it is the overlay, one named line per population over the same buckets.
2. **`filter`** — narrow to one population up front.
3. **`allow_mixed`** — state that the blend is intended. The answer then carries a note saying
   so, so a reader downstream can still tell.

`allow_mixed_units` is the narrow form of the third: it waives the unit check alone, for a
caller who knows the rows share a scale despite their labels. It does not excuse a blend of
source classes, because a shared scale says nothing about whether a number was measured.

A series is judged over the **whole window**, not per bucket. A line whose unit changes
halfway is the worst version of a blend: every bucket is internally consistent and the line is
a lie.

An answer over one unit says which, in the envelope's `unit` field, read from the same
composition the guard judged so the unit and the refusal describe the same rows. Grouping by
`unit` leaves no single unit to report, so the field is absent and each group carries its own.
All-undeclared rows agree with each other and answer as `unit not declared`, never as
dimensionless.

There is one guard. Two were built in parallel (a whole-population check here and an in-pass
unit check beside it) and merged into this one, because two guards with two waivers answer the
same question differently: the in-pass check refused a series already split by unit, and it
refused `count`.

`count` is exempt from refusal: counting rows across units or source classes is a real count of
rows, not a quantity the mixing corrupts. Its composition is still reported.

A table with none of these columns is unaffected — no extra query, no composition block.

## 3. Result envelope

Every capability returns the same JSON envelope the provenance gate and analytics tool already
consume (as-built in the domain exemplars):

```json
{
  "data":       { ... },                    // null when the window has no rows
  "unit":       { "<field>": "<unit>" },    // from column metadata when declared (§5), else omitted
  "provenance": {
    "source": "gold.<table>",
    "method": "mean(<column>), window 2026-09-01..2026-09-18, filter <normalized>",
    "rows":   1234,
    "attribution": { "unit": "degC", "source_class": "predicted",
                     "model_ref": "corral:forecaster-v2" },   // §2.1, single-valued columns only
    "composition": { "quality": { "good": 1200, "suspect": 34 } },  // §2.1, what it was made of
    "note":   "quality spans 2 values: good (1,200), suspect (34)"
  }
}
```

- **Empty ≠ error:** no rows → `data: null` + a provenance note; the assistant abstains rather
  than inventing (`spec-output-provenance-gate.md`).
- **"No rows" and "no values" are different facts, and the note MUST say which.** A window that
  matched nothing and a window whose rows are all null in the aggregated column both yield
  `data: null`, but they call for opposite responses — widen the window, versus stop asking this
  column. The statement therefore selects `count(*)` alongside `count(<column>)` so the note can
  distinguish them. (`count` of nothing remains a real `0`, not null.)
- **Numbers are emitted in the stored unit.** Unit *conversion* is the answering layer's job
  (gate `equivalence_scales`); the envelope's `unit` block is what makes conversion checkable.
- **`attribution` says what the answer is; `composition` says what it was made of.** A
  provenance column that resolved to one value across every matched row becomes a claim the
  answer carries — this number is degC, it is predicted, it came out of that model. A column
  that did not is deliberately absent from `attribution` and appears in `composition` instead,
  because summarising it away is the thing §2.1 refuses to do.

## 4. Access control (fail-closed)

- Verb-level: `allowed_principals` + ADR-114 site rules apply as to any capability.
- Row/column-level: gold tables MAY carry an `access_tier` column and tables an access-tier
  registration; the verbs filter to the caller's tier and **fail closed** when tier metadata is
  missing for a restricted-marked table (mirrors the RAG retrieve access filter). A generic verb
  must never widen access relative to the curated verbs it generalizes.
- **An empty grant set is a refusal, not an empty filter.** A caller holding no tiers against a
  tiered table raises `AccessTierUnavailable`. Rendering it as `IN ()` would turn the deny into a
  database syntax error, and "you hold no grants" is a different answer from "no rows matched" —
  the caller has to be able to tell them apart. The WHERE renderer refuses to build an empty
  `IN` at all, as defense in depth.
- **An applied tier filter is part of the provenance.** The filter changes which rows the number
  came from, so it is recorded in `method`. Without it, two callers with different grants receive
  different numbers carrying identical provenance, and the discrepancy is unexplainable after
  the fact.

## 5. The declaration layer (domain packs)

A pack registers **named quantities** as data, not code:

```toml
[[quantity]]
name        = "peak_output_power"          # projects as <ns>.peak_output_power
table       = "signals"                    # gold table
column      = "output_power_w"
fn          = "max"
unit        = "W"                          # + preferred display unit, e.g. "MW"
filter      = "quality != 'corrupt'"       # curation: exclusion rules
provenance_note = "corrupt console rows excluded"
```

The platform compiles the declaration onto the §2 machinery: one executor, N declarations. A
pack MAY still ship hand-written SQL verbs for shapes the grammar can't express (multi-table,
window functions) — those remain ordinary skills, and the coverage map records which quantities
are declaration-backed vs bespoke.

## 6. Coverage integration

`gold.tables`/`describe` output feeds the coverage reconcile (ADR-113): every *gated* quantity
must have a producer among {generic verbs × declared quantities × bespoke verbs} in the
**installed** capability set. No hardcoded verb tables anywhere in a serving layer.

## 7. Non-goals

- Free-form SQL execution for callers (the filter grammar is deliberately small).
- Cross-extension OLTP joins (ADR-049: reads ride the data platform).
- Tier-4 dynamical models (domain model tier, per ADR-113).
- Write paths of any kind (`side_effects=False` is load-bearing).

## 8. Acceptance

- A fresh install + one ingested table can answer "mean of `<column>` last week" via chat, CLI,
  and MCP with identical values and a provenance block. Uninstalling the data platform returns
  the same question to a clean abstention.
- A declared quantity and the equivalent `gold.aggregate` call return byte-identical `data`.
- A restricted-tier row never appears in any generic-verb result for an unprivileged caller
  (test proves the filter can fail closed).
