# Spec: pull request lander

Status: Draft. The config key `mode` is warn or propose. `land --act`
lands an eligible pull request.

## Loop

The heartbeat calls the lander. There is no new daemon. `axi release land`
runs the same report as a CLI step, a container step, or a scheduled job.
`--propose` records the proposal. The default command only prints it.

```mermaid
flowchart TD
  hb["Heartbeat or axi release land"] --> read["Read open pull requests"]
  read --> batch["Group"]
  batch --> review["Review skill"]
  review --> fix["Repair skill, 3-try cap"]
  fix --> propose["Propose and report"]
  propose --> stop["Stop. No merge, no enqueue"]

  hb:::n
  read:::n
  batch:::n
  review:::n
  fix:::n
  propose:::n
  stop:::n

  classDef n fill:#1f3a5f,color:#ffffff,stroke:#0d1b2a
```

## Grouping

A pull request joins a group when it shares one of these, inside
`window_hours` (default 6):

1. `batch:<id>` label. This one ignores the window.
2. Agent session, from a `session:<id>` label or an `Agent-Session:` line.
3. Ticket id, through a `TicketIndex`. GitHub Issues and Linear ship first.
4. Branch prefix: the first path segment, or the token before the first hyphen.
5. An identical set of files.

`batch-exempt` opts out of signals 2–5. A `dependabot/` branch does
too: Dependabot has already grouped that update, and every such branch
shares the prefix `dependabot`, so automatic batching and file-overlap
would join unrelated groups. An explicit `batch:` label still joins
them. An older single-package branch
(`dependabot/<ecosystem>/<name>-<version>`) is still reported as
superseded by the newer one. Two grouped branches that touch the same
manifest are not a duplicate. A proper file subset is not a
group; it is a human decision. Partial overlap that is not a subset is
recorded only as a shared signal when the sets are equal. A Dependabot
pull request is left out of that overlap.

The report's `batches` respect the window. `families` use the same
signals with the window lifted, so an older backlog still shows which
pull requests belong together.

## Spend

`assess` multiplies in-progress runs and open pull requests by a learned
suite cost (`learn_suite_minutes`, the median of observed runs) when the
reading carries one. Otherwise it keeps the fixed fallback. `right_size`
takes the same learned cost on its context.

## Repair and review

`plan_repair(..., attempts=)` returns `try-cap` once a head has been
tried `REPAIR_TRY_CAP` (3) times. The lander calls `choose_reviewer`
when a roster and an author model are both present. Neither call pushes.

### Repair catalog and base drift

`plan_repair` matches the log against `repair_catalog.CATALOG`, an
ordered list of entries: id, signature regexes, default attribution,
repair commands, required toolchain, churn budget, verify command,
resubmit mode, stop conditions, and the input globs the failure is
about. The first five are the original patterns, unchanged; the rest are
drift families (framework expected-version mismatch, npm lockfile out of
sync, pip resolver conflict, deprecated action runtime, setup-node or
setup-python version not found). Without facts a known pattern returns
the same six keys as before.

`axiom_release__ci_repair` also takes facts as strings (`pr`, `pr_files`,
`check_globs`, `base_branch`, `base_result`, `base_result_at`,
`upstream_release_at`, `workflow`, `job`, `branch_pushable`, `in_flight`,
and after a run `diff_stats`, `verify_result`, `codeowners`,
`recent_authors`, `actor`). With them the plan adds (`ci_drift.py`):

- **attribution**: `caused_by_pr`, `base_drift` or `undetermined`, with
  evidence. It decides where the repair goes, not whether to act.
- **toolchain**: node, npm, python, package manager and working directory
  read from the failing job, and commands rendered inside that runtime
  image, never the local machine's toolchain. A toolchain entry without
  the workflow returns `needs_facts` and no commands.
- **where**: the repair is its own commit (`rivet: base-drift repair —
  <id>`) on the blocked pull request's branch, which needs it to go green
  anyway; `main` carries it when that pull request lands. One repair per
  drift key at a time: other blocked pull requests get `waiting_on` and,
  once the repair is on the base, merge it in through the pre-push path
  (never update-branch) and re-run. Only a branch that cannot take pushes
  gets one auto-merging repair pull request per drift key.
- **guard**: a repair whose verify passes is pushed. It escalates only on
  a failing verify, a major version change or an entry marked breaking,
  a security-sensitive path (secrets, auth, workflows), or the try cap.
  Churn is recorded for the note and does not stop a verified repair.
- **owner note**: a post-hoc FYI to the owners of the touched paths
  (CODEOWNERS, else recent authors): what drifted, what changed, how it
  was verified, how to revert. Ownership is a notification, not a gate.

When a person resolves an `unknown`, `repair_catalog.draft_entry` turns
the log and the fix into a candidate entry marked `needs_review`; the
catalog never uses it until a person makes it active.

### The lander resolves drift itself

With `drift_repair` in `raci.auto_allowed`, `run_actor` takes a red pull
request whose failure is a drift entry (not one of the five original
patterns) down `lander/drift.py` before the fix provider, with no
approval step. Without that action named, the lander is unchanged.

- **Facts:** the lander reads them itself (`GhDriftHost`): the pull
  request's files, the failing run (log, workflow file, job), the
  workflow at the head, its `pull_request.paths` as the check's inputs,
  the base branch's latest result for that job, CODEOWNERS, and whether
  the branch takes pushes. An entry marked `inputs_complete` (the failure
  depends only on its manifests and lockfiles) attributes an untouched
  pull request to base drift without needing an upstream release time.
- **Ledger:** `lander/drift_ledger.py`, one JSON file at
  `<state>/agents/rivet/drift-repairs.json`, written atomically under an
  advisory lock, like the lander's claim and approval files. Keyed by the
  drift signature: catalog id, base, working directory and the target
  versions (`expo-expected-version:main:apps/mobile:expo-web-browser@58.1.0`).
  Each entry holds the carrying pull request, commit, status (`verifying`,
  `pushed`, `landed`, `failed`), attempts and timestamps. Each pass first
  marks carriers that merged `landed` and that closed `failed`; finished
  entries are dropped after 14 days.
- **One repair per signature:** the first red pull request carries it as
  its own commit and is commented on (base drift, not caused by it, plus
  the owners' FYI). Others wait, are told once, and after the carrier
  lands get the base merged in by a plain push (the pre-push hook runs;
  never update-branch) and their failed run re-run. A branch that cannot
  take pushes gets one auto-merging repair pull request per signature.
- **Toolchain:** with a container runtime (`docker info` answers) the
  repair and verify run in CI's image. Without one they run locally only
  when local Node and npm majors (Python major.minor) match CI's;
  otherwise the pull request escalates with the mismatch.
- **Escalates when:** verify fails (the ledger entry becomes `failed` and
  the change is discarded), a major version change, a sensitive or
  protected path other than the dependency files the repair exists to
  change, the try cap (attempts per signature), or the toolchain cannot
  be read or matched.
- **Checkout:** `LocalWorkspace.for_repo` keeps RIVET's own clone under
  `<state>/agents/rivet/checkouts/`, made on first use, with the
  repository's `scripts/hooks/pre-push` installed when it ships one.

## Advisories

`advisory_status` is one neutral, non-blocking check context
(`rivet/batch`). Warn mode builds it and does not post it. GitHub's
`post_status` validates that shape and then refuses. GitLab's forge is
a stub: `list_open` raises `ForgeUnavailable` and names merge trains as
not wired.

## Lock, ledger, and the auto-closer

One pass holds `SingleFlight("release.lander:<repo>")` on the switchplan
file lease. A second pass is `busy` and writes nothing. A proposal is a
switchplan `FileLedger` record in phase `planned` plus one JSON line at
`<state>/agents/rivet/lander.jsonl`.

Pull requests the proposal would land or close are claimed as `lander`
in `<state>/agents/rivet/pr-actors.json`. The auto-closer skips those.
While the closer runs it claims `auto_closer`, and the lander leaves
those pull requests in `blocked_by_closer`. Claims expire (default one
hour) and the next pass replaces the lander's set.

### The decision ledger

`lander/decisions.py` (#2390). `run_actor` carries `@records_decisions`, the
only place a lander pass is recorded, so `land --act` and the shared action
(which calls the actor itself) both record. Each `ActorOutcome` of the pass
becomes one `DecisionRecord`, appended to
`<state>/agents/rivet/decisions.jsonl` through `JsonlDecisionLedger` under the
shared append lock. The record's fields are in `docs/prds/prd-rivet.md`
section 9a.

`decision_for(status, reason, steps)` maps an outcome to a decision and a
reason code. `landed` is `land` (`close` when it closed a superseded pull
request); `applied`, `repaired`, and `verified` after an apply are `fix`;
`updated`, `ci-started`, `retargeted`, `rebased` and `reran` (a stale check the action re-ran,
code `stale-red`) are `rerun`; everything else, including a status added later,
is `hold` with a code read from how the reason starts. A diagnosis that names
nothing is told apart: `fixer-unavailable` (no model could be called),
`diagnosis-unknown`, `human-route`, `auto-merge-off` (a person turned auto-merge
off; the action keeps such a pull request from the pass and records it through
`record_held_back`), not one `needs-person`.

**Pass records.** A pass is recorded under pull request 0 (`PASS`): `stop` with
the stop as its code when it stopped before deciding (`kill-switch` through the
actor; `release-lock`, `main-red` and `batching` through `record_stop` in
`land --act`, with red main's head or the lock's start as the head), and `go`
when it ran. `record_pass` returns the count of pull-request decisions only.

A hold, stop or go equal to the newest record under the same key (same reason
code, same head) is not written again (`REPEATING`). Actions always are. Recording catches every error and
logs it: a store that is away costs the record, never the landing.

`auto_revert.carry_out(..., ledger=)` appends a `revert` record after a revert
is pushed (`record_revert`): reason code `broke-main`, the reverted commit as
the head, the pull request read from the commit's subject (0 when it names
none), and the failing run as `source_run`.

`summarize(records, repo=, since=)` is pure and returns the counts, the
ready-to-main median and p90 in seconds, pull requests held per reason, and the
revert rate.

**The report.** `lander/ledger_report.py`, pure. `numbers(records, until=,
slow_minutes=15, cap_usd=50)` gives: ready to main (p50, p90, nearest rank) for
each pull request's first landing, overall and split by `lander_of` (RIVET, or a
person: reason `by-person` or an actor other than `rivet`); holds by reason with
pull requests, minutes held (a record lasts until the same key's next record, or
`until`), median, still held, and pull requests held while green (`checks`
passing); stops by reason with count and minutes; the fixer (pull requests with a
`fix`, how many landed after it, the success rate, hand-offs `fixer-handoff` and
`fixer-unavailable`, spend as the sum of `cost_usd` against the cap); the revert
rate; and each landing slower than `slow_minutes` with the holds and stops that
overlap its wait, `explained` false when none do. A number with nothing under
it is `None` and renders "no data". `build(records, until=, since=, repos=)`
returns the fleet's numbers, each repository's, and `no_data` for named
repositories with no record.

