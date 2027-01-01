# RIVET and the owner's agreement in chat

Decision: ADR-291. Requirement: `docs/prds/prd-rivet.md`, section 5a. Issues: #2471, #2984.

A repository chooses with `[chat_approval] mode` in `.axiom/release-lander.toml`: `off` (the default), `shadow` or `live`. In shadow mode RIVET records, for each pull request it evaluates, whether it would have skipped the owner's GitHub review. It changes nothing: the lander lands and blocks exactly what it did before. To have anything to compare, the owner's Claude Code needs one hook, installed by the owner after reviewing it.

## What the hook does

On every submitted prompt it appends one line to a private local log, `~/.axi/agents/rivet/agreement/prompts.jsonl` (mode 0600, outside every repository): the prompt exactly as received, the session id, the prompt id, the transcript path and the time. It prints nothing, because anything a `UserPromptSubmit` hook prints on exit 0 is added to the model's context. It always exits 0, so it can never block or delay a prompt.

Claude Code also runs this hook for scheduled tasks, background agents reporting back and messages from other sessions, and gives the hook no field that says which. The log keeps them all and marks relayed shapes. Whether a person typed a prompt is decided later, from the transcript row's own `origin`.

## Install it (the owner's session does this, after review)

Add this to `~/.claude/settings.json`, merged into any existing `hooks` object. The interpreter must be one that has an Axiom build containing `axiom.extensions.builtins.release.agreement` (the service venv once this ships in a release):

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "$HOME/.axi/service-venv/bin/python -m axiom.extensions.builtins.release.agreement hook  # axi-rivet-agreement",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

`python -m` starts in about 0.1 to 0.3 seconds. `axi release agreement hook` does the same through the CLI and is slower on every prompt. There is no matcher for this event. The trailing comment is a marker so a later change can find and remove it.

To remove it, delete that entry. The log stays on disk until the owner deletes it.

## The commands

- `axi release agreement record --repo OWNER/NAME --pr N [--session ID] [--action tag]` is the one a session runs right after the owner says yes to work it opened a pull request for. The tool, not the model, picks the prompt: the owner's newest logged yes in the last 24 hours (a hold, stop or no found first means nothing is recorded). It takes the work and scope from the pull request's title and changed files, never infers an irreversible action (`--action` names one), and prints what the verifier says. A record is still only a claim; the verifier checks it against the session transcript.

- `axi release agreement prompts --last 5` lists recent logged prompts with their ids. An agent finds the owner's yes here; it cannot supply the words.
- `axi release agree --repo OWNER/NAME --pr N --head SHA --message ID --work "..." --paths a/,b.py [--action tag]` records the agreement, citing the logged prompt by id. It refuses an id the hook never logged. `--paths` names the scope; a blanket scope counts as none. `--action` names an irreversible step (release, tag, node_change, secrets, permissions, delete_data) the owner agreed to by name.
- `axi release agreement verify --repo OWNER/NAME --pr N` says AGREED, NOT_AGREED or UNCERTAIN, with the reasons.

For a pull request that another session's agent opened, add `--handoff-kind cross-session-message --handoff-ref PATH`, where PATH is the transcript of the session that received a message citing the record id. The pointer says where to look; it approves nothing.

- `axi release agreement relay --repo OWNER/NAME --pr N [--dry-run]` finds the owner's yes for one pull request, checks it and relays it. It posts only where the mode is `live`.
- `axi release agreement asks --repo OWNER/NAME --pr N [--pr M]` gives the one question to put to the owner in chat for each waiting pull request, with every step a yes must name. Each question is given once (`--again` repeats it). Where no yes can settle it, it says what would.
- `axi release agreement relays --repo OWNER/NAME [--days 14]` lists every relayed approval on GitHub, whether it landed, and marks any this machine did not post.

## From a yes in chat to a landing (live)

1. The owner says yes to a message that asks exactly one question, whether to land this pull request, or says "land #12". A yes to a message that only mentions the pull request, or that asks two things, does not count. The hook logs the message.
2. The heartbeat, or the `relay` command, checks it against the transcript and posts "Approval relayed from chat (not typed here)" on the pull request.
3. The comment starts a landing pass. The runner checks it again and lands the pull request after CI, like any other.

It is refused, with the reason on the pull request, when the account is not an approver, the comment was edited, it expired (24 hours after the yes unless `expires_hours` says otherwise), the branch was rewritten, a file is outside the scope, a step was not named (release, tag, deploy or node change, secrets, permissions, deleting data or a destructive migration), a reviewer asked for changes, or the branch's own rules require another person's review.

A later "hold", "wait" or "close 12" in chat takes it back: the next pass posts a withdrawal. That pass is the heartbeat or the next `relay` command; with the heartbeat in watch-only mode, add the label `do-not-merge` to stop it at once.

**What it proves.** An account that may approve posted it, for this pull request. It does not prove the owner said the words: GitHub cannot see the chat, and any program that can use the owner's GitHub login can post a comment. The check against the transcript happens on the owner's machine.

## Turn it on

1. Set `[chat_approval] mode = "shadow"`. The heartbeat writes rows on the owner's machine and posts nothing. Read them with `axi release agreement replay`.
2. Optional: list the machine's public key under `[chat_approval.keys]`, so only a relay it signed counts.
3. Set `mode = "live"`. The local `gh` login must be one of the approvers.
4. For relays with no command, set `release.heartbeat_watch_only` to false on that machine. That also lets the heartbeat do its other work, so it is a separate choice; until then a session runs `relay`.

In a public repository the owner's words are never quoted.

## Shadow reporting and the replay

The heartbeat, on the machine that has the chat log, writes one row per held pull request and head to `~/.axi/agents/rivet/agreement/shadow.jsonl`, next to its own event log: "would have skipped the owner's GitHub review: yes, no or uncertain". `axi release agreement replay` compares the latest row of each pull request with what the owner did on GitHub (approved unchanged, changed after, rejected, pending, merged without the owner's review) and reports the false skips. It says "ready" only with at least 20 agreed pull requests of known outcome and at most 5 percent changed or rejected afterwards.
