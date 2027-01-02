# rivet-land

One composite action that runs RIVET, the pull-request lander, in any repo.
It replaces the per-repo copies of `rivet-lander.yml`. It is an action and not
a reusable workflow because `.github/workflows/` is not part of the public
mirror and `actions/` is.

## What it does, per event

| Event | Behaviour |
| --- | --- |
| `pull_request` | Only when the caller listens for it, which it need not when `workflow_run` is on: it adds a row and a billed job to every push. Reads that one pull request and runs the hold check. Fork pull requests are skipped (the token is read-only). |
| `schedule`, `workflow_dispatch`, `workflow_run` | Reads the open set, lands what the config allows, and opens or updates one issue, `RIVET: needs <owner>`. |
| `issue_comment`, `pull_request_review` | `/rivet merge`, `/rivet option <X>`, `/rivet hold <reason>`, `/rivet rerun`, `/rivet close`, `/rivet exempt <reason>`. Only the owners' commands are honoured, from any listed owner. |

## Where a pull request's state is

In one place: its neutral `RIVET` check, whose title says what it waits for. RIVET comments only when
somebody has to decide something, in one comment that it edits. When that is settled, or the
comment asks for nothing, the next pass removes it. Nobody else's comment is ever touched.

## Idle exit: nothing to do costs almost nothing

The first step, `rivet_idle.sh`, runs before Python, the install, the cache and
the App token. On `schedule`, `workflow_dispatch` and `workflow_run` it counts the
repository's open pull requests (drafts included, since RIVET reports on drafts)
and open `RIVET: needs` issues, both with the `github-token` input. It sets the
output `idle=true`, skips every later step, and writes one line to the job summary
(`RIVET lander: no open pull requests; nothing to evaluate.`) only when both
reads succeed and both counts are exactly zero.

- Any doubt runs the full path exactly as before: the call fails, GitHub rate
  limits, the answer is not a plain count, `gh` is missing, or the step itself
  crashes (`continue-on-error`).
- An open `RIVET: needs` issue is never idle, because the full run is what
  closes it once nothing is waiting. (The search matches the default title
  prefix; a custom `[reminders] issue_title` that does not start with
  `RIVET: needs` is not seen by this check, and its issue is closed on the next
  run that finds a pull request.)
- `pull_request`, `pull_request_review` and `issue_comment` events never go
  idle and never make the extra calls: they are about one pull request.
- What a zero-pull-request run did before, and now defers to the next full run:
  create the two RIVET labels if missing, remove a leaked `rivet:claimed` label
  from closed pull requests, and validate the config (`verify_config.py`). None
  of these affects a pull request: a pull request event runs the config check
  and the labels before anything is evaluated.
- The kill switch and release lock inputs are untouched. They reach the lander
  step whenever it runs.

When the full path runs, pip's wheel cache is restored and saved under an exact
key that names the pin and the ISO week (see "When the caches are busted").
The install step skips pip when that pin is already importable.

## Wake only when a landing is possible

A `workflow_run` completion of a short check used to start a full evaluation
even while slower counted checks were still pending. After the idle check,
`rivet_wake.py` reads the open pull requests' counted checks (`land-checks`
and the base's required checks). It sets `proceed=false` and skips Python,
the install and the lander when:

- the kill switch is on (landing cannot happen; the schedule still reports);
- every open pull request is a draft or held;
- every landable pull request still has a counted check pending;
- or waits on the owner: RIVET already judged this head, and no comment, label, review,
  push or check came after. The schedule still looks at it again;
- or is green while main's own counted checks run: the queue lands nothing until they
  finish, and their end always starts a full pass. Not with the queue off.

Failure, cancellation, a completion on the default branch, a green landable
pull request, and any doubt all run the full path. Combined check jobs work
here the same way they work in the queue: name the one combined job in
`land-checks`.

## Skip when nothing changed

After the idle check, one GraphQL read (`rivet_state.sh`) takes the open pull requests
(head, draft, review decision, mergeability, merge state, labels, check rollup, auto-merge,
`updatedAt`) and the open `RIVET: needs` issue. They are hashed together with the kill switch,
release lock, `act`, owner, pinned `axiom-version`, the SHA-256 of the repo's config file, the
SHA-256 of this action's own files plus `github.action_ref`, and a time bucket
`floor(now / unchanged-max-age-hours)`. `actions/cache/restore` with `lookup-only: true` asks
whether `rivet-seen-<hash>` exists, and downloads nothing. A hit skips every later step and
the job summary says nothing changed. Only `schedule` and `workflow_run` look up;
`workflow_dispatch` always evaluates in full; `pull_request`, review and comment events are
never skipped and never save.