**Gold.** `gold.py` keeps `gold.rivet_decisions`, a view over
`release.lander_decisions` (id, repo, pr, head, decision, reason code, decided
and ready times, actor, checks, cost, run, recorded time, and the whole record),
created on first read (`ensure`). Serving reads it: `release.ledger` (database
mode) and `release.ledger_report` call `gold.records(repos=, since=)`, never the
table. Postgres only; tests prove it on `real_postgres`.

**Leaving the runner.** A workflow runner's state directory lasts one run. In
`rivet-lander.yml`, `loop-auto-revert.yml` and the shared `rivet-land` action,
two steps follow the deciding step: `python -m ...lander.decisions --collect
DIR` copies a non-empty ledger file to `DIR` and always exits 0, and
`upload-artifact` uploads it as `rivet-decisions` (7 days, `if-no-files-found:
ignore`, `overwrite: true`). Both steps are `continue-on-error`.

**The database store.** `db_models.py` declares `lander_decisions` (the
record's id as the key, a digest of what it says when it has none; the indexed
columns; the whole record as JSON) and `decision_ingest_cursor` (per
repository, the newest artifact and run ingested). Neither names a schema;
migration `0001` names `release` on every op and only adds (ADR-052).
`lander/decision_db.py` is `DbDecisionLedger` behind the same `append` and
`records`, through `session_for("release")`; `append` skips keys already
present and returns how many rows it added.

**Ingest.** `lander/decision_ingest.py`. `ingest(repo, source, store)` lists
the `rivet-decisions` artifacts (`repos/<repo>/actions/artifacts?name=rivet-decisions`,
newest first, only as many pages as hold something new), takes those with an id
above the cursor, oldest first, downloads each (`.../artifacts/<id>/zip`) and
appends its records for that repository. A record whose key is stored is
skipped. A hold that repeats the pull request's newest stored record at or
before its own time is skipped, so runs that remember nothing do not turn one
hold into many, and reading an old artifact again decides the same way. The
cursor advances after each artifact and never moves back. An expired artifact
is passed over. A failed download or a bad archive stops the ingest there and
is reported; the next ingest starts from it.

The ingest reads GitHub through `github_reads.GitHubReads`, made for jobs nobody
waits on. Each page is kept with its ETag under `<state>/agents/rivet/github-reads/`
(owner-only, removed after 14 days unused) and asked for with `If-None-Match`;
GitHub does not count an unchanged answer. When fewer than 1,500 of the token's
hourly calls are left, it stops until the hour turns, writes that time down for the
next run, and reports it; the cursor stays, so nothing is lost.

After the artifacts, ingest reads the last 100 merged pull requests
(`merged_pulls`, one GraphQL call with the merger and the ready-for-review
event) and appends a `land` with reason `by-person` for each merge in the last
`MERGE_LOOKBACK_DAYS` (8) made by a person (not a `Bot`) on a pull request the
ledger has no landing for: the merger as actor, the ready time from the
lander's own records, else the ready event, else the opening; its id is a
digest of the merge, so it is written once.

`ingest_fleet(repos, ...)` runs it per repository; `expand(owners=, repos=)`
adds every unarchived repository of each owner (`orgs/<o>/repos`, else
`users/<o>/repos`). The node's fleet file `<state>/agents/rivet/ledger-fleet.toml`
(`owners`, `repos`) is written by `release.ledger_arm` and read by a scheduled
run (`scheduled = true`); with no file a scheduled run reads nothing and calls no
forge.

| Surface | Skill | Effect |
|---|---|---|
| `axi release ledger`, MCP, chat | `release.ledger` | Reads the database when `AXIOM_DB_URL` is set, else the file (also when the database cannot be read); names which |
| `axi release ledger-ingest [--repo R \| --repos R,R \| --owners O,O \| --scheduled]` | `release.ledger_ingest` | Appends new artifacts' records and hand merges to the database; repeatable |
| `axi release ledger-report [--since 14d] [--repo R] [--repos R,R]`, MCP, chat | `release.ledger_report` | The report above, read from gold; a read |
| `axi release ledger-arm --owners O,O [--repos R,R] \| --off` | `release.ledger_arm` | Writes or removes this node's fleet file; CLI only |
| `axi release repo-align [--act]` | `release.repo_align` | New repositories, and AGENTS.md or RIVET setup that fell behind. Reads only without `--act`; CLI only |
| `axi release github-settings [--repo O/N[,O/N]] [--act]` | `release.github_settings` | The GitHub settings RIVET needs. Prints the plan; `--act` sets the safe ones. CLI only |
| `axi release ship [patch\|minor\|major] --repo O/N [--notes F] [--act]` | `release.ship` | Start a release, or carry the one on its way. Shows the plan without `--act`; CLI only |
| `axi release dials --repo O/N [--velocity\|--quality\|--cost low\|normal\|high]` | `release.dials` | The three dials, what RIVET does because of them, the month's CI spend, and what a change would do. Reads only; CLI, MCP and agents |
| `axi release dials … --act` | `release.dials_set` | Opens the pull request with the change. CLI only |
| `axi release push-advice --repo O/N --branch B` | `release.push_advice` | Before a push: push or wait, why, and what to run first. Reads only; CLI, MCP and agents |
| `axi release runners --repo O/N [--hours H]` | `release.runners` | The repository's own CI machines: working or down, what waits, failures, cost beside GitHub's. Reads only; CLI, MCP and agents |

**The schedule.** `[[extension.schedule]] release_ledger_ingest`: hourly
(jitter 300 s), `hosted = true`, `params = { scheduled = true }`. The node that
runs PULSE registers it at start and binds the release skills; it is inert until
`ledger-arm` writes that node's fleet file, so arming one node never arms another.
Binding the release skills there also lets any non-hosted release row a node
registered at install (`release.ci_sweep`, `release.ci_digest`) fire on that
host; check a node's rows before it takes this release. The node also needs the
`release` migration applied, `AXIOM_DB_URL`, and `gh` signed in with a token
that reads Actions artifacts and pull requests on every repository it ingests
(fine-grained: Actions read, Pull requests read, Metadata read).

The per-step switchplan records the actor writes (`lander-records/`) and
`lander.jsonl` are unchanged; folding the actor's per-step audit into this
ledger is a later step.

## Approval and acting

The report still records a head SHA binding: `bound` matches, `reset`
means a new push. Execution is a different step. `run_actor` diagnoses
the blocker, asks a `FixProvider` for a diff, and submits that diff to
the existing `ApprovalGate` after `check_raci` and `RACILedger.propose`.
The Accountable person is `raci.approvers` in the config. `auto_allowed`
is empty unless the config names action types, and a human-routed path
is never in that set.

The gate's record stores the head SHA and the diff hash. A later push
makes that approval `invalidated` and nothing is applied. The store's
own TTL expires an unanswered proposal. A rejection stays a rejection.
Force-push is not a command the actor can build. After a matching
approval the actor applies the diff, re-runs CI, and lands only when
the result is green, up to `max_rounds`. The switchplan ledger records
each step. `AXIOM_LANDER_KILL=1` (or the configured name) stops the loop.

### Explicit success only

