# ADR-302: Mailbox labels name the reason, and mail is never deleted

**Status:** Proposed (2026-12-02). The six rules below are the owner's decisions of 2026-12-01 and 2026-12-02. This record is proposed for his review.
**Related:** [ADR-299](adr-299-a-channel-adapter-may-read-a-mailbox-it-can-already-send-from.md), [ADR-300](adr-300-mailbox-triage-is-per-agent-and-starts-in-dry-run.md), [ADR-301](adr-301-a-problem-class-has-one-owner-and-a-handoff-ticket.md), [Phase 1 test plan](../working/inbox-triage-phase-1-test-plan.md)

## Context

Triage needs a stable set of labels and retention rules before it writes a
would-do file. The owner decided the rules that are easy to get wrong: how
aged mail is named, which security mail may ever be touched, where cold
outreach sits relative to spam, how long each newsletter class waits, who
approves a backlog clear, and what hygiene is allowed to do to a folder.

The names below are the first deployment's labels. The core stores them in
the per-agent config. A second deployment supplies its own names. The
durations and the prohibitions are the decision; the English strings are the
approved defaults.

## Decision

**Every automatic mailbox action names its reason in a label of its own.
Mail is never deleted. A folder or label is never deleted. Spam receives
only mail that is already clearly spam.**

### D1. One label per reason

Superseded mail and aged-out mail get separate labels. The approved defaults
are `Expired - Superseded` and `Expired - Aged Out`. The words are Title
Case plain English. A single `Expired` label is not used.

An item is superseded when a later item in the same thread is present and
this item is not the latest. An item is aged out when it has sat past the
fuse for its class (D4) and nothing newer superseded it.

### D2. One sign-in-code rule, and no other security mail is touched

A message is a one-time sign-in code only when all of these hold:

- the sender is on the configured known-sender list
- the message says it is a code or a verification
- it contains one code of four to eight digits
- it contains none of: new sign-in, password reset, unrecognized, suspicious

That message may be marked read and moved one day after it arrived, and only
after the rule has run in dry run for fourteen days without a miss. The
would-do file shows the action as held until both clocks have passed and dry
run is off.

If the rule ever matches a message that is a real security alert, the rule
turns itself off and stays off until the person turns it on. A real security
alert here includes any message that matches the rule and also contains one
of the four excluded phrases, and any message the person flags.

Every other security message is never marked read, moved, hidden, or
relabelled by triage.

### D3. Unwanted sits between Review and Spam

Cold outreach, and Review items still unrescued after fourteen days, go to
Unwanted. Unwanted is never promoted to Spam. Only mail that is already
clearly spam goes to Spam. The Unwanted bucket and the spam-model feed are
Phase 4. Until then the would-do file may name the bucket, and `apply` is
not called.

### D4. Newsletter fuses

The approved defaults, counted from arrival:

| Class | Fuse |
|---|---|
| news | 14 days |
| Ag News | 21 days |
| promos | 3 days |
| Review | 14 days |

Past the fuse, the would-do reason is aged out (D1), except Review, which
goes to Unwanted (D3) rather than to an expired label. The class names are
config.

### D5. A backlog clears from a list he has reviewed

Existing mail is listed in a dry run. Nothing in that backlog is marked,
moved, or relabelled until he approves that list. Phase 1 writes the list.
Phase 2 applies the approved rows and no others.

### D6. Stale folders are proposals

Hygiene may propose that a stale folder or label be renamed or left unused.
The proposal is a row in the would-do file. It is not a delete. There is no
delete action on the read surface ([ADR-299](adr-299-a-channel-adapter-may-read-a-mailbox-it-can-already-send-from.md)).

## Options considered

- **One Expired label with the reason in the digest only.** He asked for the
  reason on the message itself, so a later pass can see why it was filed
  without rereading the digest.
- **Auto-read any short numeric security mail.** A password reset and a
  "new sign-in" alert both contain digits. The exclusions and the kill
  switch are what keep the rule from clearing those.
- **Promote Unwanted into Spam after a waiting period.** He refused that.
  Unwanted stays Unwanted.

## Consequences

- Phase 1's classifier emits these reasons into the would-do file and leaves
  eligibility false while dry run is on. The test plan names one test per
  rule.
- Phase 2 may apply eligible non-security rows from an approved list. The
  sign-in-code rule stays held until its own fourteen-day dry run has
  finished, even if the rest of the list is approved.
- Phase 4 builds the Unwanted bucket as a real label or folder, still with
  no path from Unwanted to Spam.
