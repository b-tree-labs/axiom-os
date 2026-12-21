# ADR-20261210-2048: A built-in command is pinned, extended through declared hooks, or replaced only by an operator, never silently

**Status:** Accepted
**Related:** `docs/specs/spec-chat-command-catalog-and-predicted-cards.md` (the command catalog), the reserved command names and automatic namespacing (PR #2873, `src/axiom/infra/reserved_commands.toml`), ADR-20261210-2040 (extensions declare their search and RAG contributions)

## Context

The platform's chat commands now come from one catalog: built-in commands, extension skills and a
site's promoted kit verbs. Reserved names and automatic namespacing (#2873) settled the collision
case. A built-in keeps its short name, a contributed command always has `/<namespace>:<name>`, and
a contributor never displaces a built-in.

That leaves a different question. Sometimes a contributor should change what a built-in does.
A site wants `/help` to include its own section. A kit wants `/latest` to offer its roles. A
deployment wants its own `/show` in place of the generic one. Today there are two choices, and both
are wrong. Forbidding it pushes contributors to near-duplicate names, which split what people type.
Allowing a contributed command to take a built-in's name hides the change: a person types the
command they know and gets different behaviour, with nothing to say so. Some built-ins guard safety
and access. They release a held question to a cloud model, and they tell a person what they may run.
For those, a quiet replacement could hide a hold or misreport access.

## Decision

**Every built-in command is in exactly one of three levels, declared with the command: pinned,
extendable through declared hooks, or replaceable by an operator. Nothing replaces a built-in
silently.**

1. **Pinned.** The safety and identity commands can never be replaced, and no setting unlocks
   them: releasing or answering a held question (`/answer-on-site`, `/send-to-cloud` and their
   deprecated aliases), listing what a person may run (`/commands`) and the core of `/help`. The
   reserved list marks them pinned.
2. **Extendable through declared hooks.** A built-in names where others may add to it. A
   contributor declares a contribution to that hook in its manifest, and the built-in stays in
   charge. Examples: a section in `/help`, roles or views offered by `/latest` and `/show`,
   suggestions in autocomplete. Contributions are namespaced, ordered by the built-in, and bounded
   by the same access and site scope as the built-in. This is the default answer when a
   contributor wants to change a built-in.
3. **Replaceable with an operator's approval.** A built-in that declares itself replaceable can be
   stood in for by a contributed command, only when an operator enables it with one recorded setting
   (`chat.commands.replace.<name> = <namespace>:<name>`). The replacement must:
   - take the same parameters, so links, follow-ups and habits keep working;
   - declare equal or lower risk (a read stays a read), with GUARD deciding every call as before;
   - leave the original reachable as `/core:<name>`;
   - be shown in the menu as provided by its namespace, and listed by the `doctor` check;
   - be recorded in the audit with both the replacement's name and the built-in it stands in for.

   One setting reverts it. A replacement that fails any of these is refused when the setting is
   made, not when someone runs the command.

## Options considered

- **No changes to built-ins.** Lost: contributors reach for near-duplicate names, and people
  learn two commands for one thing.
- **Any contributor may override any built-in.** Lost: a person's familiar command changes without
  notice, and the safety commands could be hidden or misreport access.
- **Override by load order or priority numbers.** Lost: the outcome depends on what happens to
  be installed, nothing records the decision, and reverting it means uninstalling something.

## Consequences

- Most contributor needs are met by hooks, which change nothing a person already relies on.
- A real replacement is a deliberate, visible, audited and reversible operator decision.
- The safety commands stay the platform's, whatever is installed.
- Follow-up work: a `level` and named hooks on each built-in's declaration; the hook contribution
  schema in the manifest and its lint rules; the replacement setting with its compatibility, risk
  and audit checks; the `/core:<name>` route; the menu badge; the `doctor` listing; and tests that
  a pinned command cannot be replaced, a replacement cannot raise risk and reverting restores the
  built-in.
