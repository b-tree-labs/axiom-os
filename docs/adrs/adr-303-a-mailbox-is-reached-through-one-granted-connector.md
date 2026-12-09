# ADR-303: A mailbox is reached through one granted connector

**Status:** Proposed (2026-12-02). Amended the same day: DESK merges into HERALD. The owner approved the default split and a composable context step before any draft. Which sources a draft must have is a policy matched to the message. Anything that policy does not require is best effort. No scope is granted.
**Related:** [ADR-299](adr-299-a-channel-adapter-may-read-a-mailbox-it-can-already-send-from.md), [ADR-300](adr-300-mailbox-triage-is-per-agent-and-starts-in-dry-run.md), [ADR-301](adr-301-a-problem-class-has-one-owner-and-a-handoff-ticket.md), [ADR-302](adr-302-mailbox-labels-name-the-reason-and-mail-is-never-deleted.md), [ADR-056](adr-056-skill-as-function.md), [ADR-218](adr-218-the-vault-is-one-component-owned-by-keep-under-one-noun.md), [ADR-278](adr-278-credentials-have-one-holder.md) (Proposed), [agent mail inventory](../working/agent-mail-access.md), [Phase 1 plan](../working/mail-connector-phase-1-plan.md)

## Context

The owner asked which Axiom agent can have an email connector and should be
able to read and write, and told us to build the base capability as needed.
Inbox automation stays generic: any agent receives it when an email connector
is configured and a grant allows the scope. Handoffs still go to the owning
agent ([ADR-301](adr-301-a-problem-class-has-one-owner-and-a-handoff-ticket.md)).

The tree has no such connector. HERALD sends through `EmailProvider.send`.
The Gmail backend posts only to `users.messages.send` and already exchanges a
refresh token and accepts an injected HTTP poster
(`notifications/channels/email/gmail.py`). AXI can save a local draft and, if
SMTP is configured, send it through the deprecated publishing SMTP provider
(`chat/tools_ext/email.py`). Neither path lists, searches, labels, or moves
mail. No agent manifest configures a Gmail, Graph, or Exchange mailbox.

[ADR-299](adr-299-a-channel-adapter-may-read-a-mailbox-it-can-already-send-from.md)
proposed bolting read onto the channel adapter. That adapter's job is
notification delivery. A person's mailbox is a different connector: one
interface, three providers, and a grant in front of every call.

The agent inventory is in the working note. The owner has since said DESK
merges into HERALD, and that CLERK is a candidate to hold his mailboxes
(read, label, move, draft, and send). No new agent is commissioned for this.

## Decision

**One mail connector serves every provider. An agent uses it only with a
grant. The scopes are read, label, move, draft, and send, each denied until
granted. Delete is not a scope.**

The connector is provider-neutral:

| Operation | What it does |
|---|---|
| list | Items in an account since a time, with an optional query |
| search | The provider's query language, returned as the same item shape |
| get | One item, including headers when the provider has them |
| label | Add or remove a label or a category |
| mark_read | Mark one item read |
| move | Move to a folder, or hide a label where the provider has no folders |
| draft | Create or update a draft. It does not send |
| send | Send a draft or a new message |

Gmail maps labels onto Gmail labels and reuses the existing token exchange
and poster. Microsoft Graph maps folders and categories for Outlook.
Exchange is a third adapter with two transports, EWS or IMAP, chosen per
account. The first deployment's Exchange account is the one the owner named;
the product name stays in that account's config, not in the adapter.

A grant names the agent, the account, and the scopes. Missing scope refuses
the call. A new agent and a new account start with every scope denied. Send
does not imply draft, and draft does not imply send. Read does not imply
label or move.

The account config holds a vault reference. The token is resolved at the
call through the vault's outbound path, the existing plaintext-credential
site (`vault_outbound_call`). The agent does not receive the token, and the
value is not written into the grant or the audit record.

Every call, including a refusal, is a skill dispatch
([ADR-056](adr-056-skill-as-function.md))
so it lands on the HMAC-chained audit trail (`axiom.infra.audit_trail`,
read back by `audit.trail`). The record carries the agent, the account, the
scope, the operation, the item id, and the outcome. It does not carry the
body, the headers' secrets, or the token.

No agent receives a mailbox grant by this decision. The scopes stay denied
until the owner stores a grant.

