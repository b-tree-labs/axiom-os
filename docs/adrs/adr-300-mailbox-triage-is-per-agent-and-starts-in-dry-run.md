# ADR-300: Mailbox triage is per agent and starts in dry run

**Status:** Proposed (2026-12-02). The dry run waits on the mail connector in [ADR-303](adr-303-a-mailbox-is-reached-through-one-granted-connector.md). That connector is the next code; this triage follows it.
**Related:** [ADR-299](adr-299-a-channel-adapter-may-read-a-mailbox-it-can-already-send-from.md), [ADR-301](adr-301-a-problem-class-has-one-owner-and-a-handoff-ticket.md), [ADR-302](adr-302-mailbox-labels-name-the-reason-and-mail-is-never-deleted.md), [ADR-238](adr-238-a-person-decides-what-reaches-them-and-every-connector-is-set-up-the-same-way.md) (Proposed), [ADR-249](adr-249-a-system-alert-reaches-a-person-once-after-agents-tried.md), [ADR-252](adr-252-one-notification-path-a-cause-makes-an-incident.md), [ADR-253](adr-253-an-ask-is-what-needs-a-person-needs-you-is-its-queue.md), [ADR-284](adr-284-a-site-keeps-its-decisions-in-one-settings-file-with-a-section-per-extension.md), [phase 0 verification](../working/inbox-triage-phase-0-verification.md), [Phase 1 test plan](../working/inbox-triage-phase-1-test-plan.md)

## Context

The owner wants one mailbox capability, usable by any agent that has an email
connector, with its own config. The first deployment is his five mailboxes.
The capability is channel-agnostic at the contract: email first, and later
chat or SMS through the same adapter shape ([ADR-299](adr-299-a-channel-adapter-may-read-a-mailbox-it-can-already-send-from.md)).

He also wants a daily digest at 07:50 America/Chicago in chat, and a weekly
report on Sunday evening. Before anything is said to him, triage checks sent
mail and related systems and drops what he already handled.

Phase 1 is the first code, and it is dry-run only. It writes a would-do file
and the digest. It does not change a mailbox. Clearing waits for a list he
has reviewed.

## Decision

**Mailbox triage is a generic core with per-agent configuration. Its first
running mode is dry run: it writes what it would do, and it does not apply
any mailbox action.**

Configuration is data, one block per agent. It names accounts by id, points
at a vault key for each credential, and carries the rules in
[ADR-302](adr-302-mailbox-labels-name-the-reason-and-mail-is-never-deleted.md).
It does not contain a secret, a mailbox address chosen by the platform, or a
customer name. The five mailboxes of the first deployment are his settings,
not constants in the core.

The would-do file is the dry-run product. Each row names the account, the
item, the action, the reason, and whether the action is eligible to apply
later. The same inputs and the same clock produce the same file. Dry run
calls `list_items` and does not call `apply`.

The digest is a rendering of that file for chat. The daily digest is 07:50
America/Chicago. The weekly report is Sunday evening in the same zone. Both
times are config. The digest clock converts that local time itself. It does
not rely on the schedule helper that accepts a timezone and does not use it
(verification note). This digest is the mailbox digest. HERALD's incident
digest ([ADR-249](adr-249-a-system-alert-reaches-a-person-once-after-agents-tried.md) D6)
stays its own digest.

A row that would tell him something is kept only after the sent-mail check.
An item he has already answered is absent from the digest, and the would-do
file says it was dropped and why.

## Options considered

- **One global mailbox policy.** It loses because two agents can watch
  different accounts, and the owner asked for per-agent config.
- **Start by applying low-risk labels.** He asked for a dry-run list he
  reviews before any backlog is cleared. Applying first skips that review.
- **Fold the mailbox digest into HERALD's incident digest.** They answer
  different questions. Merging them would mix mailbox housekeeping with
  system incidents. He can later ask for one morning message; this decision
  does not do that.

## Consequences

Phases, matching the approved plan:

| Phase | What it does |
|---|---|
| 0 | This record and the verification. No runtime code. |
| 1 | Generic core, dry run, would-do file, digest. |
| 2 | Low-risk clearing, only after he approves a dry-run list. |
| 3 | Ownership registry, handoff ticket, Rivet intake, warn-only ([ADR-301](adr-301-a-problem-class-has-one-owner-and-a-handoff-ticket.md)). |
| 4 | Ack, SLA, escalation, the Unwanted bucket, and the spam-model feed. |
| 5 | Further channels on the same read surface. |

### What Phase 1 builds, and what it reuses

| Phase 1 needs | Already in the tree | Phase 1 builds |
|---|---|---|
| A read port | `ChannelAdapter` registry and `ChannelCapabilities` | The read methods and flags ([ADR-299](adr-299-a-channel-adapter-may-read-a-mailbox-it-can-already-send-from.md)), plus an in-memory reader |
| A live Gmail or Graph client | Gmail `send` and its token exchange, send-only | Nothing that opens a network connection |
| Rules and labels | The decisions in ADR-302, as prose | A classifier that emits would-do rows from config |
| A would-do file | The hygiene habit that a dry run does not mark a GitHub notification read | The mailbox would-do writer |
| 07:50 America/Chicago | `Cadence.tz` is stored; cron next-fire ignores `tz` | A clock in the digest that applies the zone |
| Per-agent config | Settings sections ([ADR-284](adr-284-a-site-keeps-its-decisions-in-one-settings-file-with-a-section-per-extension.md)); the vault for secrets | A user-layer section whose values are account ids and vault-key names |
| Bus, tickets, SLA, live apply | Later phases | Out of Phase 1 |

Phase 1 tests are specified, and not written, in the Phase 1 test plan. One
test per row there, written before the code that satisfies it.
