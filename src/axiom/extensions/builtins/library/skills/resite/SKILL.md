---
name: library.resite
description: Move Library items filed under a sign-in authority, read as if it were a site, to this node's home site and the corpus chat reads. A dry run unless apply.
---

# library.resite

A handle's context is where its holder signs in, and a web gate names its own
authority there. Before the Library checked that a context names a site this node
knows, such a person filed as a tenant called after the authority, so their
site-visible uploads went to a corpus no conversation reads. This lists those items
(and, with `apply`, moves them) to the home site and its corpus, and re-indexes them.

Expand-only: rows are re-pointed, derived files are copied, the stored bytes stay
where they are. An item with an export-control review chain is listed under `left`
and not moved, because that chain is sealed per site.

Risk: `reversible-write`.

## Inputs

- `apply`: `true` to move the items; anything else is a dry run.