The default split, which he approved, is this. CLERK reads, labels, moves,
and drafts. HERALD, with DESK merged in, sends only an approved draft, and
sends it verbatim. DESK's rule stands inside HERALD: nothing sends on the
person's behalf unattended. Other agents receive handoff tickets for their
problem class and no mailbox scope.

### Context before a draft

A draft is not written until a context bundle has been assembled. The
bundle is composable. Anything that can help the decision is a provider
behind one interface. The core does not grow a special case per source.

A provider declares what it supplies and which access scopes it needs. It
does not decide whether this message can do without it. That decision is a
policy, matched before assembly.

The policy is a list of rules in the mailbox config. Each rule names a
class, how a message matches, and which supplies are required for that
class. The first match wins. A message that matches none uses the default
class, which requires the thread, including Sent, and nothing else. Adding
or editing a rule is a config change, not a code change. The audit manifest
records which class matched.

The owner named the first examples. A board thread, an investor thread, or
a thread with Karen LeVert requires the prior thread and the documents it
references. A pricing reply requires the pricing guide. A scheduling reply
requires calendar availability. Legal or finance requires the source that
class names. Those names live in the config. The core matches rules; it
does not contain them.

Providers available to be selected include the thread (Sent included),
related handoff tickets, and HERALD's principal record: who the person is,
which addresses are verified, and which address a reply is sent from.
Calendar, a file store, documents, a CRM, a repository and its CI, another
agent's records, and memory register the same way. They are examples, not
a closed list.

The assembler calls only the providers the message needs. Each gathered
item records its provenance: the provider, what it supplied, and the source
reference.

A source the matched policy marks required, and that cannot be read, stops
the draft. The result is an escalation to the owner naming the class, the
source, and the reason. Anything the policy does not require is best
effort. The draft is written from what was gathered, the bundle is marked
`partial`, and each missing source and why is the first thing on the draft
card.

Fail closed also stays where a wrong draft or a send is the risk, whether
or not a class required the source:

- the recipient is unknown, or an address the principal record has not
  verified
- the thread itself cannot be read, so there is no core context
- a provider returned data that fails its scope or provenance check
- anything on the send path

In those cases there is no draft, or no send. A thread whose Sent mail
already contains a reply does not get a draft either: the person has
already handled it. HERALD still sends only an approved draft, and sends
that draft exactly as written.

The bundle is attached to the draft he reviews. The audit entry records the
manifest: the policy class that matched, each provider, its declaration,
its provenance, and each missing source and why. The message bodies stay on
the draft. The audit entry still carries no token and no secret.

## Options considered

- **HERALD owns the mailbox as well as the transport.** After DESK merges
  in, HERALD holds the principal record, the proven endpoints, send, and
  the inbox. One agent, no handoff between reader and sender. It loses on
  separation of duties: the agent that delivers system alerts would also
  read, file, and send the person's mail. A fault in the notification path
  would reach the mailbox.
- **CLERK owns all five scopes, including send.** This was the candidate
  package. The approved default leaves send with HERALD, and only for an
  approved draft sent verbatim. CLERK's manifest still says HERALD
  delivers.
- **Keep read on the channel adapter (ADR-299).** Notification send and
  mailbox access then share one card. A transactional sender such as SES
  has no mailbox, and a grant cannot sit cleanly on a delivery adapter.
- **Fail closed whenever any needed provider cannot be read.** A draft
  would then wait on every calendar, file, and ticket source. The owner
  said drafts may never get written. Sources a class does not require are
  a gap on the card instead.
- **Let each provider declare itself required.** The same calendar is a
  must for a scheduling reply and a courtesy for a board reply. A fixed
  flag on the provider cannot say that. The policy, matched to the
  message, can.

## Consequences

- ADR-299's read methods and flags are the earlier shape of this connector.
  Phase 1 builds ADR-303. ADR-299 is not implemented beside it.
- Triage ([ADR-300](adr-300-mailbox-triage-is-per-agent-and-starts-in-dry-run.md))
  calls this connector. Its dry run starts after the connector exists.
- Phase 1 is the plan in `docs/working/mail-connector-phase-1-plan.md`:
  the interface, the three adapters behind fake transports, the grant
  check, the context assembler, and the audit record. No live mailbox,
  no stored grant, no triage.
- DESK's merge into HERALD is the owner's direction. It is not done in
  this change. Until he stores a grant, no agent reads his mail.
