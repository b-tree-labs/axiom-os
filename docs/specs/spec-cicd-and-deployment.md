# CI/CD and Deployment Architecture

**Status:** Living document
**Last updated:** 2026-11-21
**PRD:** `prd-managed-infrastructure.md`
**Companion spec:** `spec-managed-infrastructure.md`

## Overview

This spec covers the full build-test-deploy pipeline for axiom and any domain
extension layers built on top of it. It is the CI/CD complement to
`spec-managed-infrastructure.md` (which covers runtime provisioning) and
`prd-managed-infrastructure.md` (which defines the service inventory and
agent-managed installation flow).

## Build Pipeline (Current — Optimized 2026-03-31)

### Local Developer Loop

```mermaid
graph TB
    C["git commit"] --> PC["pre-commit<br/>ruff lint + format<br/>~1s"]
    P["git push"] --> PP["pre-push<br/>lint + pytest -n auto<br/>~30s"]
    PP -->|Pass| R["Push to remote<br/>CI takes over"]
    PP -->|Fail| F["Fix locally<br/>never hits remote"]

    style C fill:#e3f2fd,color:#000000
    style PC fill:#e3f2fd,color:#000000
    style P fill:#e3f2fd,color:#000000
    style PP fill:#fff3e0,color:#000000
    style F fill:#ffcdd2,color:#000000
    style R fill:#c8e6c9,color:#000000
```

### CI Pipeline Shape

**axiom (GitHub Actions):**

```mermaid
graph TB
    UT["unit-tests<br/>Python 3.13"] --> B["build<br/>main, queue, tags"]
    IT["integration-tests<br/>pgvector"] -.-> N["notify-failure<br/>auto-issue"]
    L["lint"] --> B
    B --> PUB["publish<br/>tags"]
    NC["nightly<br/>3.11 and 3.12"] --> SIG["compat failure signal"]

    style UT fill:#e3f2fd,color:#000000
    style IT fill:#e3f2fd,color:#000000
    style L fill:#e3f2fd,color:#000000
    style B fill:#c8e6c9,color:#000000
    style PUB fill:#c8e6c9,color:#000000
    style N fill:#ffcdd2,color:#000000
    style NC fill:#fff3e0,color:#000000
    style SIG fill:#ffcdd2,color:#000000
```

Pull requests, the merge queue and `main` run the unit suite on **Python 3.13**.
Python 3.11 and 3.12 run in `.github/workflows/ci-python-compat.yml` on a
nightly schedule and on `workflow_dispatch`. A nightly failure fails that
workflow and files a `ci-failure` issue.

A tag whose commit already has a successful `CI` run on `main` does not repeat
the suite. It still builds the wheel and publishes.

A run on `main` is not cancelled when a newer merge starts. Each merge commit
keeps its own result (`#1237`). Pull requests cancel their superseded run.

Domain extension layers (hosted on their own CI) follow the same pattern, with
their own preflight, test, lint, build, and publish stages. See ADR-015 for
how axiom and domain layers share infrastructure without coupling.

### Caching Strategy

| Layer | What's Cached | Key | Invalidation |
|-------|--------------|-----|--------------|
| pip download cache | `.pip-cache/` | `pip-py{version}-{hash(pyproject.toml)}` | pyproject.toml change |
| venv cache | `.venv/` | `venv-{os}-{exact_python_version}-{hash(every pyproject.toml and lockfile)}` | any project or lock file, or the Python patch |
| ruff cache | `.ruff-cache/` | `ruff` (stable key) | Never (ruff handles internally) |
| Docker layer cache | Base image layers | `FROM` + `COPY pyproject.toml` layer | pyproject.toml change |

### Parallel Test Execution

The unit job sizes pytest-xdist at two workers per CPU the runner gives the
process, capped at 4. `-n auto` counts physical CPUs; on 2026-10-09 that was 2
workers and 1189s of wall clock for 2058s of test time. A restored `.venv` is
reused: the job recreates it only when the cached interpreter does not run.

A pull request runs the tests the cached `.testmondata` says the diff can
affect, when that count is at most 8000. `main` and the merge queue run the
whole suite and save the map under `testmon-sha-<os>-3.13-<sha>`. A pull
request restores that exact key, then the newest `testmon-sha-<os>-3.13-`
map, then a map still stored under the earlier `testmon-<os>-3.13-` key.

`addopts` carries `-m`, and pytest-testmon turns selection off when a mark
expression is set. Plain `pytest --testmon` then collects the whole suite,
the count exceeds the cap, and the pull request pays for the full run. The
pull request passes `--testmon-forceselect`, which keeps the marker and the
selection. A summary of no tests collected is zero tests. At 32 or more
selected tests the run uses the same worker count as the full suite; fewer
tests pass `-n 0`, which stays in-process.

The pre-push hook never runs a full sweep unless asked (`AXI_HOOK_FULL=1`): the
required CI checks run it, and on a developer machine it costs 20 to 35 minutes and
most of the free disk. Where CI would run everything, the hook runs the test files
the branch changed. Otherwise it makes the same choice with a local map, through the same
`scripts/testmon_blast_radius.py`. A worktree with no map copies the newest
sibling's, and keeps the commit that map was built at in `.testmondata.commit`,
so configuration changes since then still run every test. A push that changes
only documentation, by CI's rule, runs the document checks instead of the suite.

The full run records the map with `pytest -n "$workers" --testmon-noselect`.
Under pytest-xdist 3.8 and pytest-testmon 2.2 those fingerprints are content
hashes of the lines each test executed. Restoring that map on the same tree
selects nothing. A pull request does not save the map.

