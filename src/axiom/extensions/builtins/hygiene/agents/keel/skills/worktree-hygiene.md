# SKILL: worktree-hygiene

**Owner:** KEEL (`axi hygiene`)
**Kind:** skill (model-mediated)
**Status:** active
**Last updated:** 2026-05-02

## Purpose

Notice and propose removal of stale `git worktree` checkouts that are
cluttering a developer's workspace. KEEL's hygiene mandate covers
filesystem-level cruft; orphan worktrees are exactly that.

## When this skill fires

KEEL surfaces worktree clutter when **any** of the following are true
on a worktree, and **none** of the safety floors below apply:

- **S1** — the worktree's directory does not exist on disk, or git
  itself marks the entry "prunable" in
  `git worktree list --porcelain`.
- **S2** — the worktree's branch has been deleted on origin
  (`git ls-remote --heads origin <branch>` returns no rows).
- **S3** — the worktree's HEAD is already an ancestor of
  `origin/main` (`git merge-base --is-ancestor` exits 0).
- **S4** — a PR for the branch is `MERGED` or `CLOSED` according to
  `gh pr list --head <branch> --state all`.

A verdict cites which signals fired. KEEL **does not** propose
removal on "this looks old" or "no commits in N days" alone — every
proposal has a concrete, falsifiable citation.

## Safety floors

KEEL **does not** propose force-prune (and refuses `--force`-less
removal) when:

- The worktree has uncommitted or untracked content that is **not** a
  known nit (`__pycache__`, `.DS_Store`, `.pytest_cache`,
  `.mypy_cache`, `.ruff_cache`).
- The worktree is administratively locked
  (`git worktree lock`) and no S1 signal fired.
- The worktree path resolves to the repository's main checkout.

In those cases the worktree appears in the report (so the developer
can decide), but the verdict is advisory rather than actionable.

## Action

The deterministic action is `axi hygiene list worktrees [--prune] [--dry-run]
[--force] [--repo PATH]`:

- **No flag** — list each worktree with marker `STALE` / `ok` and
  cite reasons.
- **`--dry-run`** — print the exact `git worktree remove …` command
  KEEL *would* run, with no side effects.
- **`--prune`** — execute `git worktree remove`. Adds `--force`
  automatically when git requires it, except when a non-nit dirty
  state is present (then skip with a hint).
- **`--force`** — override the dirty-content floor. Required when the
  developer has reviewed the dirt and confirmed it's safe to drop.

## RACI posture

Per `feedback_raci_automation_escalation`, KEEL proposes; the
developer approves. The default posture is:

- **R** (Responsible): KEEL — runs the assessment.
- **A** (Accountable): the developer — must approve a `--prune`.
- **C** (Consulted): nothing else.
- **I** (Informed): RIVET — reads the verdict via heartbeat to
  surface clutter alongside CI status.

After three consecutive "no" responses on the same worktree, KEEL
stops re-proposing it for the session.

## Related

- `feedback_raci_automation_escalation` — escalation cadence
- `project_burn_e_phase1_landed.md` — RIVET vs KEEL division of labor
- RIVET cloud-routine watcher — companion lifecycle eye for cloud
  routines (lifecycle ≠ hygiene; do not conflate)

## Dispositions: what a worktree needs (rules W1-W19)

Staleness answers only "does this look finished?". A workspace that has piled up
worktrees needs the answer to "what does each one need?", and the branch checks
above get three things wrong: a squash or rebase merge is not an ancestor of main; a
CLOSED pull request is not evidence the work landed; and generated files or mass
unstaged deletions read as dirt. `axi hygiene stat git` therefore also reports
`worktree_pile` findings from `worktree_disposition.py`:

