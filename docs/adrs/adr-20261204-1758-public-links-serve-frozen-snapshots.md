# ADR-20261204-1758: A public link to a chart, table or answer serves a frozen snapshot of public-labelled data, never a live read, and its anonymous viewers are counted, never identified

<!-- Filename: docs/adrs/adr-20261204-1758-public-links-serve-frozen-snapshots.md -->

**Status:** Proposed (2026-12-04). Not accepted; the owner decides (spec open question 1).
**Amends:** [ADR-263](adr-263-documents-and-agents-are-shared-by-drive-roles-an-agent-adds-invoker-and-a-run-acts-with-the-lesser-authority.md) D2 ("there is no Anyone with the link"), for the kinds `group` and `answer` only; documents, folders and agents are unchanged.
**Consistent with:** [ADR-209](adr-209-every-installation-is-a-site.md) D9 (the node never serves anyone anonymous; public data is published as snapshots), [ADR-20261202-2240](adr-20261202-2240-labels-are-automatic-public-unless-a-rule-or-a-person-tags-export-control-and-every-label-names-its-labeller.md) (every source carries a label and its labeller).
**Spec:** [spec-deep-links-and-sharing.md](../specs/spec-deep-links-and-sharing.md) §4 point 6, slice 6.

## Context

The owner asked (2026-12-04) that charts, tables and chat answers be shareable as public,
named people or the organization, and decided that anonymous viewers of a public link are
counted only. Two accepted decisions stand in the way of a public link as a live view: ADR-263 D2
has no "Anyone with the link", and ADR-209 D9 rejected anonymous reads from a site's node (many
nodes are on private networks, anonymous load competes with operations, and one mistaken grant
exposes live data). A link, once public, cannot be recalled from whoever saw it, so the choice is
hard to reverse.

## Decision

A chart group, table or answer may be given a **public link** only when all of these hold:
the site's `links.public` setting is on (a governed change, off by default); every gold object
its specs read is labelled public by the labeller (ADR-20261202-2240), checked at the moment of
publishing; and the sharer confirms on the one confirm card (DC-10).

Publishing freezes a **snapshot**: the drawn SVG, the data as CSV, the provenance (sources,
labels and their labellers, gold objects, window) and the as-of time. The snapshot is served from
the site's publication surface (ADR-209 D9's target, or the public site), never by a live read
from the node. It does not update; publishing again makes a new snapshot under the same link.
Revoking stops serving it at once.

An anonymous open increments a per-link, per-day counter and records nothing else: no address,
user agent, cookie, referrer or fingerprint, and the serving route does not log the client
address beside the link. A signed-in open of any link is recorded by name.

## Options considered

- **A live public view from the node** (an anonymous grant on the object). Lost: it reverses
  ADR-209 D9 and exposes the node to anonymous load and to a mistaken grant on live data.
  Revisit only with ADR-209's deferred public edge node.
- **No public links** (ADR-263 D2 unchanged). Lost: the owner asked for public, and a frozen
  snapshot of public-labelled data carries none of D2's risks.
- **Public = "anyone signed in"** (the Charts page's current wording). Lost: that is Everyone at
  the site, already offered; it is not what "public" means to a reader.

## Consequences

- A public link never shows anything the labeller did not call public, and never touches the
  node at view time.
- A public chart is a picture of a moment; the page says so ("Snapshot, as of 4 Dec 14:15").
- The publication surface must serve snapshots and keep a counter without request logs carrying
  client addresses; where it is a third-party store, its own logs are outside this guarantee and
  the site's notice says so.
- Follow-up: the `links.public` site setting, the snapshot writer, the counter, slice 6 of the
  spec.