The same full run also records which repository files each test read and which
directories it scanned, saved as `.testmondata.reads.json` under
`testreads-sha-<os>-3.13-<sha>`. A pull request restores it the same way and adds
every test whose recorded reads the diff touches, on top of testmon's choice and
under the same cap; a missing or stale map adds nothing. After the join, every CI
skip rule is checked against the map (`scripts/check_skip_rules.py`). The design is
in the release extension's spec, "The reads map". The pre-push hook does not use it
yet: no local map exists.

Before selection, the pull request rewrites the map's stored package and
interpreter fingerprint to the interpreter that is about to run. Testmon
otherwise deletes the environment when any distribution's minor version or
the Python patch differs, and the replacement has no tests, so the whole
suite is selected. Which source files changed is still what decides the
blast radius.

### Finding a Failure Early

The unit job reads the whole tree through a few guard tests (a retired word, a
customer name, a stray directory), and one of them once failed 14 minutes into a
20-minute run. The shape that prevents it (#2441):

- **Guards first.** The Smoke job runs the repo-wide guard tests right after the
  install, from one list (`release/ci_guards.py`). The unit job needs Smoke, so a
  red guard means the long suite never starts.
- **Added fixtures narrow.** `--decide` reads `git diff --name-status`. A fixture
  data file that is only added cannot change a test that already ran; a modified
  or deleted one still runs everything.
- **Failed first.** Both unit runs load `order_plugin` through `PYTEST_ADDOPTS`
  (the step stays a bare pytest). With `AXIOM_TEST_ORDER=failed-first`, the default
  in CI, the latest run's failures run before anything else.
- **A history that outlives artifacts.** Each run appends every test's outcome and
  duration, and the area the change touched, to `${{ runner.temp }}/ci-history/runs.jsonl.gz` (outside the checkout, so the root-layout guard never sees it), kept
  with `actions/cache` under `test-history-<os>-<run>`. A restore takes the newest
  entry of the branch, else of main. The format (`release/order_history.py`) names a
  test by an opaque string so another language can write it.
- **Ranked order is shadow-only.** `AXIOM_TEST_ORDER=ranked` orders by chance of
  failing per second of runtime. Nothing sets it. On main, the run summary carries
  `order_replay replay`, which scores the ranked order against the recorded one
  (time to first failure and APFD) using only the runs before each failure. The
  repository variable `AXIOM_TEST_ORDER` turns it on, after the replay has at
  least 20 failing runs and shows a gain.
- **Early stop and a balanced tail.** A pull request passes `--maxfail` (5, or the
  repository variable `AXIOM_PR_MAXFAIL`); `main` and the merge queue pass 0 and run
  every test. Both runs use `--dist=worksteal`.

### Sharded Full Runs

A full run (main, the merge queue, a release) splits the unit suite into three shards,
each on its own runner, and starts them alongside Smoke and Lint instead of after them
(#2441 items 9 and 11). A pull request keeps one job: guards first, then the blast
radius from the cached map. `AXIOM_UNIT_SHARD=off` (a repository variable) puts full
runs back on the single job.

- **Split.** By module, balanced by recorded duration from
  `scripts/unit_shard_durations.json`, rebuilt with
  `order_shard table <history> --out scripts/unit_shard_durations.json`. The assignment
  is a pure function of the module name and that file, so every shard agrees with no shared
  state; a module the table does not know goes by `crc32(name) % 3`, so a new test file
  still runs, only less evenly. `order_plugin` applies it when `AXIOM_TEST_SHARD=<i>/3` is
  set, which keeps the "Run unit tests" step a bare pytest. A malformed value stops the run.
- **Proof.** Each shard writes a report (tests collected, tests kept, and a digest of each
  set). The Unit Tests job runs `order_shard verify --shards 3`: every shard reported, all saw
  the same suite, and the kept counts and digests sum to the whole. A test lost or run twice
  fails the required check even when the counts still agree.
- **The blast-radius map.** Each shard's testmon map holds only its tests. `testmon_merge`
  joins them (tests copy over, fingerprints are shared where file content is the same, links
  follow) and refuses, writing nothing, on overlap, a different environment, a different
  testmon version or an unfamiliar table layout; then the previous map stays. The join is
  lossless, but a testmon map is not reproducible even between two identical full runs, because
  the first test to import a module in each process carries its module-level lines. Measured on
  the release extension's own tests (1,094 tests, eight edits, four of which made existing tests
  fail): a map from a whole run, a map from a second whole run and the joined shard maps found the
  same share of the failing tests every time (2 of 2, 0 of 2, 1 of 1, 0 of 1; the zeros are testmon's
  existing blind spot for a changed module-level constant, in every map). The selections differ in
  size, as the two whole runs' do: the joined map selected 0 to 7 tests more or fewer than a whole
  run. Four informative edits is a small sample; the safe parts are that a refused join keeps the
  previous map and that `AXIOM_UNIT_SHARD=off` returns full runs to one job and one map.
- **Joined, not shared.** The Unit Tests job also joins the shards' history fragments into one
  record, and saves the joined map under the key a pull request restores. It runs on a hosted
  runner; it needs no heavy one.
- **Runners.** `b-tree-labs/ci-runners` caps runner VMs at 20 at once for this organization, with
  a job over the cap queued until the sweeper (every 5 minutes) launches it, a daily-launch alert
  at 400, and spot VMs with an on-demand fallback after 10 minutes. Three `gcp-8` shards plus Smoke,
  Integration and Install-Path use about 7 of the 20 for one full run, so two overlapping full runs
  and a few pull requests stay under the cap. More shards would add about 1.5 minutes of setup each
  for less and less wall time, and would crowd the cap.
- **What the runner image could carry.** A shard spends about 24 s starting its container and 13 s
  installing; the venv and pip are cached already. Baking the Python 3.13 toolchain, `pandoc` and the
  `axiom-os-lm[all]` dependency set into the `gh-runner` image in `b-tree-labs/ci-runners` would
  remove most of the 85 s of setup per shard. That repository is not changed by this work.

### Release Fast Path

A tag normally needs a completed green run of CI on its exact commit. A commit that changes only
version strings, on a parent with a completed green main run, is tagged without repeating the unit
suite (ADR-289). The "Tag or main already tested" job decides, reading the diff's content in
`release/version_bump.py`: `pyproject.toml` (one `version = "X.Y.Z"` line to a higher plain `X.Y.Z`,
matching the parsed `[project].version`) and the `actions/rivet-land` pins (each differing from the
line it replaces by exactly that version change), modified in place, one parent. The wheel build, the
prerelease wheel check and the publish checks still run. Any doubt runs the whole suite.

## Container Image Strategy

### Three-Layer Build

```dockerfile
# ─── Layer 1: Base (rebuilt monthly or on system dep change) ───
FROM python:3.12-slim AS base
RUN apt-get update && apt-get install -y --no-install-recommends \
    pandoc libpq-dev curl && rm -rf /var/lib/apt/lists/*

# ─── Layer 2: Dependencies (rebuilt on pyproject.toml change) ──
FROM base AS deps
WORKDIR /app
COPY pyproject.toml ./
RUN pip install --no-cache-dir ".[all]"

# ─── Layer 3: App (rebuilt on every push, ~seconds) ────────────
FROM deps AS app
COPY src/ ./src/
RUN pip install --no-cache-dir -e .
```

### Image Registry

| Image | Registry | Built by | Trigger |
|-------|----------|----------|---------|
| `axiom-base` | ghcr.io/b-tree-labs/axiom-os-base | GitHub Actions | pyproject.toml change or monthly |
| `axiom-signal` | ghcr.io/b-tree-labs/axiom-os-signal | GitHub Actions | Tag push |
| `axiom-api` | ghcr.io/b-tree-labs/axiom-os-api | GitHub Actions | Tag push |
| `pgvector/pgvector:pg16` | Docker Hub | Upstream | External |
| `ollama/ollama` | Docker Hub | Upstream | External |

Domain extension layers build their own app images FROM `axiom-base`, adding
only their domain-specific source code and configuration.

### CI Image Reuse

CI jobs should `FROM axiom-base` instead of `python:3.12-slim` to skip
dependency installation entirely. This requires:
1. Building and pushing `axiom-base` to ghcr.io on pyproject.toml changes
2. Updating CI configs to use the custom image
3. Fallback to `python:3.12-slim` + full install if custom image unavailable

## Deployment Architecture

### K3D Everywhere

All environments — from a single laptop to a multi-node cloud cluster — run
Kubernetes. Locally this is K3D backed by Docker Desktop (macOS/Windows) or
containerd (Linux). In the cloud this is EKS, GKE, or AKS. The same Helm
charts deploy everywhere with zero modification.

See `spec-managed-infrastructure.md` §"Single-Machine Topology (K3D)" for
the full K3D architecture and container runtime prerequisites.

### Deployment Topology

```mermaid
graph TB
    subgraph cluster["K8s Cluster"]
        subgraph app["App Tier"]
            SIG["Signal Pod<br/>axiom + extensions<br/>:8765"]
            API["API Pod<br/>future<br/>:8000"]
        end
        subgraph data["Data Tier"]
            PG["PostgreSQL<br/>(in-cluster or RDS/Cloud SQL)"]
            ADB["axiom_db"]
            DDB["domain_db"]
            PG --- ADB
            PG --- DDB
            S3["SeaweedFS / S3<br/>RAG packs"]
        end
        subgraph runtime["Runtime Tier"]
            LLM["Ollama Pod<br/>GPU node<br/>:11434"]
            GW["LLM Gateway<br/>in-process"]
        end
        subgraph platform["Platform Tier"]
            KS["Keystore<br/>K8s Secrets / Cloud SM"]
            OBS["Log Sinks<br/>file / cloud"]
        end
        SIG --> GW
        GW --> LLM
        SIG --> PG
        SIG --> S3
        SIG --> KS
        PG --> KS
        LLM --> KS
    end

    style cluster fill:#e3f2fd,color:#000000
    style app fill:#c8e6c9,color:#000000
    style data fill:#fff3e0,color:#000000
    style runtime fill:#f3e5f5,color:#000000
    style platform fill:#ffcdd2,color:#000000
    style SIG fill:#ffffff,color:#000000
    style API fill:#ffffff,color:#000000
    style PG fill:#ffffff,color:#000000
    style ADB fill:#ffffff,color:#000000
    style DDB fill:#ffffff,color:#000000
    style S3 fill:#ffffff,color:#000000
    style LLM fill:#ffffff,color:#000000
    style GW fill:#ffffff,color:#000000
    style KS fill:#ffffff,color:#000000
    style OBS fill:#ffffff,color:#000000
```

### Terraform + Helm Layering

Infrastructure provisioning is a two-layer pipeline. Terraform provisions the
platform (cluster, managed services, networking, IAM). Helm deploys workloads
into the cluster Terraform created. Terraform outputs feed Helm values
automatically.

```mermaid
graph TB
    DIS["axi infra<br/>discovery"] --> TF["Terraform<br/>apply"]
    TF -->|cluster, RDS,<br/>S3, IAM| HV["Generate<br/>Helm values"]
    HV --> HELM["Helm<br/>install"]
    HELM --> VAL["TIDY<br/>validates"]

    style DIS fill:#e3f2fd,color:#000000
    style TF fill:#fff3e0,color:#000000
    style HV fill:#f3e5f5,color:#000000
    style HELM fill:#c8e6c9,color:#000000
    style VAL fill:#c8e6c9,color:#000000
```

See `spec-managed-infrastructure.md` §"Provisioning Abstraction (Terraform + Helm)"
for the full provisioner interface and per-platform Terraform environment details.

In hybrid/private-cloud environments where shared services live on other machines
(not in K3D), Terraform's role is minimal — it creates the local K3D cluster and
Helm values are generated from `runtime/config/infra.toml` (the infrastructure
manifest provided by IT). See `prd-managed-infrastructure.md`
§"Network-Aware Discovery" for the `infra.toml` format and `managed` flag semantics.

> **Status check, 2026-10-06.** The Helm and Terraform flow described in this document is largely not
> implemented: the only chart in the repository deploys the secrets store, no workflow validates any chart or
> Terraform, and `axi infra` and `axi update` apply plain manifests and `kubectl rollout`, not `helm upgrade`.
> [ADR-170](../adrs/adr-170-a-release-is-proven-in-an-idle-slot-before-traffic-moves.md) and
> [spec-release-slots.md](spec-release-slots.md) specify the work that makes the serving tier match this
> document, starting with validating the IaC in CI.

### Update Strategies by Service Type

| Service | Update Strategy | Downtime | Rollback |
|---------|----------------|----------|----------|
| Signal Pod | Rolling update (`helm upgrade`) | Zero | `helm rollback` |
| API Pod | Rolling update | Zero | `helm rollback` |
| PostgreSQL | Alembic migrate before pod update | Brief (migration lock) | `alembic downgrade` |
| LLM runtime | Restart pod / swap model | Model reload time | Previous model tag |
| Keystore | Secret rotation + pod restart | Zero (rolling) | Restore from backup |
| SeaweedFS/S3 | Stateful — data persists across updates | Zero | N/A (data layer) |
| Observability | Config reload | Zero | Previous config |
| Auth (TBD) | TBD | TBD | TBD |

## Node Roles: One Definition for Every Target (2026-10-08)

A node is a set of roles switched on in values (ADR-164). All of them are
defined once, in `infra/charts/axiom-node`, and every target is derived from
that chart (ADR-170's "one set of code, several profiles"):

| Size (ADR-215) | Runtime | How it is produced | Use |
|---|---|---|---|
| `large` | Multi-node Kubernetes (a managed cluster, or RKE2) | `helm install … infra/charts/axiom-node -f values-large.yaml`, on a cluster prepared by `infra/charts/axiom-cluster` | The platform |
| `medium` | k3s, one server | the same, with `values-medium.yaml` | Staging; heavier site nodes |
| `small` | K3D | the same, with `values-small.yaml` | Laptops and desktops rehearsing production |
| `micro` | Docker, no Kubernetes | `python -m axiom.infra.deploy.compose_from_chart --chart infra/charts/axiom-node -f values-micro.yaml … -o compose.yaml` (generated, never edited) | Old or low-power hardware; shared hosts where only Docker is allowed; later, mobile and embedded |

**Roles** (`roles.<name>.enabled`):
- `edge`: the ingest edge (ADR-177).
- `producer`: a collector. It also serves the in-memory **realtime point**, fed straight from the source and never through a database.
- `twin`: a realtime consumer. Off by default; on bigger hardware, enabling it is the only change.
- `medallion`: the local medallion's database, in archive or primary mode.
- `forwarder`: ships bronze upstream.
- `edgePull`: a downstream pull on a schedule.

**Sizes** set every role's default resources: `micro`, `small`, `medium`,
`large` (the chart's `profile` key). The names before ADR-215 (`lowpower`,
`node`, `cluster`) render exactly as `micro`, `small` and `large` for one minor
release, and the install notes warn. An unknown name fails the render.

**Cluster base** (`infra/charts/axiom-cluster`, layer 2 of ADR-215): the
contract names every size above `micro` relies on. Storage classes
`axiom-fast` and `axiom-standard`, ingress class `axiom`, cert-manager with
issuer `axiom-letsencrypt`, the CloudNativePG operator, External Secrets
with store `axiom`, and an object store reached through the store entry
`object-store` (SeaweedFS installed by the chart, or the platform's S3). Each
component has `provided: true` for a platform that already supplies it (k3s
and RKE2 bundle Traefik; a cloud supplies block storage), in which case only
the name is bound.
`python -m axiom.infra.deploy.cluster_contract` checks a cluster against the
contract.

**Priority on constrained hardware.** The collector and the twin run at
`realtime` priority:
- on Kubernetes, a higher PriorityClass and guaranteed resources (requests equal limits);
- on Compose, more CPU shares and a negative out-of-memory score.

Storage, forwarding and pulls run at `background` priority and are throttled or
evicted first.

**One runtime image** (`infra/images/axiom-runtime`): a base Python and an
entrypoint. Packages are installed once per version onto the role's volume, at
`/data/venvs/<version>` with a `/data/current` link: the updater's layout
(ADR-179). A release never needs a new image, a restart never reinstalls, and
an update switches the link.

**Secrets are never in manifests.** Kubernetes references existing Secrets by
name. Compose reads an env file the operator writes from the vault
(`$<ROLE>_SECRETS_ENV`). An edge's keys file holds hashes only.

**Proof** (`.github/workflows/node-chart.yml`):
- `helm lint` and `kubeconform` across every profile, with the twin off and on;
- the generator's tests;
- `infra/smoke/node_chain_smoke.py`, run on generated Compose and on K3D: a
  producer pushes through the edge, a stub twin reads the realtime point, and a
  downstream pull gets exactly what landed (a rerun gets nothing). Every role is
  then restarted (on one Compose run, the Docker daemon itself), and the
  downstream pulls nothing new: nothing is lost and nothing lands twice.

**Footprint** (measured 2026-10-08, `lowpower`, now `micro`, the collector plus the local medallion):

| Target | Steady-state memory |
|---|---|
| Compose | about 135 MiB (database 59; collector 74 peak, live EPICS) |
| K3D | about 830 MiB (k3s control plane 455 + the same roles) |

Recommendation: generated Compose on old or small hardware; K3D or k3s on a
heavier node. Moving between them is a redeploy of the same chart.

**Never down from our own causes (ADR-182, extending ADR-170).** Every role
that serves runs in two slots behind one front (`blueGreen` in values; the
edge and `serve` have it on by default). The slots share the role's data
volume and each has its own installed packages (`/pkg`). The front is a
Service on Kubernetes and an nginx front service on a single host.

`python -m axiom.infra.deploy.bluegreen compose|k8s --role <role> --to <slot>`
starts the idle slot, waits for it to be healthy, routes to both, then to the
new slot, and keeps the old one. On Kubernetes, changing `active` changes only
Service selectors; on a single host, nginx reloads gracefully.

Migrations added since the last release may only add; contracting changes need
`# contract: <what> unused since <released version>`
(`axiom.infra.deploy.migration_guard`, in CI).

`infra/smoke/zero_gap_upgrade.py` deploys the edge blue → green → blue under
live load on Compose and on K3D, and passes only with 0 refused requests,
0 missing rows and 0 duplicates. Measured locally:
- Compose: 6,580 rows sent and 0 refused; 6,580 pulled; a rerun pulled 0.
- K3D: 7,140 rows sent and 0 refused; 7,140 pulled; a rerun pulled 0.

**The archive role, proven and measured** (`infra/smoke/archive_proof.py`, in
CI). On Compose at the lowpower profile with axiom-os-lm 0.68.0, 2026-10-08:
200,000 readings pushed, 200,000 in silver, 200,000 distinct, and the reader
role refused a write. Conform ran at 3,187 readings/s at 0.5 CPU. Peak memory
against the 384 MiB lowpower limit: medallion 163 MiB, edge 195 MiB. These
numbers come from Docker Desktop with the profile's limits applied, not from
the old host's kernel. W3 saw the edge peak at 287 MiB during a real day's
backfill burst. Init and companions carry a request but no memory limit.

**The node's declaration reaches its processes.** Every container that runs
Axiom gets the node file (`[node]` role, functions, agent policy, maintenance)
from `node` in values, written by the entrypoint to `$AXIOM_NODE_CONFIG`. A
role may set its own `agents` (the serving tier is `local`). The archive role
declares `agents: none`. Its proof shows that every process and listening port
is the edge, its front, conform and the database, and that a model call from
the edge or conform is refused (`LLMRefusedByPolicy`) (contingency C-48).

**A database volume is watched like the node's own.** `watchVolumes: [{label,
role}]` mounts another role's volume read-only and sets `AXIOM_DISK_WATCH`.
The archive edge watches the medallion's volume as `database`. The alarm floor
is 5 GiB or 10% free unless set (`AXIOM_DISK_ALARM_*`), which is well before
full. It appears in `/healthz` (`disks`, `disk_alarm`), in `status` (Local
archive, amber), and in the forwarder's heartbeat (`disk_used`, `disk_alarm`,
`disks`), where the platform's site health raises `disk_high`. A watch whose
volume is not mounted is an alarm, not a silence.

The W10 dress rehearsal (2 CPUs, 2 GB, Compose, a live collector plus a
TimescaleDB backfill at ~890 readings/s) went past that: at 384 MiB the edge
was OOM-killed 16 times in about 30 minutes, peaking at 388 MB anon-rss. Each
kill is a 502 to the collector, which retries without loss but stalls. The
archive role therefore gives its edge 768 MiB. A collector node on 2 GB
(collector 384 + edge 768 + medallion 384 = 1,536 MiB limited) leaves about
400 MiB for the OS, the front and the companions, and a test holds that sum.

**The archive frees space before its disk fills.** A `reclaim` companion runs
`axi data archive-reclaim` every 10 minutes. It acts only under pressure: the
disk holding `/data` is below its alarm floor, or the archive's own bytes
(bronze plus silver) exceed `AXIOM_ARCHIVE_BUDGET_BYTES`. Then it rotates out
data older than the declared minimum `AXIOM_ARCHIVE_KEEP_DAYS` (90 in
`values-archive.yaml`; empty means never delete), oldest first and only until
the pressure clears: first bronze batches already delivered upstream, through
the edge's own retention, so the outbox is never rewritten; then whole
`silver.signals` chunks. In contributor mode (`AXIOM_ARCHIVE_CONTRIBUTOR`) a
batch the forwarder has not confirmed is never deleted; with no forwarder
cursor on the node, nothing counts as delivered. Silver is a derived copy: a
reading whose bronze is still kept is rebuilt by the next conform. The last
pass shows in node status under "Local archive"; a pass that cannot clear the
pressure exits non-zero and says what it kept. Proof: `data_platform/
conformance/tests/test_the_archive_frees_space_before_its_disk_fills.py`.

**The serving roles.** `serve` is the platform: the gate, the API and the web
app (`axi serve`). `rag` is retrieval alone (`axi serve --profile rag`: `/rag`
and `/healthz`). `model` is the OpenAI-compatible model server and `chat` the
chat UI; both run their own images. All four are blue/green. A role that
names its own `image` gets no package environment. Its release is a new image
tag in the idle slot (`slots.green.image.tag`), and it may name its own user
(`runAsUser`). Both chat slots share one data volume, so the UI's own schema
changes must expand before they contract. The chat role sets
`RAG_EMBEDDING_ENGINE=openai`: the image's default engine loads a local
embedding model during startup, from a cache under that data volume, so a
fresh volume downloads it before the process listens and the slot is
OOM-killed before `/health` answers. `serve` and `rag` declare
`agents: local`, because they answer with a model. Every other role keeps the
node's policy.

**Scheduled work.** `jobs: {name: {schedule, command, …}}` renders one
CronJob per entry (`concurrencyPolicy: Forbid`), on the node of the role named
in `dataFrom` when the job uses that role's volume. On a single host each job
is a loop that keeps the same schedule. Three forms are accepted: `*/N * * * *`,
`M * * * *`, and `M H * * *` (UTC). Any other schedule is refused rather than
approximated.

**A collector updates by overlap** (`roles.producer.overlap.enabled`). The
collector runs under the switch supervisor (`python -m axiom.infra.switch
--worker`). A switch, `python -m axiom.infra.deploy.bluegreen
compose|k8s --role producer --overlap`, sends SIGHUP to the container's first
process. That starts the new copy beside the old one in the same container,
so nothing the switch depends on exits.

Each copy is told its own instance id, as `AXI_INSTANCE` and also under
`overlap.instanceEnv` when the collector names it differently. From that id
the collector keeps its own journal (`<journal>@<instance>`) and registers
under `<journal>.instances/`, both on the role's volume. It says it is ready
on `AXI_READY_FD`. `infra/smoke/zero_gap_overlap.py` proves this on both
targets: two switches, with no refused push, no missing reading, no duplicate
downstream, one journal per copy, and an empty registry at the end.

**Folded in so far.**
- **`src/axiom/setup/docker-compose.yml`** (the development database `axi infra` starts) is now generated from `values-dev-db.yaml`, and a test fails if it drifts.
  - It keeps the hand-written file's service name, container name, volume name and data path, so an existing install keeps its data. Proven: a row written under the old file survives the swap to the generated one.
  - The password comes from the caller's environment at `up` time (`axi infra` sets it from the vault) and is never written down. The old fallback password `axiom` is gone.

**Not duplicates, kept separate.** The per-extension charts deploy different services:
- `secrets` is OpenBao;
- `connect` is the presence agent;
- `observability` is Langfuse.

They stay their own charts; a node can depend on them as optional subcharts later. The `data_platform` chart's internal database is the medallion role and should become a dependency on this chart rather than its own StatefulSet, when that chart is next changed.

**The site node's serving tier: the migration path.** The production site node runs about 30 systemd units today. Nothing changes on it until a cutover. The order:
1. **The platform's next host is deployed purely from this chart** (the platform's planned move to a new host). The serving tier becomes roles (`serve` blue/green per ADR-170), and the timers become CronJobs or companions; each unit gets a role or is retired, listed unit by unit in the move's plan.
2. **Both run in parallel.** The new host pulls from the same ingest edge; the old node keeps serving until the new host's journeys pass (ADR-169).
3. **Cutover** moves the front door. The old node's units are stopped, not deleted, for a rollback window, then removed.

**Old kernels.** CI runners have current kernels, so behavior on an old one is not proven in CI. Before installing on an older machine, run this once on that machine and keep the output with the install record:
1. `uname -r`, `cat /etc/os-release`, `docker version`, `docker compose version`.
2. Generate the node's Compose file, `docker compose up -d`, and wait for every service to report healthy.
3. `docker compose restart`, then confirm every service comes back healthy and the collector's status shows no gaps.
4. Reboot the machine and repeat step 3's check.

Kernels older than 3.10, or Docker older than 20.10, are not supported. A failure at step 2 or 3 stops the install. Send the output to the platform team.

**Release artifacts and the offline install bundle (2026-11-21).** A version tag publishes three
things beside the package (`.github/workflows/publish.yml`), each signed by the keyless flow of
ADR-109 and none published from a pull request:

| Artifact | Where | Signed |
|---|---|---|
| The node chart, at the release's version, with the runtime image's digest set in `image.digest` | `oci://ghcr.io/b-tree-labs/charts/axiom-node` | `cosign sign`, by digest |
| The runtime image (`infra/images/axiom-runtime/TAG`: one tag per set of files, still published once from `main`) | `ghcr.io/b-tree-labs/axiom-runtime` | `cosign sign`, by digest |
| The offline install bundle, one per architecture | attached to the release, in parts under 2 GiB | `cosign sign-blob` over its manifest |

The bundle is for a machine with no network, at the `small` (K3D) and `medium` (k3s) sizes. Its
contents are listed, with a pin for every entry, in `infra/bundle/offline-bundle.toml`: both charts
(the cluster base with its dependencies inside), each size's values, every image the two charts name,
the k3s binary, install script and system images, K3D and its helper images, `helm`, `cosign`, and a
wheelhouse for the chart's `packages.pin`. `manifest.json` lists every file with its sha256, and
`manifest.json.sigstore.json` signs the manifest as the release workflow at that release's tag.

*The list cannot fall behind the charts.* `tests/infra/test_the_offline_bundle_holds_every_image_the_chart_names.py`
renders both charts at both sizes and fails on an image reference the list lacks; the installer
makes the same check on the operator's own values before it changes anything.

*The offline package source.* A role installs its packages on first boot, and so does every new
blue/green slot. With `packages.wheelhouse.enabled`, the chart runs the bundle's wheelhouse image
as `<release>-wheelhouse` and every container that installs packages gets `PIP_NO_INDEX` and
`PIP_FIND_LINKS` pointing at it. The wheels are resolved inside the runtime image for the bundle's
architecture, and the build installs them once with the network off before the bundle is written.

Build one (needs a network, `helm` and `docker`; a release does this for you):

```bash
python -m axiom.infra.deploy.offline_bundle plan  --arch amd64           # lists what would be fetched
python -m axiom.infra.deploy.offline_bundle build --arch amd64 --version 1.2.3 --out ./bundle
```

`--arch arm64` builds the other architecture; the release builds the architectures named in the
repository variable `AXIOM_OFFLINE_BUNDLE_ARCHES` (default `["amd64"]`). `--group chat` adds the
chat UI and the model server, which are off by default.

Install from one, on the machine with no network (Python 3.8 or later; Docker already installed
for `small`; root for `medium`, which installs k3s as a service):

```bash
cat axiom-offline-bundle-1.2.3-linux-amd64.tar.gz.part-* | tar -xzf -
cd axiom-offline-bundle-1.2.3-linux-amd64
python3 install-from-bundle.py verify                       # manifest and signature, nothing else
python3 install-from-bundle.py install --size medium --dry-run
python3 install-from-bundle.py install --size medium -f my-values.yaml
```

`install` verifies first and runs nothing from a bundle that fails: a changed, missing or unlisted
file, or a signature that is absent or not the release workflow's at the manifest's own version. It
then loads the images, starts k3s (or creates the K3D cluster) from the bundled files, and installs
the cluster base and the node from the bundled charts. A bundle built by hand has no signature and
needs `--allow-unsigned`. The signer the installer expects is the one the manifest names, and the
installer itself comes from the bundle: a site that must not take either on trust passes
`--identity`, `--cosign` and `--trusted-root` from its own records, and checks
`SHA256SUMS` from the release page before unpacking.

Not yet proven (each needs a real release or a real machine):

- the release jobs themselves: no tag has run them, so the chart push, the three signatures and the
  attached bundle are untested end to end, as is the bundle's size against the runner's disk;
- signature verification with the network off: the installer's call to `cosign verify-blob` with
  the shipped trusted root is tested against a stand-in, not against a real signature;
- a real offline install at either size, including whether k3s and K3D start with no registry
  reachable, and the wheelhouse serving a real first boot;
- the `arm64` bundle, and the full wheel set for the chart's pin on either architecture;
- images an operator starts later that no chart names (for example a database cluster made through
  the Postgres operator) are not in the bundle, and neither are Docker itself or OS packages k3s
  may need (an SELinux policy package on some distributions);
- `micro` (Compose) is not covered: the generator does not render the wheelhouse.

## Continuous Deployment Pipeline

### Two-Phase Install

Installation follows the two-phase model defined in `prd-managed-infrastructure.md`:

**Phase 1 (Deterministic, no LLM):** `axi infra` → `axi config`
- Platform detection, container runtime, K3D, keystore, credentials, Terraform, Helm
- Every decision deterministic; hardcoded remediation on failure

**Phase 2 (Agent-Assisted, LLM available):** `axi hygiene validate`
- TIDY validates all services against minimum criteria
- Troubleshoots failures conversationally
- Installs domain extensions and validates their elevated criteria
- Runs end-to-end smoke test

### CD Pipeline (Target)

```mermaid
graph TB
    TAG["Tag pushed<br/>v0.X.Y"] --> CI["CI Pipeline"]
    subgraph CI
        TEST["test + lint"]
        BUILD["build wheel<br/>+ publish"]
        IMG["docker build<br/>→ ghcr.io"]
        TEST --> BUILD
        TEST --> IMG
    end
    IMG --> DEV["Dev<br/>auto-deploy<br/>helm upgrade"]
    DEV --> MO1["TIDY<br/>validates dev"]
    MO1 -->|green| STG["Staging<br/>manual trigger"]
    STG --> MO2["TIDY<br/>validates staging"]
    MO2 -->|green| PROD["Production<br/>approval gate"]

    style TAG fill:#e3f2fd,color:#000000
    style CI fill:#fff3e0,color:#000000
    style TEST fill:#ffffff,color:#000000
    style BUILD fill:#ffffff,color:#000000
    style IMG fill:#ffffff,color:#000000
    style DEV fill:#c8e6c9,color:#000000
    style STG fill:#fff3e0,color:#000000
    style PROD fill:#ffcdd2,color:#000000
    style MO1 fill:#f3e5f5,color:#000000
    style MO2 fill:#f3e5f5,color:#000000
```

Each deployment environment gets TIDY validation before promotion to the next
stage. TIDY runs the same minimum criteria checks defined in the PRD plus an
end-to-end smoke test (`axi hygiene verify`).

### Database Migration Safety

Migrations MUST be backward-compatible:
1. Add columns as nullable first, backfill, then add NOT NULL
2. Never rename or drop columns in the same release that changes code
3. Run `alembic upgrade head` BEFORE deploying new app code
4. Test downgrade path in CI (already done for axiom)

### Secret Rotation During Deployment

When credentials change (API key rotation, DB password change):
1. Update secret in keystore (`axi vault set <key>`)
2. Keystore backend propagates to K8s Secret (or cloud SM triggers sync)
3. Affected pods detect the change and restart (via K8s Secret hash annotation
   in deployment spec, or CSI driver rotation)
4. TIDY validates service health post-rotation

## CLI Commands Summary

### Build & CI

| Command | What it does |
|---------|-------------|
| `make check` | Run all local gates (lint + test) — mirrors CI |
| `make test` | Unit tests with `pytest -n auto` |
| `make lint` | Ruff linter |
| `make build` | Build wheel + sdist |

### Infrastructure & Deployment

| Command | What it does | Phase |
|---------|-------------|-------|
| `axi config` | 7-phase setup wizard | 1 |
| `axi infra` | Platform detection + Terraform + Helm | 1 |
| `axi infra --plan` | Dry run (terraform plan + helm template) | 1 |
| `axi infra --destroy` | Tear down all managed resources | 1 |
| `axi infra --check` | Status only, no changes | 1 |
| `axi infra --json` | Machine-readable status output | 1 |

### Secrets & Services

| Command | What it does | Phase |
|---------|-------------|-------|
| `axi vault list` | Show stored credentials (names only) | 1 |
| `axi vault set <key>` | Rotate credential, propagate to pods | 1 |
| `axi llm status` | LLM runtime health, models, VRAM | 2 |
| `axi llm pull <model>` | Download model to managed runtime | 2 |
| `axi llm list` | Available + loaded models | 2 |
| `axi llm default <model>` | Set gateway default model | 2 |
| `axi status` | Unified health view of all services | 2 |

### Diagnostics & Validation

| Command | What it does | Phase |
|---------|-------------|-------|
| `axi doctor` / `axi dr` | LLM-powered diagnostics | 2 |
| `axi hygiene validate` | Full post-install validation | 2 |
| `axi hygiene verify` | End-to-end smoke test | 2 |
| `axi ext install <name>` | Install domain extension + run hooks | 2 |

## TODO List

### P0 — Required Before HPC Cluster Deployment

- [ ] **Implement `axiom.ask` module** — thin wrapper around `Gateway.complete()`;
  currently referenced in `setup/infra.py` but does not exist
- [ ] **Move cloud API key prompt** to beginning of `axi config` Phase 1 — solves
  chicken-and-egg for LLM troubleshooting
- [ ] **Wire domain extension install hooks** — `[extension.install]` manifest
  section with Terraform modules, Helm overlays, post-install validation
- [ ] **Wire domain extension Alembic infrastructure** — domain layers need
  `env.py` and `alembic.ini` if they own database tables
- [ ] **Create `ci-failure` label** on GitLab and GitHub for auto-issue creation
- [ ] **Implement `axi hygiene validate`** — TIDY post-install validation with
  minimum criteria checks from PRD

### P1 — Container Image Optimization

- [ ] **Create `axiom-base` Dockerfile** — system deps + locked Python deps
- [ ] **Add base image build job** to axiom CI — triggered on pyproject.toml change
- [ ] **Push base image to ghcr.io** — `ghcr.io/b-tree-labs/axiom-os-base:py3.12`
- [ ] **Update app Dockerfile** to `FROM axiom-base` instead of `python:3.12-slim`
- [ ] **Update CI templates** to use base image for test/build jobs
- [ ] **Generate `requirements.lock`** with `pip-compile --generate-hashes`
  for deterministic, hash-verified builds
- [ ] **Add `pip-audit`** to CI — fail on critical/high CVEs (ADR-017)
- [ ] **Generate SBOM** (CycloneDX) on release builds, attach to GitHub Release
- [ ] **Separate build/publish credentials** — build jobs read-only, publish
  jobs write-only and tag-gated

### P2 — Continuous Deployment Pipeline

- [ ] **Add `docker build + push` job** to axiom CI on tag push
- [ ] **Add `helm upgrade` job** for auto-deploy to dev environment
- [ ] **Define deployment environments** in Terraform: local, dev, staging, prod
- [ ] **Add TIDY validation** post-deploy (smoke test + criteria check)
- [ ] **Document rollback procedure** — `helm rollback` + `alembic downgrade`
- [ ] **Implement `axi infra --plan`** and `axi infra --destroy`
- [ ] **Cross-repo `repository_dispatch`** — Axiom release triggers dependency
  PR in consumer repos (ADR-017, Stage 2)

### P3 — Shared Service Lifecycle

- [ ] **Keystore implementation** — `axiom.infra.keystore` module; K8s Secrets
  backend for local, CSI driver integration for cloud
- [ ] **Secret rotation flow** — update keystore → propagate to pods → validate
- [ ] **Auth system decision** — Keycloak vs Auth0 vs internal (ADR needed)
- [ ] **Observability stack** — metrics backend (Prometheus? CloudWatch?),
  wire axiom log sinks
- [ ] **LLM runtime Terraform module** — Ollama pod provisioning in Helm chart
- [ ] **RAG pack server** — SeaweedFS Helm subchart or cloud S3
- [ ] **GPU scheduling** — resource limits and priority classes for multi-GPU

### P4 — Documentation

- [ ] **axiom CONTRIBUTING.md** — contribution guidelines for the framework
- [ ] **Extension developer guide** — how to add DB models, migrations,
  LLM calls, log sinks, and install hooks from a new extension
- [ ] **Operator runbook** — PostgreSQL backup/restore, LLM model swap,
  secret rotation, S3 lifecycle, rollback procedures

### P5 — Future Extensibility

- [ ] **Extension DB migration discovery** — pattern for multiple extensions each
  owning their own Alembic migration chain
- [ ] **Multi-tenant database support** — schema-per-tenant or database-per-tenant
- [ ] **Extension health checks** — register health endpoints that roll up into
  pod `/status`
- [ ] **Hot-reload for LLM provider config** — swap providers without pod restart

## Related Documents

- `spec-managed-infrastructure.md` — Technical spec for provisioning, discovery, and validation
- `prd-managed-infrastructure.md` — Product requirements for all managed services
- `spec-model-routing.md` — Gateway routing architecture
- `spec-agent-architecture.md` — Agent patterns, tool execution, approval gates
- `adr-015-shared-service-boundaries.md` — Ownership model, IaC layering, database isolation
- `prd-agents.md` — Agent design principles, RACI framework, safety guardrails
- `prd-connections.md` — Connection management framework
- `adr-017-release-pipeline-supply-chain.md` — Release pipeline, dependency propagation, supply chain integrity
_Copyright (c) 2026 The University of Texas at Austin and B-Tree Labs. Apache-2.0 licensed._
