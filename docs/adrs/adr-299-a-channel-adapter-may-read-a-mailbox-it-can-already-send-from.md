# ADR-299: A channel adapter may read a mailbox it can already send from

**Status:** Proposed (2026-12-02). The read surface described here moves onto the mail connector in [ADR-303](adr-303-a-mailbox-is-reached-through-one-granted-connector.md). Do not implement this placement beside that connector. The no-delete rule still stands.
**Related:** [ADR-300](adr-300-mailbox-triage-is-per-agent-and-starts-in-dry-run.md), [ADR-301](adr-301-a-problem-class-has-one-owner-and-a-handoff-ticket.md), [ADR-302](adr-302-mailbox-labels-name-the-reason-and-mail-is-never-deleted.md), [ADR-067](adr-067-herald-gateway-inbound.md) (Proposed), [ADR-074](adr-074-registry-fabric.md) (Proposed), notifications ADR-001 (`channel_adapter` as its own kind), [spec-event-bus](../specs/spec-event-bus.md), [phase 0 verification](../working/inbox-triage-phase-0-verification.md)

## Context

Agents that already send mail cannot see the mailbox they sent it from. The
channel-adapter contract is a name plus a static capability card aimed at
delivery: direction, priority, classification ceiling, threading, acknowledge.
The email provider behind it implements `send` and nothing else. The Gmail
backend posts to `users.messages.send`. Interactive email parses a reply
payload that some other receiver already handed it. HERALD's inbox `mark_read`
marks a row in HERALD's own store.

The owner wants a generic mailbox capability any agent with an email connector
can use. Email is the first channel. Later channels (chat, SMS) go through the
same adapter shape. Gmail keeps labels. Outlook and Exchange keep folders and
categories. The capability has to say which of those a given adapter can
actually do, because a send-only backend cannot grow a read method by
pretending.

Phase 0 checked the tree. The evidence is in the verification note. No mailbox
list, label, move, or mark-read exists on an external mailbox.

## Decision

**A channel adapter may implement mailbox read beside send. Read is a separate
surface with an explicit action list and capability flags. An adapter that
does not implement it stays send-only. Nothing on this surface deletes mail.**

The read surface is:

- `list_items(account, since, query)` returns the items the adapter can see
  for that account.
- `apply(account, id, action)` performs one action. The action is one of
  `mark_read`, `add_label`, `remove_label`, `move`, `hide_label`.

The capability card gains flags: `can_label`, `can_mark_read`, `can_move`,
`can_hide_folder`, `exposes_headers`, `has_threads`. A false flag means the
action is refused for that adapter, not emulated.

Gmail's profile is labels: it can label, mark read, hide a label, expose
headers, and keep threads. It does not move between folders. Outlook and
Exchange can mark read, move between folders, label with categories, expose
headers, and keep threads.

`EmailProvider.send` stays the send path. Read is not added to SES, Resend,
SMTP, or any other backend that has no mailbox. Those adapters report the
read flags false.

Account identifiers and label names are arguments. The adapter does not learn
what a label means. Meaning lives in the triage config ([ADR-302](adr-302-mailbox-labels-name-the-reason-and-mail-is-never-deleted.md)).

## Options considered

- **Add `list` and `modify` to `EmailProvider.send`'s protocol.** Every
  send-only backend would have to implement or ignore them. SMTP and the
  transactional providers have no mailbox.
- **Reuse HERALD's inbox `mark_read`.** That method updates HERALD's
  notification row. It does not touch Gmail, Outlook, or Exchange.
- **Reuse the inbound gateway.** The gateway verifies a webhook and publishes
  `herald.inbound.<vendor>`. It does not list a mailbox. Its production mount
  publishes into a bus that drops the event. See the verification note.

## Consequences

- Phase 1 adds the protocol, the flags, and an in-memory reader. It does not
  add a live Gmail or Graph client and it does not call a mailbox. Live
  clients wait until a later phase the owner approves, and they take
  credentials from the vault by reference.
- `apply` rejects any action outside the five names, including delete. The
  rejection is part of the contract, covered by the Phase 1 test plan.
- A triage run ([ADR-300](adr-300-mailbox-triage-is-per-agent-and-starts-in-dry-run.md))
  depends on this surface and must tolerate every flag being false.