| Rule | Evidence | Action |
|---|---|---|
| W1 | every commit has a patch-equivalent on the default branch (`git cherry` shows no `+`) | `remove` |
| W2 | the branch's whole diff reverse-applies to the default branch's tree (throwaway index); an uncommitted edit is landed when each of its hunks reverse-applies there, however far the rest of the file has moved | `remove` |
| W3 | a closed or merged PR is not proof by its state alone. A MERGED PR whose recorded head is this exact tip is proof: the branch has not moved since | tips match: `remove`; otherwise unique work is `review` |
| W4 | generated files (`.axi/`, `.neut/`, `runtime/`, `node_modules`, `.testmondata*`, tool-installed hooks, `*.whl`), an untracked `*.log` at the root, a rebuild of committed build output (hashed files swapped in pairs under `dist/`, `build/` or `out/`, plus the page whose only changed lines name them), and unstaged deletions alone are not work. A hand edit in a build directory breaks the pattern and is work | ignored |
| W5 | commits on no remote ref, or uncommitted files main lacks | `preserve` (push; never remove) |
| W6 | pushed, unique, no PR, idle 14 days | `open_pr` |
| W7 | modified within 3 hours | `active` (nothing touches it) |
| W8 | `*service*`, `*anchor*`, a virtualenv imports from it, a process is running from it (working directory or command line inside it), or it carries a keep marker (a `keep-worktree` file in its state directory, whose first line is the reason) | `keep` |
| W8 | detached, none of the above | assessed by its HEAD like a branch; unique commits are `review` |
| W9 | more than 12 linked worktrees in one repo | a finding on the count |
| W10 | a merge stopped part-way whose two sides are both in the default branch | nothing resolved and no edit outside the conflicted files: `remove` (abort the merge first); a resolved conflict or a hand edit: `preserve`, naming the files. A stopped rebase, pick or revert is `review` |
| W12 | an instruction file (`AGENTS.md`, `CLAUDE.md`, here or one level up) names a worktree that is gone or proposed for removal | a finding naming the file and line |
| W13 | the upstream names another branch | a note with the push that fixes it |
| W14 | the branch name belonged to a finished pull request and this is other work | unpushed: `preserve`, push as `<name>-r2`, never force; pushed: `review`, open its own pull request |
| W15 | every commit here is also in another worktree (same patch ids), and nothing is uncommitted or running here | the spare copy is `remove`; the copy nearer the default branch stays |
| W16 | a commit message says the work waits on a person | a note with how long it has waited |
| W18 | pull request closed unmerged, a comment gives the reason (duplicate, superseded, fixed elsewhere), commits on the remote | `remove`; with no stated reason it stays `review` |
| W19 | commits made after the merged pull request's head | landed by another route: `remove` (files every landing rewrites, such as the changelog, do not block); not landed: `review`, open a follow-up pull request |

The default branch is fetched before anything is judged, so a landing an hour old
counts; offline, the sweep judges from what is here.

Every line also says what the worktree holds against the default branch (files and
lines) and how far behind it is; kept work more than 100 commits behind is told to
catch up before anyone builds on it.

Every verdict cites its rules. A local model may add one advisory line for a `review`
or `open_pr` worktree; it never changes an action, and with no model the
deterministic result stands. KEEL reports and proposes: removing a worktree, and
pushing or opening a PR for one, are done by a person or the owning session.

**Archive, do not keep.** For pushed work with no pull request, the safe action is to
remove the worktree and keep the remote branch: the work is preserved, and the pile
is not. A worktree is a place to work, never storage.

**The daily sweep.** `hygiene.worktree_pile` runs the rules over every repo under the
workspace root (`root` parameter or `AXIOM_WORKSPACE_ROOT`), once a day on the node that
hosts the scheduler. It tells a person through HERALD, once per distinct state, when
something is unpreserved, pushed without a PR, to review, or over budget. It reports
only.

## How eagerly to clear finished work (`hygiene.tidiness`)

One setting moves the knobs a person would reasonably want to move together:
`axi settings set hygiene.tidiness cautious|balanced|tidy` (default `balanced`).

| Knob | cautious | balanced | tidy |
|---|---|---|---|
| a finished worktree is removed after | 7 days | 24 hours | 6 hours |
| worktrees removed per run | 3 | 5 | 20 |
| removed ignored files kept for | 90 days | 30 days | 14 days |
| pushed work with no pull request is flagged after | 30 days | 14 days | 7 days |
| closed-with-a-reason and duplicate worktrees | a person decides | removed | removed |
| remote branches pruned | no | yes | yes |

No level changes the safety rules: only work proven landed is removed, everything
removed is archived first and can be restored, nothing is forced, and branches an open
pull request uses, or anything a process is running from, are never touched. A tool's
own configuration file (the reaper's `worktree-reap.json`) still wins for that tool.
Deleting a pull request's branch when it lands is the lander's setting
(`delete_head_on_land` in `.axiom/release-lander.toml`), because the team shares it.
