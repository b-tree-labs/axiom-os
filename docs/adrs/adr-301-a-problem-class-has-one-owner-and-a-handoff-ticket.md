# ADR-301: A problem class has one owner and a handoff ticket

**Status:** Proposed (2026-12-02). Design approved by the owner on 2026-12-01 and 2026-12-02. This record is proposed for his review.
**Related:** [ADR-299](adr-299-a-channel-adapter-may-read-a-mailbox-it-can-already-send-from.md), [ADR-300](adr-300-mailbox-triage-is-per-agent-and-starts-in-dry-run.md), [ADR-302](adr-302-mailbox-labels-name-the-reason-and-mail-is-never-deleted.md), [ADR-060](adr-060-cross-agent-event-routing.md), [ADR-230](adr-230-keel-is-the-one-node-agent.md), [ADR-249](adr-249-a-system-alert-reaches-a-person-once-after-agents-tried.md), [ADR-252](adr-252-one-notification-path-a-cause-makes-an-incident.md), [ADR-253](adr-253-an-ask-is-what-needs-a-person-needs-you-is-its-queue.md), [phase 0 verification](../working/inbox-triage-phase-0-verification.md)

## Context

Mailbox triage will see mail that belongs to a commissioned agent: source
control and CI, infrastructure alerts, security, billing, and further classes
the owner adds. The owner asked that each class have one owner, that Rivet be
the first owner, and that one incident be one issue in the owning repository.

He also asked that the handoff travel on the Axiom event bus with an ack
deadline, that each ticket re-route once and then escalate to him, and that
the issue tracker be the durable transport when the bus is in-process only.
Phase 0 found that the bus is in-process only. The condition in that sentence
holds today.

Two existing words collide with this request. [ADR-252](adr-252-one-notification-path-a-cause-makes-an-incident.md)
already uses *incident* for HERALD's grouping of notifications that share a
cause. [ADR-253](adr-253-an-ask-is-what-needs-a-person-needs-you-is-its-queue.md)
already uses *ask* for anything that needs a person. This decision keeps
those words and adds a third object for the cross-agent handoff.

[ADR-067](adr-067-herald-gateway-inbound.md) gives inbound chat classification
to TRIAGE. [ADR-230](adr-230-keel-is-the-one-node-agent.md) is accepted and
still has TRIAGE to fold into KEEL. Mailbox ownership is neither of those.

## Decision

**A problem class has one commissioned owner. A handoff is one ticket. The
durable copy of that ticket is one issue in the owning repository. The event
bus carries the same ticket only inside the process that published it.**

The registry maps a class to an agent. The first row is source control and
CI, owned by Rivet. Further rows (infrastructure, security, billing, and
others) are data. The core does not hard-code a class list beyond what the
registry file contains, and Phase 3 starts with Rivet's row only.

The ticket carries: a generated id (the caller does not invent it), the
problem class, the owning agent, the source account, the source item id, a
one-line summary, priority `P1` or `P2`, when it opened, the ack deadline,
how many times it has been re-routed, the state (`open`, `acked`,
`rerouted`, `escalated`), and the issue URL. A bus subject is recorded when
a subscriber in the same process received it. It is not required for the
ticket to exist.

The issue is the transport that reaches an agent in another process. The
label is `rivet:incident` on Rivet's issues. Another owner's label is that
owner's prefix plus `:incident`. Phase 3 opens the issue and stops at a
warning. It does not demand an ack.

Deadlines are configurable. The approved defaults are four business hours for
`P1` and 24 elapsed hours for `P2`. Business hours are the person's
configured weekday window in the digest timezone. An empty window does not
silently become a 24-hour clock: the ticket says the calendar is unset and
the deadline is not computed. `P2` does not use that window.

A ticket is re-routed once, to the registry's next owner for that class, or
back to the same owner with the miss recorded, when no next owner exists.
The second miss escalates. Escalation raises an ask ([ADR-253](adr-253-an-ask-is-what-needs-a-person-needs-you-is-its-queue.md))
for the person, delivered on the one notification path
([ADR-252](adr-252-one-notification-path-a-cause-makes-an-incident.md)).
Before that ask is raised, triage checks sent mail and the other systems the
config names, and drops the ticket when he has already handled it. The ask
includes the related items that check found.

The HERALD incident, when one is created because a person must be told, points
at the issue URL. The issue is not a second HERALD incident table.

## Options considered

- **Bus only.** The only transport in the tree delivers inside one Python
  process. A handoff that must reach Rivet in another process would vanish
  at the process boundary. The owner's condition for using the issue tracker
  is already true.
- **Call the GitHub issue an incident.** [ADR-252](adr-252-one-notification-path-a-cause-makes-an-incident.md)
  owns that noun. Using it again would make two desks. The issue stays a
  handoff ticket; HERALD's incident links to it.
- **Give the class to TRIAGE or to KEEL.** TRIAGE's inbound role is the
  gateway classifier, and KEEL owns the machine the node runs on. Rivet
  already owns landing and CI. The registry can name KEEL for a class later
  without making KEEL the mailbox reader.

## Consequences

- Phase 1 does not build the registry, the ticket, or the issue. The would-do
  file may name a problem class as a label proposal. It does not open an issue.
- Phase 3 is warn-only: create the issue, publish on the in-process bus when
  the publisher and the subscriber share a process, and do not escalate.
- Phase 4 adds the ack, the deadline, the single re-route, and the ask.
- `AgentBridge` is not the handoff path. It is not attached outside tests,
  and its job is to turn bus subjects into HERALD sends. Wiring it is a
  separate change under [ADR-060](adr-060-cross-agent-event-routing.md).