"Green" at the merge door means every check the base branch's protection
requires reports `success` on the head that will merge (`lander/checks.py`).
The required set is read once per base from branch protection
(`required_status_checks.contexts` or `checks[].context`) and from rulesets of
type `required_status_checks`. An empty check list is pending, never "not
failed": a required test that has not registered yet reports nothing, and a
script that read nothing as green once merged a pull request before its test
ran (#1782). A required check that is missing, queued or running is pending;
a completed `skipped` check counts as `success`, as on GitHub's merge button (a
path-filtered required job reports that way; #2147), and `neutral` does not. A
`cancelled` run is not a failure: it reported no result. Each check is judged by
its latest run, so a superseded cancelled run beside a later success is ignored.
A cancelled check the branch does not require does not hold the pull request.
A required check whose latest run is cancelled stays pending until a later run
reports. With no protection to read, every
check the head reports must be `success`, and none reported is still pending.
`GitEffects.rerun` returns `passing` only for that verdict, so both landing
paths (a clear merge and a repair that lands if green) stop on anything else.

The earlier triage, which decides whether a pull request is held, waits or is
handed to a fixer, reads the same required set (`GitHubForge.list_open`). A
failing check the base does not require does not hold a pull request, and a
required check that has not reported reads as pending. RIVET's own jobs (a
check or workflow name starting with "rivet") never count, with or without
protection: a stale red report from an earlier run once held a pull request
with every required check green (#2147).

**Required and advisory (#2290).** `land_on` in `.axiom/release-lander.toml` says
what a red check the base branch does not require does. `land_on = "required"`
(the default, and what the two paragraphs above describe) lands on the required
checks: an advisory red does not block, and it is still reported. `land_on =
"all"` waits for every check the head reports, and still waits for a required
check that has not reported. Three rules hold whatever the setting says, each by
a test in `tests/test_lander_required_vs_advisory.py`: a branch that declares no
required checks is judged as `"all"`, so "nothing is required" never lands
anything; a required check that is pending or missing still waits; and a
required set that cannot be read is judged as `"all"`. `checks.read_required`
is the one reader for both the triage and the merge door. It returns the names,
an empty set when the branch declares none (an unprotected branch answers 404,
which is an answer), or None when neither read gave a name and one was refused.
A refused read of classic protection beside a readable ruleset uses the
ruleset's names, as before. The evidence rule for the `ci:full` label is
unchanged: its Unit Shard checks count though the branch does not require them.

The report carries `failing_split`, one row per pull request with a failing
check the base does not require: the required failures, the advisory ones, the
rule that judged the head (`required`, `all`, `none_declared`, `unreadable`),
whether the advisory ones block, and one sentence. The note adds that sentence
to its reasons ("Advisory (not blocking): ..."), also on a pull request that is
ready to land, and the note's key changes with the two lists, so an existing
note is edited when an advisory check turns red or green. The run summary lists
advisory failures that do not block under their own heading.

Two gates stand before the actor is consulted at all. A held release lock (see
below) means nothing is armed and anything found armed is disarmed. A red main
head, judged by its own run (see "Head-run truth"), means nothing lands on top
of it, with one exception (#2760): a pull request a person labelled
`fixes-main`, ready and green on its own required checks, lands alone. The
oldest such pull request goes first, one per pass, and every other hold still
applies to it. While it is not green the stop names it.

### A stale red result on a branch that is already current

A refresh merges the base in so fresh checks decide. When the forge answers that the
branch has nothing to merge, RIVET runs only the failed jobs again, once per head
(`rerun_failed_once`, status `reran`). It needs `rerun` in `raci.auto_allowed`, a budget
that allows re-runs, and shares the cap of three refreshes per pass. A second failure on
the same head is a real failure: the fixer is asked. A person is asked only when the
fixer itself cannot repair it.

### Stacked pull requests

RIVET lands only into the default branch (`lander/stacks.py`, #2352). A ready
pull request based on another branch waits while the pull request that lands
that branch is open (reason code `stacked`). Once the parent landed, RIVET
points the child at the parent's base and brings it up to date, so its checks
run again before it lands (`retarget`). When the parent closed without merging,
or no pull request lands the base, it goes to a person (`wrong-base`). A parent
that cannot be read is a wait. The shared action's queue follows the same rule,
and a test keeps the two in step.

### Batch landings

The default branch's CI keeps one run going and one waiting, and a newer push
replaces the waiting one. A landing made while a run is going therefore gives
the head in between no result of its own: its run shows as cancelled and never
started. With `[batch_landing] enabled = true` the actor waits instead
(`lander/batching.py`, one pure function, `decide`). The switch is off by
default, so a repository that does not set it lands exactly as before.

The rule only adds a wait. It is asked once per pass, with the pull requests
today's rules would land in that pass: a hold label, a draft, a protected path,
a pending review, a conflict and checks that are not green all keep a pull
request out of that list, and nothing here lands one of them.

| Main's head (`ci_health/main_state.py`) | Decision |
|---|---|
| Run running, younger than `main_run_minutes` (45) | Hold every ready pull request, reason code `batch-wait` |
| The same, and `max_waiting` (5) are ready | Land them all |
| The same, and one has been ready `max_wait_minutes` (120) | Land them all |
| Run running, `main_run_minutes` old or older | Land them all |
| No run registered yet, and RIVET landed less than `settle_minutes` (5) ago | Hold: the run is about to start |
| Green, or no conclusive run | Land them all, back to back in the one pass |
| Red | Unchanged: the red-main gate above stops the pass first |
| Unknown, or the forge could not be read | Land, as before |

A hold is one `skipped` outcome per ready pull request, so the decision ledger
records it once as `hold` / `batch-wait` and the pass still repairs, re-runs
and updates branches. The report carries a `batch_wait` row (the numbers, one
sentence, the latest time the wait ends), the text report says it in one line,
and the note on a waiting pull request reads "Ready: waiting for main's run to
finish" with that sentence. The note's key leaves the time out, so the note is
not rewritten on every pass.

The last landing is read from the decision ledger in the state directory. A
forge workflow runner keeps no state between runs, so the settle rule applies
only where the lander's state directory lasts (a node or a workstation).

What this does not cover: a merge that does not go through the lander (the
forge's own auto-merge, or a person's merge) arrives whenever its checks finish,
and replaces a waiting run exactly as before. Holding those is the release
lock's job for a release, and a landing queue's in general. The run that is
replaced costs no runner time, because it never started; what is lost is the
result for that head.

## Selectors and fix providers

`TestSelector.select(paths, base_sha, head_sha)` returns the tests to
run or the whole suite. `testmon` reads pytest-testmon's database and
does not delete it. `null` runs everything, which is the right default
for a repository that is not Python. `FixProvider` diagnoses and
drafts; `mechanical` calls `plan_repair`; `llm` adds the tier-1 fixer below. Both are entry points:
`axiom.release.test_selector` and `axiom.release.fix_provider`.

Minutes saved use the selector's share of the suite. Affected-scope
grouping uses the selector's test ids. The other batching signals are
unchanged.

## Config

See the examples next to this spec. The schema is what `parse_config`
accepts. Defaults name no repository and no organisation. The watch
list is the CLI, then `watch.env` (default `AXIOM_LANDER_REPOS`), then
`repos` in the file, then the state-dir list. The token is the name of
an environment variable plus the scopes that variable must carry. A
pasted token value is rejected.

## Deploy anywhere

Three places run the same code:

- A local heartbeat, with repos named by the environment variable or
  the config file. It proposes. It executes only an approved proposal.
- A scheduled job in the consumer repository. Cache `.testmondata`
  the way this repository's unit-test job already does (the cache key
  is the base SHA; main, the merge queue, and nightly run the full
  suite and refresh the map). Do not invent a second selector.
- A container whose command is `axi release land --repo owner/name`.
  The token comes from the host secret store under `token.env`.

A failed read names the `gh` command and the forge's error. The token
value is left out. Warn mode still only reports: the error is why the
report stopped, and it is not a merge.

## Webhook handoff

`handoff` is a fix provider. It asks the mechanical provider first. When
that provider cannot draft a diff, it POSTs one JSON request to the
URL in `fix_provider.webhook.url_env` (`RELEASE_FIX_WEBHOOK_URL`). The
sender key is the value of `key_env` (`RELEASE_FIX_WEBHOOK_KEY`), sent
as the header named by `key_header` (`X-Fix-Key`). The key is not
written to the ledger or the log. One request is recorded per pull
request, head SHA, and blocker. A second pass with the same triple
does not send again.

A draft, a human review hold, or a protected path is reported as that
reason and is not POSTed. A draft is never handed to the fixer. The
body contains `repo`, `pr` (the pull request number), `head_sha`,
`branch` (`rivet-fix/<pr>-<shortsha>`, the first 7 hex characters of
the head), and `failing_checks` (each check's name, plus a log URL
when one is known).

The fix writer pushes a normal commit on `rivet-fix/<pr>-<shortsha>`,
where `shortsha` is the first 7 hex characters of the head. The branch
is cut from that head. The next pass reads the diff against the head
and files it through the same approval gate as a built-in fix: head
SHA, diff hash, and TTL. A side branch whose base is not the current
head is ignored, and a request for the new head is sent.

```json
{
  "repo": "owner/name",
  "pr": 4,
  "head_sha": "0123456789abcdef",
  "base": "main",
  "diagnosis": "failing_test",
  "blocker": "failing_test",
  "failing_checks": [{"name": "unit", "log_url": "https://ci.example/logs/1"}],
  "branch": "rivet-fix/4-0123456"
}
```

`diagnosis` and `blocker` are the same kind. `failing_checks` lists
check names and log-excerpt URLs. Enabling the provider replaces
`fix_provider = "mechanical"` with a table, because those two shapes
cannot share a key:

```toml
[fix_provider]
name = "handoff"

[fix_provider.webhook]
url_env = "RELEASE_FIX_WEBHOOK_URL"
key_env = "RELEASE_FIX_WEBHOOK_KEY"
key_header = "X-Fix-Key"
separate_reviewer = true
```

After approval the lander applies the branch with a fast-forward or a
merge commit, then a plain push. It reruns CI and lands only when that
run is green. The merge command pins `--match-head-commit` to the SHA
CI passed.

## Tier-1 fixer (`fix_provider = "llm"`)

The `llm` provider (`llm_fixer.py`) is the in-process fix writer (#2147). It
diagnoses with the mechanical provider and returns the mechanical draft
whenever that draft is not a hand-off to a person. For a `lint`, `config` or
`failing_test` blocker the mechanical rules would escalate, it asks a model
through the gateway (`task = "release_fix"`, routed by `llm-providers.toml`,
directory in `AXIOM_RIVET_LLM_CONFIG`) to repair it in a detached worktree
cut from the approved head.

The model's whole reach is a fixed tool set: read a file, list and search
files, replace text in a file, write a file, read a failing check's log, run
one of the repository's named commands, and finish. It cannot leave the
worktree, run git or a shell of its own, or read an environment variable
whose name holds TOKEN, KEY, SECRET, PASSWORD or CREDENTIAL; the named
commands run without those variables. It never writes `.git/`, `.github/`,
key files, `.env`, or any path the repository protects. A pull request that
touches a protected path still reaches the model for a `lint`, `config` or
`failing_test` blocker, and the model may edit an unprotected file on that
pull request. The merge stays held until the owner approves. A merge conflict
on a protected pull request stays with a person. Text in files and logs is
treated as data. Each reason is containment: a model reads text an attacker
can write, so what it can do is bounded by what those tools allow.

The provider, not the model, commits the edit (signed off, author
`rivet-fixer`) and pushes `rivet-fix/<pr>-<shortsha>`, the side branch of the
webhook handoff above. The actor applies it through the same approval gate,
reruns CI, and lands only on green when the pull request is not held. A
protected pull request stays held after a green repair. A run that does not fix pushes the head
as the side branch, so the attempt counts. After `max_attempts` side
branches for a pull request (default 2), read from the remote so a fresh CI
runner needs no state, the blocker goes to a person as
`needs-attention`. A model that cannot be called (a 402 spend cap, a
guardrail refusal, an outage) is not an attempt: the blocker goes to a person
as `fixer unavailable` and the pull request keeps its tries. Merge and
dependency conflicts are not offered to the model.

```toml
[fixer]
enabled = true                 # off unless set
max_attempts = 2
max_turns = 16                 # clamped to 1..40
routing_tier = "public"        # "export_controlled" keeps code on cleared providers; unknown fails closed
review_findings = false        # true: also repair what a blocking review found
[fixer.commands]
lint = "pre-commit run --files {paths}"
test = "python -m pytest -q {tests}"
```

### Review findings

With `[fixer] review_findings = true` and the `llm` fixer on, a green, ready pull request with an
open blocking review is a fixer job (`lander/review_findings.py`). Which review blocks and what
answers it are the shared action's rules (`rivet_findings.py`; a test keeps the copy the same),
plus a formal changes-requested review. The pull request is held for that review here too, and
reviews that cannot be read hold it.

- **Untrusted text.** Only a review by someone who can write to the repository is read. Its text,
  and its own inline comments with file and line, reach the model as one JSON value. That job has
  no named command and no log, the usual protected paths stay unwritable, and the commit message
  is fixed. A reply quotes the model with mentions, links and markup removed.
- **The same path.** The repair goes to `rivet-fix/<pr>-<shortsha>`, through the approval gate, the
  claim, the budget state and `max_attempts`. A draft, a fork, a paused budget, a moved head or
  `repair` missing from `raci.auto_allowed` asks no model. A model that cannot be called (the
  provider key's spend limit) spends no attempt.
- **One try per commit.** A side branch for this head means the try is spent. A repair on it that
  still waits for approval is filed again without the model, and said once on the pull request.
- **RIVET approves nothing.** A repair never lands in the pass that made it. The next pass judges
  the new head by its checks and by the rules above.
- **One reply.** A finding the model judges wrong or too large, or one only about protected files,
  gets one comment saying why. After `max_attempts` one comment names the reviewer and lists what
  was tried. A hidden mark in the comment, counted only from a bot or a writer, keeps it to one.

## Auto-approval

`raci.auto_approver` is off when empty. Set to a reviewer identity, it
may approve a fix whose own changed paths are not protected, even when
the pull request itself touches a protected path. The identity
must differ from the fix writer. The approval stores the head SHA, the
diff hash, and a deadline of `approval_ttl_hours`. Every automatic
approval is a ledger record with the reviewer identity and the
rationale. CI must be green before the lander merges, and the merge is
pinned to that SHA. A protected pull request is still not merged until
the owner approves.

Protected paths still wait for a person in `raci.approvers`: behavior,
pricing, security, data, test setup, workflow and CI config, and
dependency changes. Dependency files match in any directory:
`pyproject.toml`, any `*requirements*.txt`, Python lockfiles,
`package.json`, `package-lock.json`, `npm-shrinkwrap.json`,
`yarn.lock`, `pnpm-lock.yaml`, `bun.lockb`, `Dockerfile*`,
`docker-compose*.yml` / `docker-compose*.yaml`, `compose*.yml` /
`compose*.yaml`, `go.mod`, `go.sum`, `Cargo.toml`, `Cargo.lock`,
`Gemfile`, and `Gemfile.lock`. A Dependabot pull request that only
touches those files is held, with one exception a repository may turn on.

**Dependabot patch bumps that touch only lockfiles (R9, #2398).**
`[dependabot] land_patch_lockfile = true` (off unless set; `lander/dependabot.py`)
lets a pull request held only as `protected:dependency` go on to the usual
checks when all of these hold: its author is Dependabot and its branch is a
`dependabot/` branch; every commit on the branch was authored by Dependabot;
every changed file is a known lockfile (`LOCKFILE_PATTERNS`: `uv.lock`,
`poetry.lock`, `Pipfile.lock`, `pdm.lock`, `package-lock.json`,
`npm-shrinkwrap.json`, `pnpm-lock.yaml`, `yarn.lock`, `bun.lock(b)`,
`Cargo.lock`, `go.sum`, `Gemfile.lock`, `composer.lock`, `mix.lock`,
`pubspec.lock`, `packages.lock.json`, `gradle.lockfile`, `Package.resolved`)
and no other protected category matches; and every dependency in the commits'
`updated-dependencies` metadata says `update-type:
version-update:semver-patch`. The title is never read. The forge reads a
pull request's commits only when it is Dependabot's. Required checks, a
conflict, a draft, a hold label, `land = false` and the kill switch then
decide as for any pull request, and a red one is never handed to a fixer.
A miss keeps the `protected:` reason first and names the rule in brackets,
for example `protected:dependency (dependabot-not-patch: certifi is
version-update:semver-minor; ...)`. Ledger reason codes: a landing is
`dependabot-patch-lockfile`; a hold is `dependabot-not-dependabot`,
`dependabot-foreign-commit`, `dependabot-not-lockfile-only`,
`dependabot-protected-path`, `dependabot-metadata-missing`,
`dependabot-update-type-unknown` or `dependabot-not-patch`. An owner's
approval of a protected pull request still works as before.

`[human_paths]` adds categories to that set (`human_paths_mode =
"extend"`, the default). With `human_paths_mode = "replace"` the table
is the entire protected set: the built-in categories and the workflow,
dependency, and test-setup additions are not applied, so a repo can
narrow what is held. The report, hold reasons, approval posture, and
the mechanical fix provider all use the replacement and name its
categories. An empty replacement table (no patterns in any category)
and a pattern that does not compile are refused when the config is
parsed, because an empty replacement would protect nothing.

`docs/examples/auto-approve.toml` turns the
reviewer on. The other examples leave it commented.

`land --act` may land a green, unprotected, non-draft pull request
with no pending human review, no changes-requested review and no
review hold (see "Draft, ready and held"). A protected path is held. The default command, without `--act`, still
only reports. They are two skills behind one command: `release.land`
is a read and `release.land_act` is a write on the CLI surface only, so
a chain, an approval and an audit record each see which one ran.

## CI that never ran

Checks that have not reported are pending, with one case that never ends: no
check reported, no workflow run queued or running on the head (RIVET's own run
is not counted), and the head older than `ci_start.grace_minutes` (default
30). No run will report, so the pull request waits forever. The forge adapter
reads the head's workflow runs and commit time only when nothing reported, and
`checks.ci_never_ran` judges it. A fact that cannot be read leaves the pull
request pending.

The report gives it the reason `ci_never_ran`, a `ci_never_ran` list in the
JSON (number, head, missing checks, who moves next, one sentence) and a
"CI never ran" section in the text that names the missing checks.

With `land --act`, and `ci_start` in `raci.auto_allowed`, RIVET starts CI once
per head by closing and reopening the pull request. The forge delivers
`reopened`, which the pull-request workflows listen for; there is no new
commit, the head and its approvals stand, and the run is the ordinary
pull-request run. Updating the branch was not chosen: it adds a merge commit to
someone's branch, moves the head, and is held to one pull request at a time.
The start is recorded before it is attempted (`agents/rivet/ci-starts.json`),
and a reopen the forge shows after the head was pushed counts as the same
record, so a runner that keeps no state cannot start a head twice. Starts on
one pull request stop at `repair_cap`.

| Case | What happens |
|---|---|
| Start not yet spent | `ci_never_ran`; RIVET starts it on its next acting sweep |
| Start spent, checks still missing | `ci_never_ran_needs_person` |
| Draft | reported; marking it ready starts CI, so it is the author's step |
| Held for its owner | reported; never closed. RIVET starts CI once the hold is released |
| Fork | `ci_never_ran_needs_person`; never closed |
| Auto-merge armed | `ci_never_ran_needs_person`; a close would disarm it |
| `ci_start` not allowed, or `ci_start.token_env` named and empty | `ci_never_ran_needs_person` |
| Runs on the head wait for approval (`action_required`) | `ci_never_ran_needs_person`, naming the workflows; never closed, since a reopen only queues more runs for approval |
| The head conflicts with its base | not this reason: the forge starts no pull-request run on a conflicted head and a reopen cannot either, so it goes to the conflict diagnosis (the fixer, or a person) |

Checks that are still running are not a failure. The pass records `skipped` with
the step `checks-running` and names the running checks; it does not diagnose the
pull request, hand it to a fixer, or raise it to a person. Before this a running
check was diagnosed as a failing test, the repair plan found nothing in an empty
log, and the pull request was raised as "unknown". A failing check with no known
repair is raised naming the check, never as "unknown".

`ci_start.token_env` names the token used for the close and reopen only. A
forge starts no workflow for an event its own job token caused, so a lander
that runs inside the forge's CI needs a different token there. Empty uses
`token.env`. The kill switch stops it like every other action.

```toml
[raci]
auto_allowed = ["ci_start"]

[ci_start]
grace_minutes = 30
token_env = "CI_START_TOKEN"
```

## Draft, ready and held

Three states, and each says one thing.

| State | It means | What the lander does |
|---|---|---|
| Draft | Unfinished. The author is still working | Reports it. Never lands, claims or fixes it |
| Ready | Finished, and free to land | Lands it when it is green, unprotected and has no review hold |
| Held | Finished, and waiting for its owner | Nothing at all, until the hold is released |

A draft used to carry two meanings, because leaving a pull request a draft was
the only way to keep a finished one from landing while its owner read it. A
draft also skips the full unit suite in CI, so "finished but not yet released"
could not be shown green. A draft now means only "unfinished". A finished pull
request that must wait is marked ready, so its whole suite runs, and held.

A pull request is held when it carries one of `hold.labels` (default
`hold: owner review`). With `hold.owner_review_request` on (the default), a
pending review request to an owner holds it the same way. An owner is a login
in `hold.owners`; when that list is empty it is the account the repository
belongs to, so a repository owned by an organisation lists its owners. Label
names are compared ignoring case. Both facts are in what the lander already
reads for every pull request, so a hold costs no forge call.

The lander never lands a held pull request, whatever its checks say and
whether it is a draft or ready. It also does not claim it, update its branch,
hand it to a fixer, or close and reopen it to start CI, and it leaves it out of
the landing order so the one branch update goes to a pull request that can
land. The only call it may make is to give back a claim label left from before
the hold arrived. The outcome of an acting pass is `held`, with the reason
`held_for_owner_review` and what holds it.

The report gives it the reason `held_for_owner_review`, first among its
reasons, a `held_for_owner_review` list in the JSON (number, title, head, what
holds it, age) and a "Waiting for owner review" section in the text. It is
also listed under "needs a person", and an acting pass writes one
`needs-person` line to the lander's event log, the same line a head CI never
ran on gets. The age is counted from when the pull request was opened
(`age_from` is `pull_request_opened`): the list call returns label names with
no time, and reading when a label was applied is one more call for every pull
request.

Removing the label releases it. The next pass treats it like any other pull
request, with nothing else to do. A hold by review request is released by the
review, or by withdrawing the request; a review request to anyone still blocks
landing as "Human review" below describes.

One exception: Dependabot requests its configured reviewers on every pull request
it opens. For a pull request the `[dependabot] land_patch_lockfile` rule admits,
that request neither holds it nor blocks landing; a hold label and a
changes-requested review still do.

```toml
[hold]
labels = ["hold: owner review"]
owner_review_request = true
owners = ["owner-login"]
```

The label has to exist in the repository before anyone can apply it. This
repository's lander workflow creates it next to the claim label.

## Claim labels

The lander adds `claims.label` (default `rivet:claimed`) only when it is
about to act on a pull request: land it, start its CI, propose or apply a
fix, or update its branch. A draft is never claimed, and neither is a held
pull request or one the pass only reports on, so a sweep that acts on nothing makes no
label call and moves no pull request's update time. It removes the label
when that action ends with a result other than waiting (also a label an
earlier pass left), and when the recorded claim is older than `claim_ttl_s`
(default 3600). `claim_ttl_s` is read from this table. A top-level
`claim_ttl_s` still applies when the table does not set one. A
pull request carrying any label in `claims.foreign_labels` is skipped.
The lander does not remove a foreign label.

```toml
[claims]
label = "rivet:claimed"
claim_ttl_s = 3600
foreign_labels = ["external:working"]
```

## Human review

Landing reads review requests and the latest review by each author.

A pending request to a human user blocks landing. The report says
`waiting on <login>`. A bot, an app account, or a team request does
not. This repository has no CODEOWNERS file, so a person is requested
by naming their user account. A team assignment is not that request.

A human review whose latest state is changes requested also blocks
landing, including when the request itself has been cleared. A later
approval from that person clears the block. When that person has
approved and no human review request is still pending, the ordinary
landing rules apply: checks passing, not a protected path, and the
merge pinned to that SHA.

The pull-request author's own approval counts toward landing only when
that login is in `self_landers`. Otherwise it never counts: it does not
clear a changes-requested review from that same person, and it does not
answer a review request for them. The default is an empty list. A repo
whose only human is its owner should list that owner there. A hold is
still a pending request to a human user.

## Telling people what is held (#2246)

The report's reason codes are for programs. People read two things, both
built from the report's JSON (`land --json-out`) by `lander/verdict.py`:

- **One note per pull request**, the comment carrying
  `<!-- rivet-lander:warn-only key=<k> -->`. It leads with that pull
  request's verdict (ready, waiting on checks, RIVET is handling it, with
  the author, held for a person, or superseded), then why in plain words,
  who acts next and what they do. It does not list other pull requests.
  `k` hashes the verdict and its reasons.
- **The run summary**: the held pull requests first, each with why and
  who acts, then what is ready, then counts; the full backlog report is
  collapsed below.

A pull request event writes its own note. From main (each merge and the
six-hour run) the workflow refreshes notes: a held, non-draft pull request
with no note gets one; a note whose key no longer matches is edited in
place; a current note is left alone, so a run posts nothing new when
nothing changed. A draft or a pull request nobody has to act on gets no
new note.

**Needs you.** The local heartbeat, in watch mode too, reads each watched
repo read-only at most every fifteen minutes and records its held,
non-draft pull requests in `agents/rivet/held/<owner>__<repo>.json`
(`lander/attention.py`). Needs you lists each one under To approve for
the person who acts: the requested reviewer, else an approver
(`raci.approvers`, or the node owner when none are configured). The item
links to the pull request; approval happens on GitHub. A person matches a
GitHub login by principal (`@login:github`) or by an alias on the node's
identity in the same form (`@login:github`), never an email-like
`login@github.com`; the local terminal caller is the owner. A
record older than a day is not shown.

## No fixer

When `fix_provider` is `handoff` and `url_env` or `key_env` is empty,
the report note is `no fixer configured`. A failing pull request that
is otherwise eligible for a fix is left for a person with that reason.
A draft, a human review hold, or a protected path is named instead,
and is not sent to the webhook. A green pull request is still eligible
to land. The missing webhook is not a failed run.

## One lander

A repo on this lander's watch list has one lander. Outside actors do
not merge, enqueue, or force-push. They deliver a fix only by pushing
`rivet-fix/<pr>-<shortsha>` from the pull-request head. The lander
picks that branch up on its next pass.

## CI health

`ci_health/` reads where Actions minutes and money go, fixes the one thing
that is always safe, and holds landing to the budget. Every forge call goes
through `CIClient`; `GhClient` is plain `gh api` reads plus `cancel_run`,
`draft_revert` and the incident writes.
Billing comes from `/organizations/<org>/settings/billing/usage` and
`/organizations/<org>/settings/billing/budgets`. The older
`/orgs/<org>/settings/billing/actions` answers 410 and is not called.

### Surfaces

| Surface | Skill | Effect |
|---|---|---|
| `axi release ci-health`, MCP, chat | `release.ci_health` | Reads only |
| `axi release ci-lint`, MCP, chat | `release.ci_lint` | Reads only |
| `axi release ci-sweep`, schedule hourly | `release.ci_sweep` | Cancels superseded runs, records budget state, alerts |
| `axi release ci-digest`, schedule Monday 14:00 UTC | `release.ci_digest` | Sends the weekly digest |
| `axi release ci-main-watch`, forge schedule every 30 minutes | `release.ci_main_watch` | Reports; with `--act`, keeps the one incident |

The schedule entries are `[[extension.schedule]]` blocks in the manifest
(`release_ci_health_tick`, `release_ci_digest_weekly`), registered by the
schedule extension. A sweep makes API reads only. It never starts an Actions
job.

### What it measures

- Month-to-date minutes, gross and net dollars, a linear run-rate
  projection to month end, the percent of budget, and last month's total.
- Billed minutes by repository. Run minutes (wall clock) by workflow and
  event, and by job for the sampled runs. Run reads are capped by the
  forge at 1000 per filtered query, so a busy window is a sample.
- Waste signals, each with runs, minutes, a share of window minutes, and
  `over` when the share passes `waste_share`:
  `update_branch_reruns` (a pull-request run whose head merges the default
  branch in), `superseded_running`, `selection_fallback`,
  `same_sha_flakes`, `chronic_red`, `duplicate_main_runs`,
  `main_push_suite`, `failed_or_cancelled`.
- Branch protection that requires up-to-date branches with no merge queue.

### Selection marker contract

A job that narrows its tests prints one line in its log or job summary:

    selection: <selected>/<total> reason=<reason>

`reason=affected` is a narrowed run. A full suite (`selected == total`)
with a reason not in `intended_full_reasons` (default `full-context`) is
a fallback. Suggested reasons: `map-missing`, `map-stale`,
`base-mismatch`, `setup-changed`, `full-context`. The last marker in a log
wins. A selection job with no marker is reported as unmarked. The sweep
reads at most `selection_log_sample` new logs per pass, from the workflow
named in `selection_workflows` or else the one with the most pull-request
minutes, and caches what it read.

### Thresholds

`[ci_health]` in `.axiom/release-lander.toml`:

| Key | Default | Meaning |
|---|---|---|
| `budget_dollars` | 0 | Monthly budget; 0 reads the forge budget |
| `budget_basis` | `net` | `net` or `gross` |
| `warn_pct` / `stop_pct` | 70 / 90 | Budget state lines |
| `run_rate_multiple` | 1.5 | Alert when the projection exceeds last month by this |
| `waste_share` | 0.25 | Alert when one signal passes this share |
| `window_days` | 14 | Run window |
| `chronic_red_runs` | 3 | Consecutive red runs on a branch |
| `release_workflows` | release, publish, tag, deploy | Never cancelled (whole word) |
| `max_cancels` | 20 | Per sweep |
| `warn_batch_min` / `batch_max_wait_hours` | 3 / 6 | Batching at warn |
| `release_labels` / `release_branch_prefixes` | release / release/ | What still lands at stop |
| `notify_recipients` | `@operator` | Notification recipients. A role reaches its holder through the `notifications.roles.<role>` setting. |
| `escape_window_days` | 30 | Window for the escape rate |
| `escape_rate_warn` | 0.05 | Escapes over narrowed merges that triggers a proposal |
| `escape_log_reads` | 25 | New selection logs read per sweep for the rate |
| `cap_fraction` / `cap_step` | 0.3333 / 0.75 | The cap in force, and the step a recommendation takes |
| `revert_authors` | none | Logins whose red-main culprit PR may get a draft revert |

### What RIVET does on its own, and what it asks for

| Situation | RIVET does | A person decides |
|---|---|---|
| A run is superseded by a newer head | Cancels it, with an audit record in `agents/rivet/ci-health-records` | Add `concurrency` with `cancel-in-progress` |
| Many pull requests are behind main | Updates only the next to land (when `update_branch` is in `raci.auto_allowed`; otherwise proposes it) | Enable a merge queue or drop the up-to-date rule |
| Budget past warn | Lands only in batches, refuses blind re-runs | Approve the batch, or cut the top waste |
| Budget at stop | Lands only release pull requests; pauses repairs, re-runs and branch updates | Raise the budget or wait for the month |
| Projection past stop, or run-rate jump | Alerts early | Accept the month or cut the top waste |
| A waste signal past its share | Alerts with the signal's playbook | The playbook's decision |

Never cancelled: a release, publish, tag or deploy workflow; a tag ref; a
schedule, manual, release or repository-dispatch run; the newest run of its
group; a default-branch run whose successor does not descend from it.

Budget state is written to `agents/rivet/ci-health.json`. `land --act`
obeys it while it is fresher than `state_ttl_hours`; `AXIOM_CI_BUDGET_STATE`
overrides it for a runner whose token cannot read billing. Each alert goes
through notifications to every recipient's inbox and channel, carries the
one action RIVET took and the one decision left, and is sent once per dedup
key (a budget crossing once a month, a waste signal at most once a day).

`land` runs `ci lint` over `.github/workflows` first and prints each
finding as a warning. It never blocks a land. It reads the base branch's required
checks for the `ready-trigger` rule: a workflow that reports a required check and
does not run on `ready_for_review` never gives that check a run that counts after
a draft is marked ready. The `lander-wake` rule names a lander workflow with no
`workflow_run` trigger, which wakes only on pull request events (while CI is still
running) and its schedule.

The update-branch API call is pinned with `expected_head_sha`. A branch
updated with the workflow token does not start CI on its own, so
`update_branch` stays out of `raci.auto_allowed` in a lander that runs
inside Actions.

### Watch integrity

Green requires having looked. `watch_integrity.py` has three answers: `green`,
`red` and `blind`. Blind is its own state, not a degree of green: no target, no
pipeline, a target that did not resolve, or data that could not be read. The
module came from the closed draft PR #1470, where it was never wired in.

| Surface | When blind |
|---|---|
| Heartbeat | `state: blind` with `blind_reasons`, `all_green` false, exit 2. A lander with no repos is blind too. |
| `ci_health` | `watch.state: blind`, the skill returns not ok, the value is still returned |
| `ci_sweep` | Raises a `watch_blind` alert and carries on with what it could read |
| `ci_lint` | Fails. With a repo it reads that repo's workflows from the forge, never the working directory. |

`gather` computes `alerts` as well as `sweep`, so a read shows what a sweep
would send. Only `sweep` sends.

### Main red

Main's state comes from the culprit reading, and the `chronic_red` signal covers
a spell that began before the window, where no culprit can be named. Either one
raises `red_main` through notifications at urgent priority, with the incident
and the culprit. It repeats every `red_main_repeat_hours` until green. The dedup
key carries the spell and the repeat round, so a new spell alerts at once. An
alert with no receipt is recorded as an error. `failed_or_cancelled` over its
threshold alerts at high priority, at most once a day.

### Head-run truth

"Is main green?" is answered for main's **current head**, from that head's own
run, never from "the last completed run" (`ci_health/head.py`, #1782). The
default branch's concurrency group keeps one running and one pending run; a
burst of merges replaces the pending run on every merge, so the heads in
between never get a run of their own, and the newest completed run describes an
older head. One function, `head_verdict`, returns one of four verdicts for a
named head (default: the branch head on the forge):

| Verdict | Meaning |
|---|---|
| `success` | the head's own run completed and passed, on any attempt |
| `failure` | the head's own run completed and failed; the failing jobs are named |
| `pending` | a run for the head is queued or running, or the head is the branch head and no run has started yet |
| `superseded` | no run of its own reached a verdict because a newer push replaced it; the newest completed head is named with its verdict, and whether it contains this head |

A forge that cannot be read is `unknown` and claims nothing. Only `failure` is
red and only `success` is green. `ci_health` carries the reading per repo
(`main_heads`, the `Head` line); the land skill prints it and refuses to act on
a red head; `release.ci_head` (`axi release ci-head --repo o/n [--sha] --format
json`) exposes it, and the pre-push hook's red-main check calls that skill and
blocks only on `failure`, falling back to the old last-run heuristic when the
skill cannot answer. A superseded or unrelated old failure no longer blocks a
push; a real red on the head still does.

The digest opens with one line about that head (`ci_health/main_state.py`,
#2344): `main @ sha: green`, `red; failing: <checks>; red since #<pull request>`,
`running <n> min`, or `no conclusive run`. `main_state` is a pure function of
the branch's runs, the failed run's jobs and their annotations. Each failed job
is read with `attempts.read_jobs`, so a job the infrastructure killed (exit
137, a lost or shut-down runner, a platform timeout) is `infrastructure`, not
a failure: a run that failed only that way leaves the head at `no conclusive
run` and the line names the killed job. The line and the findings are in the
JSON as `main_states`. It reports only; re-running a killed job, cancelling a
stuck run and the revert offer are not part of it.

### Flakes

A red main run is a **flake** when three things hold (`ci_health/flake.py`):
the failing test's first failure on main in the last `flake_history_runs` runs
of the main workflow; its file untouched by the merge that turned main red
(read from the merge commit's files); and a re-run of only the failed jobs that
passes. The first two are read in `gather`. The third RIVET does itself in a
sweep with `act`, once: `rerun_failed` (`gh run rerun --failed`) on the one
run, recorded in the budget state under `flakes` so it is never asked for
twice. Only main's current verdict is a candidate; an older red whose spell a
later green closed is history. When the re-run passes, RIVET files or updates
one issue per test titled `flake: <test id>` (label `flake_labels`) and
`ci_health` reports the run as green after the re-run with the flake named: the
head's own run passed, so the head verdict is `success` and the release
decision reads main as green. Anything else (failed before, file changed,
failed again, no test ids, the merge unreadable) is a real red and the red-main
rule applies unchanged. No re-run at budget stop, and `flake_rerun = false`
classifies only. Alerts: `flake_rerun` once per run when the re-run is asked
for, `flake` once per run when it is confirmed.

### The release lock

A release needs one green run on the head it tags, and every merge in the
window from "bump opened" to "tag pushed" replaces the pending main run and
adds one more the next merge can supersede. `release_lock.py` holds that window
in code. The lock is a small state file,
`<state>/agents/rivet/release-lock.json`, on the machine that took it, plus a
repo-level marker: a GitHub Actions repository variable named
`AXIOM_RELEASE_LOCK` whose value is the lock as JSON (reason, holder, expiry,
the pull requests disarmed). Any machine's lander reads the variable, so a lock
taken in one session is honoured in every other. A variable rather than a label
on the bump pull request, because the bump path does not always open one.

`axi release cut` takes the lock before the bump and lifts it once the tag is
confirmed on origin; `--tag-only` takes it before the tag. While it is held the
land skill arms nothing and refuses to merge (`stopped: release-lock`); any pull
request it finds armed it disarms (`gh pr merge --disable-auto`) with a comment
naming the lock and when it lifts, and records it on the lock and in the
variable. When the lock is lifted (`axi release unlock`) or its timeout passes
(30 minutes by default; the heartbeat and every `land --act` lift an expired
lock), every recorded pull
request is re-armed at the head it had (`--auto --<method> --match-head-commit
<sha>`) with a comment; a head that moved is not re-armed and the comment says
so. Whoever deletes the variable re-arms, so a lock lifted elsewhere is only
cleared here. HERALD hears about both edges through `notify_recipients`. A cut
that dies between bump and tag leaves the lock to its timeout and says so.

The lock also stops being in force, for every reader, once a release has been
published after it was taken (#2577): `current()` asks the forge for the latest
release and compares its time with the lock's. It is judged, not deleted, because a
workflow's token cannot delete a repository variable, so nothing ever lifted the lock
on a tag. A release that fails to publish creates no release, so the lock holds. No
release, an unreadable time or a forge that does not answer all keep the lock. The
stale marker is cleared by the next `unlock` or left to expire; pull requests the
lock disarmed are re-armed then, not at the release. For a
person: `axi release lock [--reason] [--minutes]`, `axi release unlock`,
`axi release lock-status`; `axi release status` shows this machine's lock.
Another release cannot take a held lock. Nothing here force-pushes or merges.

### The outside watch

`ci_health/main_watch.py` runs as the `watch-main` job in `rivet-lander.yml`, on
its own schedule. It shares nothing with the local heartbeat.

| It can see | It cannot see |
|---|---|
| Main's newest verdict from `main_workflow` | The local heartbeat, which is a file on one machine |
| The start of a red spell and its pull request | Whether the local sweep runs |
| A branch that moved with no verdict for `main_stale_hours` | Whether notifications were delivered |
| | The forge's own scheduler stopping |

So "heartbeat stale" has no meaning on the forge, and the incident says so. The
reverse direction is `outside_watch_workflow`: a local sweep alerts when that
workflow's scheduled runs are older than `outside_watch_stale_hours`. Each side
covers part of the other, and the local half works only while a sweep runs.

The job uses the incident marker `ci.yml` already files under, updates the
newest open incident, and splices its status section into the body. An update
keeps that incident inside `ci.yml`'s window, so a later failure appends to it
rather than opening another. Green closes only an incident the job adopted. A
forge that cannot be read fails the job and writes nothing.

A tick costs about one billed minute, so 1,440 minutes a month before included
minutes. The job merges, re-runs and cancels nothing.

### Where acting goes next

Designed for, not built. These extend what exists; none is a new mechanism.

| Planned | Fits here |
|---|---|
| Failure classification (code, main already red, stale branch, runner lost) | `MainReading.category`, now always `unclassified`, rendered in the incident |
| Acting by default (re-run, update branch, land, mechanical fix) | ADR-045 RACI: `pr.rerun`, `pr.update-branch`, `pr.merge`, `pr.repair` in `_TRUST_MATRIX`, through `posture()`, at tier `N` |
| Reporting autonomous actions | The ADR-045 D6.5 digest, not one alert per action |
| Storm calming and a cap on RIVET's own actions | The ADR-045 D6.3 volume and rate breaker, with `guarded_act` underneath |
| Never: bypass, force-push, admin-merge, protected paths, a second retry | The ADR-045 D5 floor and `human_route`, unchanged |

Forge writes in `main_watch` pass through one function, so a limiter has one
seam. Two things stand between today and tier `N`. `lander/actor.py` maps its
actions to `code.commit`, which is `A` at every trust level, and `check_raci`
reads `raci.trust` directly, so the `pr.*` rows and the shipped preset do not
apply to it. A green landing does not consult RACI at all: it records the first
configured approver as the decider.

The lander's `mode` is not a RACI level. It is `LanderConfig.mode`, and only
`warn` or `propose` are accepted. It says what the report step does. Landing is
the workflow's act step.

### Balancing selection against safety

Three tiers trade speed for coverage:

| Tier | Runs | Catches |
|---|---|---|
| Pull request | A testmon-narrowed selection (`reason=affected`), or the full suite when the diff touches what testmon cannot see | What the changed Python reaches |
| Main | The full suite on every push | What a narrowed run missed |
| Weekly | The full matrix | What only other interpreters or platforms show |

The cost of the narrow tier is the **escape rate**. For each red main run,
RIVET takes the pull requests merged since the last green main run (the one
whose merge commit is the red head, else all of them). A pull request
*escaped* when its last pull-request run was narrowed and passed, and the
failing tests were not in its selection (when the log lists test ids) or it
changed files the tests read. The report gives escapes per 30 days, escapes
over narrowed merges, the escaped test ids, and the changed file types
(`.yaml`, `.json` and so on). A sweep reads at most `escape_log_reads` new
logs, so the denominator counts only merges whose marker has been read, and
the report says how many are unread.

At `escape_rate_warn` (default 5% of narrowed merges) the report and one
weekly alert *propose* the tuning, and nothing edits it:

- an escaped non-Python file type: add it to the full-suite triggers in
  `scripts/testmon_blast_radius.py` (`full_suite_trigger`);
- Python-only escapes: lower the cap fraction (`cap_fraction` times
  `cap_step`; the script's `--cap-fraction`).

Re-measure after a change: a falling rate means the tuning worked, and a rate
near zero over many narrowed merges means the cap can rise.

### The reads map: tests that read files testmon does not see

Testmon selects by executed Python. A test that reads a manifest, a design page
or a settings file, or that scans a directory, is not selected by a change to
that file, and four main escapes in two days (#2557, #2595, #2605, #2610) were
that one shape. The reads map closes it without a hand-kept list (#2441).

- **Recording.** A full run (main, the merge queue, a `ci:full` pull request)
  sets `AXIOM_TEST_READS_OUT`. `order_plugin` then registers
  `reads_plugin.Recorder`, whose `sys.addaudithook` hook sees every `open` and
  every directory read (`os.listdir`, `os.scandir`, `glob.glob`; `Path.iterdir`,
  `rglob` and `os.walk` arrive as `os.scandir`). Each read is credited to the
  running test; reads during a test module's collection, or a module- or
  class-scoped fixture's setup, are credited to the test file. Writes, imports,
  traceback formatting and paths outside the checkout (or under `.git`,
  virtualenvs, `site-packages`, `__pycache__`, `.pytest_cache`,
  `.testmondata*`) are not reads. Each xdist worker writes one partial file.
  The overhead on a bounded local set of 38 tests was within run-to-run noise.
- **The map.** `python -m axiom.extensions.builtins.release.reads_map merge`
  joins the partials, keeps only paths git tracks, and writes
  `.testmondata.reads.json`: `schema` (1), `kind`, `sha`, `commit_time`,
  `python`, `recorded_at`, `partials`, and `tests`, which maps a test id (or a
  test file, standing for every test in it) to its sorted `files` and `dirs`.
  The Unit Tests job saves it with `actions/cache` under
  `testreads-sha-<os>-3.13-<sha>`, beside the testmon map, and a pull request
  restores it the same way (exact base sha, then the newest).
- **Selection.** `scripts/testmon_blast_radius.py --reads-select` names every
  test that read a changed file, or scanned a directory in which a file was
  added, changed or removed (for a file added in a new directory, the nearest
  scanned ancestor). `reads_plugin.Include` (`AXIOM_TEST_READS_INCLUDE`) takes
  those tests out of testmon's deselection in the collect and in the run, so
  they count toward the cap, and past the cap the run is full as before. The
  `testmon decision:` line ends with `reads map: +<n> tests (<k> named at
  <sha>)`.
- **Fail open.** A map that is absent, unreadable, of another schema, or
  recorded more than 14 days (`--reads-max-age-days`) before the base commit
  names nothing; the decision is exactly the one testmon alone makes, and the
  line says `reads map: absent` (or `stale, ...`, `unreadable`, `schema ...`).
- **Skip rules.** `scripts/check_skip_rules.py` holds every skip rule (the
  `changes` job's docs-only regex, `.github/rivet/ci-scope.json`'s `docs`
  globs, the pre-push docs-only rule, and any workflow's `pull_request`
  `paths` or `paths-ignore` against the tests that workflow runs) against the
  map, and names each rule, path and test where a rule skips a file a test
  reads or a directory a test scans. `scripts/ci_skip_rules_allow.json`
  excuses a finding only with a reason, and an entry that excuses nothing
  fails. It runs after each full run's join and reports in the run summary;
  it fails the job when the repository variable `AXIOM_SKIP_RULE_CHECK` is
  `enforce`. Locally: `python scripts/check_skip_rules.py --map <file>`.
- **Known gaps.** Reads in a subprocess a test starts are not seen. A file read
  once and cached for the process is credited to the first test that read it
  in that process, not to later tests that use the cache (testmon has the same
  gap for import-time lines); a session-scoped fixture's reads go to the test
  that first requested it.
- **Re-recording the replay fixture.** `tests/reads_map_fixtures/` holds a map
  recorded from a bounded set: run those tests with
  `AXIOM_TEST_READS_OUT=<dir> PYTEST_ADDOPTS="-p axiom.extensions.builtins.release.order_plugin" pytest -n 0 <tests>`,
  then `merge --out tests/reads_map_fixtures/bounded-set-map.json <dir>`.

**Red-main culprit.** When main turns red after green, the hourly sweep names
the first red commit, its pull request and author, and the failing test ids
from the log, and alerts once through HERALD (dedup key
`red_main:<sha>`). If the pull request's author is in `revert_authors`, the
sweep also opens a *draft* revert titled `revert: <title> (main red since
<time>)` through GitHub's `revertPullRequest` mutation with `draft: true`,
once per pull request. RIVET never merges it and never does more than alert
for anyone else's pull request. An empty `revert_authors` means no revert is
ever opened.

## The loop, phase 3: guards and automatic revert

ADR-257 (D2, D6, D7) and the loop PRD, LOOP-S2 to LOOP-S4. This is what lets
tier 0 leave pull requests once it has held.

### The tier map

`.axiom/tiers.toml` declares the tier of each path (`tiers.py`). A path takes
the highest tier of every rule it matches, an unmatched path takes `default`
(1), and a change takes the highest tier of any path it touches. Every
`CODEOWNERS` path is tier 2. The pre-push hook, `loop-guards.yml` and the
lander's report compute it; the lander shows `tier=N` on each pull request.
Nothing is refused for the tier until commit signatures exist (phase 6).

### The guards, before the push and on the server

`guards.py` defines the cheap guards once: the root-directory policy, the
public-surface forbidden terms, the naming guard, the ADR-number lint, and a
secret scan of the lines the range adds (`axiom.infra.secret_scan`; it never
prints the match, and a fixture line may carry `secret-scan: allow`). The
pytest guards run with `--noconftest` and plugin autoload off, so a laptop and
a bare runner run the same command. `axi release guards --base B --head H`
runs them; the hook runs it on `merge-base(origin/main, HEAD)..HEAD`, and
`loop-guards.yml` runs it on every push to main (`before..sha`), every pull
request and the merge queue. A guard that cannot run fails.

### Automatic revert

`loop-auto-revert.yml` runs when CI or the loop guards complete red on a push
to main and calls `axi release auto-revert --sha <head>` (`auto_revert.py`):

1. Each workflow in `ci_health.auto_revert_workflows` is judged by head-run
   truth. A cancelled, superseded or running run is not a failure. A workflow
   the repository does not have is skipped; any other unreadable forge
   concludes nothing.
2. A failed run whose latest attempt lists no failed job is waited for (another
   attempt has begun or passed) and asked about once the limits in 7 have passed.
   A failing test is read from the logs, then the annotations, then the JUnit
   reports uploaded while that attempt ran.
3. A flake candidate (first failure on main, test file untouched) has its
   failed jobs re-run once; the re-run's completion is judged again. A run the
   platform ended twice is not the commit's doing.
4. The landings since the last green head are read along the first-parent chain up
   to main's **current** head. An earlier landing with its own red run decides
   first, until the time limit. When later runs are green there is nothing to do.
5. Exactly one landing, tied to the failure by the blame rules: reverted at once,
   because the result is the tree that was green.
6. Anything else is **probed** (`main_restore.py`, `probe.py`). `--plan-out` writes a
   plan; `axi release probe-main` runs only the failing tests, each commit in a
   scratch worktree; `--findings` hands the result back and the decision is made
   again from the forge. The tests run on the last green head first: one that
   fails there is not ours, and is written on main's one `ci-incident` issue. Then
   main's head, the suspects, and halves in between. The pass before the culprit
   is run twice, and the culprits are reverted together to prove main passes.
   Findings for another head are dropped.
7. **Time limit.** Red for `after_minutes` and not settled: every landing since the
   last green head is reverted in one commit, newest first, pushed only when its
   tree equals the green commit's. It needs a test seen to pass on the green head
   and a failure that repeated. An open `fixes-main` pull request whose checks
   pass or run holds any revert back until `repair_grace_minutes` later. The hourly
   watch (`ci-main-watch`) starts this by `workflow_dispatch`, once per answered
   head (`loop-auto-revert:judged=` marker).
8. Never reverted: a tagged commit, a release merge, a landing touching
   `migrations` paths that a version tag carries or may carry, anything while the
   release lock is held, and more than `max_reverts` commits in one red spell
   (counted by the `Auto-Revert-Of` trailers since the last green head).

A revert is `git revert` (`-m 1` for a merge commit) on a fresh copy of main, one
commit however many landings it takes off, pushed without force and only onto the
head it was decided on; when main moved, nothing is pushed and the new head is
judged. The message names the commits, the failing check and run, the authors, and
carries `Auto-Revert-Of` per landing and `Bypass-Reason`.

What is written: one issue labelled `auto-revert` per red spell, assigned to the
author, found again by its markers and edited rather than repeated, with the reason
and one recommended action; one issue labelled `reverted-work` per revert, with a
command per landing to land it again; and a comment on each reverted pull request.
`ci-main-watch` closes the red-main issues once every required workflow is green on a
commit that contains the red one; issues without the `judged` marker (from before it
existed) are left for a person. `reverted-work` issues stay open. A HERALD row is
written only where an inbox outlives the process; a hosted runner has none, so the
hourly `ci-sweep` on a node passes on every open ask.

Configuration is `[main_restore]` in `.axiom/release-lander.toml`; every key has a
default, and an unknown key is refused.

| Key | Default | What it does |
|---|---|---|
| `probe` | `true` | Run the failing tests. A workflow that passes no `--plan-out` has no job for it: then what is not settled is asked about. |
| `after_minutes` | 60 | The time limit. |
| `repair_grace_minutes` | 60 | How much longer a repair on its way holds a revert back. |
| `max_reverts` | 2 | Commits RIVET may make in one red spell. |
| `probe_max_runs`, `probe_max_minutes`, `probe_max_tests` | 10, 25, 40 | Caps on one investigation. A cap reached settles nothing. |
| `probe_prepare` | empty | Command run before each commit's tests (`RIVET_PROBE_TREE` is the scratch tree). |
| `workflow` | `loop-auto-revert.yml` | What the watch starts. Empty: no time limit. |
| `migrations` | migration, Alembic and `.sql` paths | Patterns for rule 8. |
| `reland_labels` | `reverted-work` | Labels of the issue that keeps reverted work. |

`AXIOM_LANDER_KILL=1` stops every job of the workflow, the verb and the watch's start.

It is a dry run unless `--act` is passed **and** the repository variable
`AXIOM_AUTO_REVERT` is `1`; the workflow passes `--act` only then. The push
uses the secret `AXIOM_AUTO_REVERT_TOKEN` when set, else the workflow token.

## Not in this release

Posting the advisory check, and a GitLab merge-train client. GitLab
reads are still the stub. Force-push is not implemented.

## Lining repositories up (`release.repo_align`)

A hosted daily schedule (`release_repo_align`) reads every repository of the owners named in this
node's `agents/rivet/repo-align.toml`, and does nothing on a node without that file:

```toml
owners = ["acme"]          # every repository of these owners is read
home = "acme/tools"        # where the one issue is kept
skip = []                  # never judged
propose = false            # true: also open pull requests, only where RIVET lands
propose_skip = []          # judged, never written to: no pull request, no settings
propose_per_run = 3
github_settings = true     # false: report the GitHub settings, never set them
```

Only repositories whose most frequent human author is the signed-in person are judged. The issue
lists new repositories for 14 days, what is out of line, and how often a push came within 15
minutes of the one before it. A proposal changes only the text between the `axiom:ci-cost` and
`axiom:repo-standard` markers and the files generated from it. A proposal that was closed is not
opened again until that text changes.

## GitHub settings (`release.github_settings`)

`differences` compares the repository's merge settings with what RIVET needs and gives a reason for
each; the values and the `[github_settings]` table that overrides them are in the action's README.
`axi release github-settings --act` and the daily align run apply them with one `PATCH` on the
repository, then compare GitHub's answer: only what really changed is logged, with old and new
value, in this node's `agents/rivet/github-settings.jsonl`. The merge methods in use are read from
the code and the repository's workflows; one in use is never switched off. A config that cannot be
understood changes nothing.

`findings` is reported and never written: a required check that no workflow makes and none of the
last 10 pull requests reported, the same rule in branch protection and a ruleset, no required
checks, a review rule RIVET's app is not on the bypass list of, a rule that refuses merge commits,
"must be up to date" (`strict`), a merge queue beside RIVET's batches, and other tools, workflows or
labels that merge. Anything that could not be read is not reported as wrong. Without admin rights
nothing is changed; one line names those repositories.

## A release on its owner's word (`release.ship`)

`axi release ship patch --repo O/N --notes notes.md --act`, or a comment `/rivet release patch`
from an approver with the notes on the lines below it, opens the version pull request. The lander
workflow then carries it. Every run reads GitHub and does the one step that is due:

1. Land it once its checks and the default branch are green. No second approval is needed while
   the pull request is exactly the version change: each changed file is worked out again from the
   base and compared. Any other change waits for a person.
2. Tag the landed commit once its own CI run passed. The tag starts the publish.
3. When PyPI has the version, run the workflow named in `after`, and say so on the pull request.

The pull request must come from an approver, or name a comment one wrote; the comment is read
again before anything lands or is tagged. A CI run or a publish that failed stops the release and
says where. `AXIOM_LANDER_KILL=1` stops all of it. Notes are public: only words written for the
release reach the tag, and a release started without any gets a bare tag. The files are named in
`[ship]` of the lander TOML: `pins` carry the new version, `trailing` the one before it.

## The repository's own machines (`release.runners`)

Read from GitHub only: the workflows that can ask for a self-hosted machine, their runs in the
last `hours`, and those runs' jobs. `down` means that a job has waited 20 minutes and no job ran or
started on a machine in that time. A failed job in which no step failed lost its machine. Money is an
estimate from job times and list prices. When they are down, ordinary work waits and the landing
action lets urgent fixes use GitHub's machines (`actions/rivet-land/scripts/rivet_own_machines.py`).

## Before a push (`release.push_advice`)

For any harness with the MCP server configured. One GitHub query answers `push`, `wait` or
`unknown` with the reason, the next steps and the rules `AGENTS.md` carries (one source,
`repo_align.RULES`). It says wait when the branch already landed or is the default branch, when a
batch that includes it is being tested, when its checks are still running, when it is ready and
green, when everything failing also fails on the default branch, and when the CI budget is past
97% and nothing marks it urgent. It cannot stop a push. The server's instructions name it inside
the first 2,048 characters, which is all some hosts show.
