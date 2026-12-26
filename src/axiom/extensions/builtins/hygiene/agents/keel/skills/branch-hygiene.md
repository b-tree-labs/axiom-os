# Skill: branch-hygiene

KEEL prunes **merged** git branches — local and remote — that are residue
of shipped work. This is destructive git cleanup, which KEEL owns per
ADR-046 (RIVET makes the green; KEEL removes the brown).

## When to use

- A PR has merged and its head branch lingers on the remote.
- Local branches accumulate after their work landed on the default branch.
- RIVET emits `rivet.pr_merged` / `rivet.tag_released` (the merge/ship
  signal); KEEL reclaims the now-merged ref.

## Contract (ADR-045 D6)

1. **Candidate only if its work landed (B1).** Local and remote alike, a
   branch is eligible when its tip is reachable from the default branch, its
   content is already there (a squash merge, `git merge-tree`), or a pull
   request merged at exactly its tip. A merged pull request whose recorded
   head is another commit is **not** proof: a commit made after the merge is
   work, and the branch stays.
2. **Never proposed (B4).** Protected branches (`main`/`master`/`develop`/
   `trunk`), the default branch, the current branch, any branch checked out
   in a worktree, and any branch an **open** pull request uses as its head or
   its base. Deleting a base closes every pull request stacked on it. The
   open pull requests are read once per run (two `gh` calls for the whole
   repository); when they cannot be read, no remote branch is proposed and a
   remote prune refuses with the reason.
3. **Archive before delete (reversible).** Every prune first points
   `refs/tidy-archive/<local|remote>/<branch>` at the branch tip, so the
   delete is undoable (`undo()` / restore from the archive ref). The action
   is `reversible=True` to the guard on that basis.
4. **Guarded at tier N.** The batch runs through
   `policy.agent_action_guard.guarded_act`. An over-limit batch downgrades
   to a confirmation prompt (`needs_confirmation`) rather than acting
   blindly; the operator confirms with `--yes`.
5. **Remote deletes go through the hosting API** (`gh api`), never
   `git push --delete`, which can block on a credential prompt.

## CLI

```
axi hygiene list branches                 # list merged LOCAL branches
axi hygiene list branches --remote        # list merged REMOTE (origin) refs
axi hygiene list branches --prune         # archive + delete merged local branches
axi hygiene list branches --prune --remote        # prune merged remote refs
axi hygiene list branches --prune --remote --yes  # confirm an over-limit batch
axi hygiene list branches --prune --dry-run        # preview only
```

Reclaimed branches are archived under `refs/tidy-archive/` and recoverable.

## Excluded by design

Branches with commits the default branch lacks (including commits after a
merged pull request), and branches closed without merging, are **not**
pruned here. The worktree report names them for a person to decide.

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
