---
name: library.index_pending
description: The Library's index pass: every filed item whose index a missing or read-only retrieval store blocked is indexed once the store works, with no restart.
---

# library.index_pending

An item whose pipeline finished but whose index could not run is `blocked`, and its
reason says why and what fixes it: no retrieval store configured, or a store whose
role may not change its schema (a read-only role). The node runs this pass every ten
minutes (`library_index_pending` schedule), and every upload or re-extraction that
indexes runs it too, so fixing the store is enough: nobody restarts the node or
uploads again. Held and unlabelled items stay as their gates leave them.

Risk: `reversible-write`.

## Inputs

None.