- **Save only after a full, normal finish.** The key read before the run and the key of the
  state the run left (RIVET's own comments change `updatedAt`) are saved only when the lander
  step succeeded. A run that errors midway records nothing, so a failed first run after a bust
  can never leave a "seen" entry behind. A hit never saves.
- **`workflow_run` cannot write the Actions cache.** GitHub gives that event a read-only
  cache (`cache write denied: token has no writable scopes`). Lookup still works, so a key
  saved by a scheduled run can hit; a key that only a `workflow_run` evaluated cannot be
  saved to the cache. The same key is therefore also written as a neutral check named
  `RIVET seen` on the default-branch head, which `workflow_run` is allowed to write. A hit
  in either store skips the heavy path. The check never counts as a land check.
- **Fail open.** A query error, odd output, more than 100 open pull requests, a missing hash
  tool or a cache error leaves the key empty or misses, and the full path runs.
- **Scope.** Caches belong to the repository that runs the workflow and to the branch (ref).
  The scheduled and `workflow_run` runs use the default branch, which pull request runs can
  read but do not write here. One repository never sees another's keys.
- `skip-unchanged: "false"` turns the skip off. `unchanged-max-age-hours` (default `6`) is the
  time window: a full evaluation happens at least this often even when nothing changed, so
  clock rules (reminders, stale sweep, claim expiry) still run. Six matches the lander's own
  `window_hours` of 6, and with the cron every 3 hours (`17 */3 * * *`) as the backstop a time
  rule waits at most 6 hours. The window value and the bucket `floor(now / window)` are both in
  the key, so changing the setting busts every entry. Keep the window above the cron interval:
  at the same interval every run falls in a new bucket and no scheduled run skips.

  Why 6, from a replay of 7 days of real runs in three repositories that call this action (change events: PR open/close, reviews, human
  comments, labels, PR workflow starts and ends, main commits; skipped when none since the last
  full run and the same bucket):

  | Repo | Hourly cron, 3 h window | Hourly cron, 6 h window | Cron every 3 h, 3 h window | Cron every 3 h, 6 h window |
  | --- | --- | --- | --- | --- |
  | Repo A | 61 of 132 (46%) | 74 (56%) | 0 of 49 (0%) | 9 (18%) |
  | Repo B | 72 of 139 (52%) | 90 (65%) | 0 of 50 (0%) | 15 (30%) |
  | Repo C | 69 of 133 (52%) | 86 (65%) | 0 of 44 (0%) | 16 (36%) |

  Limits: change events are counted generously but some real changes (external statuses) are
  not observable, which would lower the skip share; one week, three repos.

### When the caches are busted

| Cache | Key | Busted by |
| --- | --- | --- |
| pip wheels | `rivet-pip-<os>-py<python>-axiom<axiom-version>-<ISO week>` | a new pin (immutable per version) or a new ISO week, so a fixed dependency is picked up within 7 days and a bad entry cannot outlive a week. Exact key only: no `restore-keys`, which would mix versions. It stores downloaded wheels only. |
| unchanged gate | `rivet-seen-<sha256>` | any change to the pull request snapshot, needs issue, kill switch, release lock, `act`, owner, pin, config content, this action's files or ref, or the time bucket. |

Manual bust, one command for everything RIVET cached:

```
gh cache list --key rivet-          # see the entries
gh cache delete --all --succeed-on-no-caches   # careful: every cache in the repo
gh cache list --key rivet- --json id --jq '.[].id' | xargs -n1 gh cache delete
```

The last line deletes only RIVET's entries. To skip both caches for one run without
deleting anything, dispatch the workflow with `force-full: true` (the caller example has the
input). GitHub evicts an entry unused for 7 days, and the oldest first when a repository passes
10 GB; these entries are a few bytes and self-expiring. Never rely on one existing: every miss
is a full run, which is always safe.

Tier 0, before a pull request is treated as failing: a required check whose
latest conclusion is `CANCELLED` is re-run once per head SHA
(`gh run rerun <id> --failed`). Checks named in `[reminders] rerun_check_names`
are re-run once per pull request, as before, unless the check or one of its
failed steps is a deterministic static, lint, format, type, secret or ratchet
failure (for example `Static route guards`, `ruff`, `pre-commit`). Those cannot
pass on rerun, so RIVET surfaces them at once. A cancelled or timed-out check
is still retried once. Set `rerun_cancelled = false` in the config to turn the
cancelled path off.

When a later sweep finds that a check-failure needs comment is stale because
the checks are green, RIVET updates that comment: it clears the escalation if
nothing else needs the owner, or rewrites it with the real remaining hold
(protected path, requested reviewer, security hold). The `rivet:waiting` label
comes off when the owner is no longer waiting on the failure.

A pull request lands only when it is green, not a draft, touches no protected
path, has no `do-not-merge` label, and has no pending or changes-requested
human review. A person who turned auto-merge off holds it too. The landing
queue below adds what the repository can take right now.

## Approving a protected pull request

A pull request that touches a `[human_paths]` category is held until its owner decides.
The decision is recorded on the pull request, and then RIVET lands it after CI like any
other pull request: main green first, in a batch. It has two forms:

- the label `approved-by-owner`. It counts only when the latest time it was added was by
  an `owner` or a `[raci] approvers` login, read from the events API. Added by anyone
  else, it is refused and the hold names who added it;
- a comment from one of them that starts `Approved:` or `/rivet approve` and gives a
  reason.

A commit after the approval makes it stale, except one that only merges the base branch
in, so it has to be approved again. Without an approval the hold stays, and its reason says
exactly how to approve. `/rivet merge` still merges at once, outside the queue.

### An approval given in chat

With `[chat_approval] mode = "live"`, an owner's yes in a chat session on their own machine
counts too. Their local RIVET checks it against the session transcript and posts a comment
titled **Approval relayed from chat**, which is never read as one the owner typed. It counts
only from an approver's account, unedited, before it expires, while every changed file is
inside its scope and the commit it names is still on the branch. A release, a tag, a deploy,
secrets, permissions, or deleting data must be named in it. It does not replace a review the
branch's own rules require. When it does not count, the hold says why.

GitHub cannot see the chat: a relay is as strong as the account that posted it, and with
`[chat_approval.keys]` set, the key that signed it. The mode is off unless set.

### Reminders

A hold mentions the owner in a new comment once (`[reminders] max_reminders`, default 1), with
the way out. After that it stays on the "needs" issue, and a different hold is told again.

When CI is green and the only block is a human review (`waiting on`, `human_route`,
or changes requested), the needs-a-decision comment offers **Approve and merge**
(`/rivet merge`) first, plus hold and request changes. It does not recommend
rerunning CI. A cancelled check is not listed as failing. An API key limit
(`403 Key limit exceeded` and similar quota errors) is one org-level hold:
raise the key limit; do not rerun each pull request.

### Dependabot patch bumps (R9)

`[dependabot] land_patch_lockfile = true` in the lander config lets RIVET land one kind
of Dependabot pull request without a person: a patch bump that touches only lockfiles.
It is off unless a repository sets it. All of these must hold, or the dependency hold
stays and its reason names the rule that was missed:

- the author is Dependabot, the branch is a `dependabot/` branch, and every commit on
  it is Dependabot's (a commit a person pushes holds it);
- Dependabot's commit metadata says `update-type: version-update:semver-patch` for every
  dependency. In a grouped pull request one minor or major bump holds the whole group,
  and missing metadata holds it. The title is not read;
- every changed file is a lockfile (`uv.lock`, `poetry.lock`, `package-lock.json`,
  `pnpm-lock.yaml`, `yarn.lock`, `Cargo.lock`, `go.sum`, `Gemfile.lock` and similar).
  A manifest (`pyproject.toml`, `package.json`, `requirements*.txt`), a Dockerfile or a
  workflow keeps the hold;
- every required check is green. A red one is never handed to the fixer.

The kill switch, `land = false`, a hold label and a draft stop it like any other landing.
Each decision is in the decision ledger: `dependabot-patch-lockfile` for a landing, and
`dependabot-not-patch`, `dependabot-not-lockfile-only`, `dependabot-not-dependabot`,
`dependabot-foreign-commit`, `dependabot-metadata-missing`,
`dependabot-update-type-unknown` or `dependabot-protected-path` for a hold. Dependabot
widens a direct dependency's range in the manifest even for a patch, so in practice it is
mostly indirect (transitive) bumps, or an ecosystem set to `versioning-strategy:
lockfile-only` in `dependabot.yml`, that qualify. With `human_paths_mode = "replace"`,
dependency files are protected only if `[human_paths]` lists them.

A fixer outage (for example the model key's monthly limit) is not a hold. The pull request
reads `red: <checks>; auto-fix unavailable (<cause>)`, waits for its author, is not
listed for the owner, and nothing else stops landing.

## The landing queue

`scripts/rivet_queue.py` is the last word before every merge the lander makes
(`rerun`, which the lander reads just before merging, and `land` are wrapped).
It is read once per pass and again, fresh, just before each merge.

| Rule | Behaviour |
| --- | --- |
| Only into the default branch | A pull request whose base is another branch never lands. Its parent open: it waits and names the parent. Its parent merged: RIVET retargets it to the parent's base and updates it through the update-branch API, so fresh CI decides. Its parent closed unmerged, or no pull request lands its base: held, with the reason. GitHub only retargets children itself when the parent's branch is deleted. |
| The bottom of a stack | GitHub refuses the ordinary merge (`gh pr merge`) for a pull request another one is based on, saying it is part of a stack. RIVET then merges it through the asynchronous merge (`PUT .../merge-async`), pinned to the head that passed CI, and waits for the result. Only when its base is the default branch: that API also merges every pull request below the one named. `/rivet merge` does the same. |
| Proof | After each merge, the merge commit is checked to be on the default branch (`compare`). One that is not is a `::error::` and leads the needs issue. |
| Main green first | Main's counted checks running, or not started on a head younger than 5 minutes: nothing lands, and each ready pull request says so. Red: landing pauses, and the needs issue names the failing checks and the first red commit and its pull request. A pull request labelled `fixes-main` may land alone while main is red; `/rivet merge` still works. Main unreadable, or no counted check on main: lands as before. |
| Batches | At most `batch-size` (default 4) land in one pass, oldest first, back to back. The next batch waits for main's run on the new head. |
| Which checks count | The base's required checks and `land-checks`. `ignore-checks` and RIVET's own never count. A counted check failing or running keeps a pull request out. |
| Retry once | A counted check that was cancelled, timed out or failed to start, or whose name is in `rerun_check_names`, is rerun once (run attempt 1) before it is called red, on a pull request and on main. Required checks on a pull request stay with tier 0. |
| Infrastructure | A failed job whose log names no failing test and ends in a refused registry login, a registry rate limit, a lost runner or a network error is not the pull request's failure. One pull request: rerun once. Several: one is rerun as a probe and the rest wait. If it fails the same way again, one `rivet:incident` issue says what to check and nothing is rerun until the check passes on some pull request or main; then the waiting ones are. |
| One cause, many red | The same test failing on two or more open pull requests that share no changed file, none of which changes that test, opens one `rivet:incident` issue: the tests, the packages that changed since main last passed the check, and an open pull request that looks like the fix. Each reads `blocked by #<issue>`. When main passes the check again, each branch is updated once. The issue closes itself. `[queue] shared_failures = false` turns this row, the one above and the one below off. |
| Broken pipeline | A check that stops with the same last lines on three or more open pull requests that share no changed file, and has passed on none of them or main since, opens one `rivet:incident` issue for that check, required or not. A required one holds each pull request as `blocked by #<issue>`; any other holds nothing. The issue closes itself once the check passes. |
| Superseded runs | A cancelled check whose workflow has a newer run on the same commit is not a failure: the newer run decides. |
| Branches behind | A ready, green, unheld pull request behind the default branch with a base older than `update-behind-hours` (default 24) is updated (a merge commit pinned to its head, never a push), at most 3 a pass. Forks, drafts, conflicted and red ones are left alone. A `BEHIND` one (strict protection) stays with the lander. |
| Review findings | A review from someone who can write to the repository, whose verdict line says to fix or block (`Verdict: fix before merge`), holds the landing even when it was posted as a plain comment. Nobody has to dismiss it: it clears when the code the review names has changed since, when that person's newer review passes, or when anyone who can write posts a newer passing review that links the finding (for a review that was wrong, or only wanted a test). Merging or rebasing onto the base clears nothing. `[queue] review_findings = false` turns this off. |
| Drafts in conflict | A draft that conflicts with the default branch is refreshed when the conflict is mechanical: a clean merge (update-branch API), or only `CHANGELOG.md` (both sides kept) and `[queue] generated_paths` (the default branch's copy), merged and pushed without force. It stays a draft. Anything else gets one line on its RIVET check: `conflicts with main since <date>: <files>`. After ready pull requests, within `update_per_pass`, once per head in 6 hours; needs `update_branch`. Held drafts are left alone and a fork is only told. |
| Migration collisions | A pull request that adds a migration is held when its revision is already on the default branch or is added by a pull request ahead of it, or its parent is not the chain's current head; the reason names the rename. Ahead means lower-numbered, ready, unheld and itself clean, so drafts hold nobody. Scripts are parsed, never run. A read that fails says "could not be checked" and waits. After one lands, others in the same chain wait for the next pass. Chains are `migrations/versions` and `alembic/versions` folders, or `[queue] migration_dirs` (globs); a repository with neither costs no call. |
| Findings repaired | Off unless `[fixer] review_findings = true`, with `fix_provider = "llm"`, `[fixer] enabled = true` and `repair` in `raci.auto_allowed`. The tier-1 fixer then repairs what a blocking review found, on the usual side branch, within `max_attempts`. The review's text is only data to it: it gets no command to run and cannot write a protected file. A finding it judges wrong or too large gets one reply saying why. It approves nothing: the repair must pass the checks and the finding clears by the rules in the row above. After `max_attempts` one comment hands it to a person with what was tried. |
| Urgent first | A pull request labelled `urgent`, `hotfix`, `release` or the fix-main label is tested next, and the others fill the rest of its run. `hotfix` and the fix-main label are tested alone, unless the Actions budget is short. A batch still being tested is stopped for it; one that already passed lands first. If its run fails, RIVET checks the urgent ones first. It still needs every check. |
| Holds | Drafts and `hold-labels` (default `do-not-merge`, `hold`, `on-hold`, `on hold`, `hold: owner review`) never land, re-read just before the merge. |
| A reason everywhere | Every open pull request RIVET is not landing gets the reason as its RIVET check summary (posted only when it changes) and a row in the job summary. A queue wait, or a merge GitHub refused while a check was still running, is not listed for the owner. |

`act: "false"` and the kill switch make the queue read-only: it reruns,
retargets and updates nothing. If the queue cannot be prepared, nothing lands in
that pass. `batch-size: "0"` turns the queue off. The same keys can live in the
config as `[queue]` (`land_checks`, `ignore_checks`, `batch_size`, `hold_labels`,
`update_behind_hours`, `update_per_pass`, `fix_main_label`, `migration_dirs`, `generated_paths`); a non-empty input wins.

### Three dials: velocity, quality, cost

Instead of tuning each setting, say how much each of the three matters, `low`, `normal` or `high`:

```toml
[dials]
velocity = "normal"   # how soon a ready pull request lands
quality = "normal"    # how much is tested again
cost = "high"         # how hard RIVET works to spend less CI
```

| Dial | What it moves (`scripts/rivet_dials.py`) |
| --- | --- |
| velocity, cost | `batch_fill`, `batch_fill_minutes`: a batch of fewer than this many waits, at most so long, while other ready pull requests finish their checks. A run costs the same for one as for eight. Nobody else on the way, an urgent one, or a full batch: no wait. |
| cost | `budget_warn_pct`: from which share of the month's CI budget landing slows down. |
| quality | `land_unrelated`, and `full_suite_hours`, which a test workflow can read (`python3 rivet_dials.py <config>`) to decide how often the whole suite runs. |

They pull against each other, and the job summary says what the three words came to. Any of these
named in `[queue]` wins. Without `[dials]` nothing changes.

### Slowing down before the CI budget runs out

A repository can keep one open issue labelled `ci-budget`, written by a daily workflow, that
says how much of the month's Actions budget is used (`scripts/rivet_budget.py` names the two
lines it reads). RIVET then lands more slowly instead of running out:

| State | When | What changes |
| --- | --- | --- |
| warn | past 80% and on course to pass 100% this month | A landing starts for three ready pull requests, or for one that has waited 12 hours. Branches that are only behind are not updated. |
| stop | past 97% | Only pull requests labelled `urgent`, `hotfix`, `release` or the fix-main label land. |

A batch already being tested is seen through: what passes lands, and a bad one is found. Without the issue, or with one older than 36
hours or from another month, nothing changes. `[queue]` keys: `save_budget = false` turns it
off; `budget_warn_pct`, `budget_stop_pct`, `budget_batch_min`, `budget_max_wait_hours` and
`urgent_labels` change it. `budget_exempt_labels` (none by default) names labels that land at
stop too but never jump the queue, such as one for work that lowers the bill. It cannot stop the checks a push starts, only what RIVET starts.

### When the repository's own machines are down

Set `[queue] own_runner_label` to the label of your own runners. Heavy jobs stay on them: while they
are in trouble, ordinary work waits for them. An urgent pull request does not. When a job has waited
`own_runner_down_minutes` (20) and no job started on any of them in that time, RIVET lets the urgent
branch, and a batch of urgent ones only, run on GitHub's machines. It ends the exception when
one of the machines works again (`scripts/rivet_own_machines.py`).

RIVET keeps the allowed branches in the repository variable `CI_HOSTED_REFS`, so its GitHub App needs
the repository permission "Variables: write". A job that can use your machines reads it like this:

```yaml
runs-on: ${{ !contains(vars.CI_HOSTED_REFS, format('|{0}|', github.head_ref || github.ref_name)) && fromJSON('["self-hosted","my-label"]') || 'ubuntu-24.04' }}
```

### Testing a batch before it lands

With `batch-test-checks` set, main is no longer where a bad combination is found.
RIVET merges the ready pull requests, oldest first, onto main's head on one
`rivet-queue/<numbers>-<id>` branch and waits for the named checks there
(`scripts/rivet_batch.py`).

| Result | What happens |
| --- | --- |
| Green | The members land in the same order, each pinned to its tested head, and only while main is still the commit they were tested on, or moved from it only in unrelated files (below). The next batch starts in the same pass, or after main's own run when main had moved. |
| Red, a test is named | If the failing tests point at some members (the test's own file changed there, or the file it is named for), or only one changes the paths `batch_alone_paths` names for the failed check, the others are tested next and land together when they pass; one left over is at fault without a run of its own. Otherwise, or when that guess was wrong, half of those that change such paths is tested next, with everybody who does not, and the rest is searched when it lands: eight pull requests take at most three more runs. The one at fault gets a failed `RIVET batch test` check naming the tests and is held until it has a new head. |
| Red, no test is named | Failed jobs run again once. A step that fails twice by itself (a compile, a build) is then searched for like a test. A lost runner, the network or a budget is not: nobody is blamed, the needs issue says so, and one pull request lands as it would without the batch test. |
| The checks never start | Given up after 15 minutes (`[queue] batch_start_minutes`), as above. |
| A member changed (a new head, closed, held) | It leaves the batch. The result still counts for the others when the files it was tested with are unrelated to theirs (below); if that run fails, nobody is blamed and they are tested again. Otherwise the batch is thrown away and a new one is built. |
| Main moved | Unrelated files only: the batch is kept (below). Otherwise it is thrown away, the log names the file or rule, and a new batch is built. |

A run that skipped every job does not count as a pass when it replaced a run that had
started (a push and "ready for review" seconds apart do this): RIVET runs the replaced
one again and waits for it. When no required check ran at all since "ready for review",
RIVET brings the branch up to date with the default branch, which starts them all. When they
passed only while it was a draft, and the workflow does not listen for `ready_for_review`, RIVET
closes and reopens the pull request once, which starts them.

One ready pull request alone lands as before, unless it changes a path in
`batch-alone-paths`: then it is a batch of one. That is how a slow check can run
once per batch instead of on every push: trigger it on `rivet-queue/**`, name it in
`batch-test-checks`, and list its paths here. On a batch that does not touch its
paths it must still report (a skipped job is enough), or RIVET waits for it. A pull request that conflicts with
one ahead of it waits for the next batch. RIVET deletes only `rivet-queue/`
branches whose last commit carries its own record.

#### When main moved, but not near the change

`scripts/rivet_unrelated.py` holds one rule, used in two places:

- **A tested batch is kept** when main moved only in files unrelated to every member. It is
  judged, and lands, only after main's own checks passed on the new head. It is given up after
  120 minutes or 50 commits (`[queue] unrelated_max_minutes`, `unrelated_max_commits`).
- **A pull request lands without a batch** when its required checks and all the
  `batch-test-checks` really ran and passed on its head, and main moved only in unrelated
  files since the merge base (same limit on commits). What landed earlier in the pass is part
  of that movement, so those that land together are unrelated to each other. It must also be
  unrelated to a batch under test. A check that was skipped, is missing, skipped half of its
  steps or more (it found nothing to do), or is not a GitHub Actions job does not count: that
  pull request goes into a batch.

Two sets of files are unrelated when all of these hold. Any doubt means related.

1. No file in common, old names of moved files included.
2. Neither side touches a shared path: migrations, dependency manifests, lockfiles, workflows,
   test setup, security and pricing (the package's own list, also when `human_paths_mode` is
   `replace`), the config's `[human_paths]`, and `batch-alone-paths`.
3. They are in different parts of the repository. A part is a top directory, or one below
   `services/`, `apps/` or `actions/`. Tests, `libs/`, `packages/`, `shared/`, `common/`, dot
   directories and files at the top belong to every part. `docs/` and a top `.md` file belong
   to none.
4. Both lists were read whole: under 100 files for a pull request, under 300 for main.

`[queue] land_unrelated` picks how strict this is:

| Value | Meaning |
| --- | --- |
| `"parts"` (default) | All of the above. |
| `"files"` | Point 3 is dropped, and `batch-alone-paths` are no longer shared paths. Points 1, 2 and 4, the limits and "main's own checks first" stay. |
| `false` | Off: any move of main throws a batch away, and nothing skips the batch. |

With `"files"`, landing without a batch works from what was really tested:

- **Which checks must have run.** Only the batch checks that `batch-alone-paths` asks for. Start
  a line with a name from `batch-test-checks` to say which check its paths need:
  `Unit tests: ^services/api/`. A line with no name, or a name that is not in the list, needs
  every batch check, and so does an empty list. A pull request that touches none of the lines
  needs none: there a skipped or early-ended check is fine, as long as the required checks are
  green. A check that runs only on a batch never ran on the pull request, so its paths always
  go through one.
- **What main did since.** Counted from five minutes before the first `pull_request` run on
  the head, not from the merge base, because those runs test the head merged with main. Where
  main was then comes from GitHub's list of moves (`activity`). The check must come from one of
  those runs. Anything unread means the batch.

If the installed `axiom-os-lm` lacks the protected lists, everything counts as related, so
RIVET batches as before.

What is left: the exact mix of files was never tested. With `"files"` that includes two changes
to the same package in different files: one renames a function, the other starts to call it. One service can also call another whose
answer changed, a library can live in a directory the rule does not know, and a test can read
a document. Add such a path to `[human_paths]` or `batch-alone-paths`. Main's own run on the
landed commit catches the rest (its tree is new, so the tree check below does not skip it),
and an auto-revert, where there is one, takes it out. A repository whose main runs no checks
should turn this off: `[queue] land_unrelated = false`.

"Main green first" still holds: up to `batch-size` land back to back and share one run of
main, and one that turns green after that waits for the run to end.

The caller needs three things:

1. `app-id`: a branch pushed with the Actions token starts no workflow.
2. The workflow that reports the checks runs on `push` to `main` **and**
   `rivet-queue/**`, with no path filter (a filtered-out batch would never start).
3. That workflow is in the caller's `workflow_run` list, so its end wakes RIVET.

A landed batch leaves main on exactly the tree that was tested, unless main had moved. To save main's
own run, look for a successful `push` run of the same workflow whose
`head_commit.tree_id` equals the pushed one and skip the suite when there is one.

### Landing within minutes

The schedule is a backstop. For a pull request to land within minutes of going
green, the caller lists the workflow that reports the counted checks under
`workflow_run` (see the caller example). Prefer **one combined check workflow**
(`workflows: ["CI"]`): one completion starts one pass. Listing every short lint
workflow starts a billed runner each time one of them finishes. The wake check
then skips the heavy path while counted checks are still pending, and the
concurrency group folds a burst into one landing run. Main's head and check
state are in the unchanged-skip key, so main turning green always starts a full
pass.

Two things in the example caller cost nothing and matter: the cron is
`17 */3 * * *` with `unchanged-max-age-hours: "6"` (the schedule is a backstop; `pull_request` events already
evaluate each push, and a run that finds open pull requests takes minutes), and
the job has an `if:` that skips an `issue_comment` or `pull_request_review`
event that is neither a `/rivet` command nor an approval, and a `workflow_run`
whose conclusion is `skipped`, so no runner starts and no minute is billed.

An owner's `Approved: <reason>` comment or approving review starts a landing pass
at once, by dispatching the caller's own workflow (it needs `workflow_dispatch`
and `actions: write`). Without them the approval counts on the next pass.

Landing events share the concurrency group `rivet-land`. Do not put
`github.event_name` in that group: it splits `workflow_run` from the schedule
and starts extra runners.

### After a landing: deploy only when something reached main

A deploy listener on `workflow_run` of the lander used to start on every
successful lander run, including passes that merged nothing (each billed
GitHub's one-minute minimum). Prefer `on: push` to `main` when the caller
passes the RIVET App credentials: an App merge is a push other workflows can
see. If merges still use `GITHUB_TOKEN`, copy `deploy-after-land.example.yml`
and stop unless the `rivet-landed` artifact has `count > 0`. The action also
sets outputs `landed` and `landed-count`.

## Before a new version reaches you

The floating tag moves only after a rehearsal: the new lander runs a full landing pass on
live pull requests with a token that can only read, and every write is answered locally. If
that pass does not finish, the tag stays on the version you have.

## Adopt

1. Copy `release-lander.example.toml` to `.axiom/release-lander.toml` in your
   repo. Set `self_landers`, `[raci] approvers`, `[human_paths]`, and
   `rerun_check_names`.
2. Copy `caller-example.yml` to `.github/workflows/rivet-lander.yml`. Set
   `owner` and the tag.
3. Set the repository's GitHub settings, with a login that has admin rights on it:

   ```
   axi release github-settings --repo octo/widgets --act
   ```

   Leave out `--act` to see the plan first. See "GitHub settings" below.
4. Optional: set `RELEASE_FIX_WEBHOOK_URL` and `RELEASE_FIX_WEBHOOK_KEY` as
   `env` on the calling step to enable the fixer handoff. Unset, green pull
   requests still land.

The caller must check the repo out first: the config is read from the working
tree. Grant the permissions shown in the example; each is used (`checks: write`
for the neutral check, `actions: write` for reruns).

### GitHub settings

`--act` changes only the repository's own merge settings. Each change is logged with its old
and new value, and the command prints the line that puts them back. A node that runs the daily
`repo-align` check keeps them right.

| Setting | Value | Why |
| --- | --- | --- |
| Merge methods | merge commit and squash on, rebase off | The lander merges with a merge commit and `/rivet merge` squashes. A method RIVET or a workflow uses is never switched off. |
| Squash title and message | the pull request's | A squashed commit reads like its pull request. |
| Delete branch on merge | on | Left alone when `delete_head_on_land = false`, or when a long-lived branch (`release/1.x`, `develop`) that pull requests come from is not protected from deletion. |
| Allow update branch | on | A branch that is behind can be updated with one click. |
| Auto-merge | on only if RIVET or a workflow uses it | Otherwise left alone. |

Branch protection, rulesets and reviews are never changed. The command says what is wrong with
them: a required check no workflow makes, the same rule in two places, no required checks, a
review RIVET cannot pass, "must be up to date" switched on, another tool that merges.

To keep another value, or to stay out of it, in `.axiom/release-lander.toml`:

```toml
[github_settings]
allow_update_branch = "leave"     # leave this one alone
delete_branch_on_merge = false    # or ask for another value
# enabled = false                 # change nothing and report nothing
```

Deleting merged branches is safe for stacked pull requests: GitHub moves them onto the merged
pull request's base. That starts no workflow, so RIVET brings such a branch up to date once when
a required check never ran on it. `rivet-fix/`, `rivet-queue/` and `rivet-charts` are never the
head of a pull request, so the setting does not touch them.

## Inputs

| Input | Default | Meaning |
| --- | --- | --- |
| `owner` | required | GitHub login, or a comma-separated list of logins (trimmed, deduplicated, matched case-insensitively), who are all assigned the "needs" issue and whose `/rivet` commands count; a reply from any of them counts. The issue title names the first login only (`RIVET: needs <first>`), so keep the existing owner first and the open issue is still found. Overrides `[reminders] assignee`, which takes the same list. |
| `act` | `"true"` | `true` lands per the config's `[raci] auto_allowed`. `false` reports only: nothing is merged. |
| `axiom-version` | `0.70.70` | Pinned `axiom-os-lm` release from PyPI. Bump it deliberately. |
| `config` | `.axiom/release-lander.toml` | Config path. Keys: `rerun_check_names`, `rerun_cancelled`, `check_name`, `issue_title`, `sticky_marker`, `waiting_label`, the remind hours, `urgent_*`. |
| `github-token` | `github.token` | Token for `gh`. Merges made with the default token do not start other workflows; pass a PAT if you need that. |
| `python-version` | `3.11` | Python for the scripts. |
| `land-checks`, `ignore-checks` | empty | The real code checks, and checks that never count, one pattern per line. A combined CI job is one name here (for example `PR checks`). See "The landing queue". |
| `batch-size`, `hold-labels`, `update-behind-hours` | empty (4, the hold list, 24) | Queue limits; empty takes `[queue]` in the config, then the default. `batch-size: "0"` turns the queue off. |
| `batch-test-checks` | empty (off) | Checks that judge a batch on a `rivet-queue/` branch before it lands. See "Testing a batch before it lands". |
| `batch-alone-paths` | empty | Paths that make one pull request alone a batch of one. |
| `skip-unchanged`, `unchanged-max-age-hours`, `force-full` | `"true"`, `6`, `"false"` | The unchanged skip, its time window in hours, and a one-run bypass of both caches. |
| `app-id`, `app-private-key` | empty | The RIVET GitHub App (`vars.RIVET_APP_ID`, `secrets.RIVET_APP_PRIVATE_KEY`). Its merges start main's own CI; merges made with the Actions token do not. Empty keeps `github-token`. |
| `openrouter-api-key` | empty | Tier-1 fixer key (`secrets.OPENROUTER_API_KEY`). Empty: no fixer. |
| `fixer-model` | `z-ai/glm-5.3` | OpenRouter model id for the fixer. GLM-5.3 is open-weight and served by US hosts (DeepInfra, Together, Fireworks, CoreWeave, Parasail, Bedrock); allow only US providers in the OpenRouter account. |
| `fixer-routing-tier` | `public` | Data tier the OpenRouter provider is cleared for. A repo whose `[fixer] routing_tier` is `export_controlled` finds no provider and its fixer stays off. |

## Three tiers

1. **Deterministic, free.** Land green pull requests, re-run cancelled and
   flaky required checks, ignore RIVET's own checks.
2. **Tier-1 fixer** (`fix_provider = "llm"`, `[fixer]`). A cheap routed model
   repairs lint, config and failing-test blockers in a worktree through a fixed
   tool set: no shell, no git, no secrets, no protected path, no workflow.
   RIVET pushes the fix to `rivet-fix/<pr>-<sha>` and lands it only on green.
   Two failed attempts per pull request, then tier 2.
3. **The owner.** The pull request is listed on the "RIVET: needs <owner>"
   issue. Hand it to a person or a stronger model from there.

Set the OpenRouter account to no training and zero data retention, and allow
only providers you trust with the code.

## Repairs in their own job

A repair that asks a model can take minutes, and only one landing pass runs at a time. With
`repair-workflow` set, the pass repairs nothing: it starts that workflow for each red commit
without a diagnosis and shows what it found. To adopt, copy `repair-example.yml` to
`.github/workflows/rivet-repair.yml` and pass `repair-workflow: rivet-repair.yml`.

For each red pull request the job:

1. applies a mechanical repair when one is known;
2. finds out why it is red. Free answers first: a runner fault in the log, the same check red on
   main, a cause RIVET's memory has confirmed twice. Then one model call, with the past failures
   that read like this one;
3. re-runs a flaky test once, repairs a fixable fault of the pull request, or only says why;
4. posts the neutral "RIVET diagnosis" check and remembers it.

**Memory.** Kept in Axiom memory. On a hosted runner it lives in the repository, in a signed file
under `refs/rivet/memory`; on a node, in Postgres. Delete the ref to forget everything.

**Is it learning?** Every run starts by checking what became of earlier diagnoses, and its summary
prints how often they were right, earlier against later, and with the memory against without it
(one repeat failure in four is diagnosed without it).

**On your own machine** the job asks KEEL for room first and leaves the work when there is none.

## Batching gates

A batching gate fails a pull request because older open pull requests change
the same code. Rerunning it changes nothing while they are open. When the
checks named in `[reminders] batching_check_names` are the only failing checks:

- RIVET reads the gate's failure annotation and takes the pull request numbers
  it names. It repeats the gate's verdict and does not recompute it.
- Nothing blocks the older pull requests: the comment says which ones this is
  queued behind. The owner is not asked and the pull request is not on the
  "needs" issue.
- An older pull request is a draft, conflicted, failing or held, or the
  annotation names none: the owner is asked, and the recommendation is the
  exemption.
- The gate is rerun when an older pull request closes, becomes a draft or goes
  into conflict, once per change.
- `/rivet exempt <reason>` adds `batch_exempt_label`, records the reason in a
  comment and reruns the gate. RIVET never adds the label by itself.

The gate must write its verdict as an `::error::` annotation that names the
blocking pull requests as `#<number>`.

## Kill switch

Set the repository variable `AXIOM_LANDER_KILL` to `1` (the caller passes it as the `kill-switch` input; a composite action cannot read `vars`). Every merge stops. The
report, comments and the hold check still run. Unset it to resume. Landing is
also off when `[raci] auto_allowed` lacks `merge`, or when `act` is `false`.

## When a new version crashes

Every repo follows the tag `rivet-land-v1`. When the action changes, `rivet-land-previous`
keeps the version before it. For two days an hourly check reads the lander runs the repos
made anyway. Three failed runs with the same crash inside the action, and no such crash
before the change, move the tag back and open an issue. Repos are repaired at their next
run. `rivet-land-rejected` names the version that crashed, and the tag does not return to
it until the action changes. A red check, a hold or a network error never moves the tag.

## Tests

`pytest actions/rivet-land/tests` (collected by the repo's `testpaths`).
