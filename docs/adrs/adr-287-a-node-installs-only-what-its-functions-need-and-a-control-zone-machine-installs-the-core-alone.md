# ADR-287: A node installs only what its functions need, and a control-zone machine installs the core alone

**Status:** Draft (2026-11-25)
**Related:** [ADR-164](adr-164-a-node-declares-its-functions.md) (a node declares its functions), ADR-270 (a site declares its machines, zones and conduits), ADR-266 (one timeline), ADR-235 (the model registry core, host and worker protocol), ADR-163 (one journal), ADR-215 (deployment sizes), ADR-182 (never down from our own causes), `docs/specs/spec-embodied-surfaces.md` (the command path)

## Context

ADR-164 says a node declares its functions and the installer installs exactly those. ADR-270
says a machine in a control zone runs a narrowed case: one small signed image with a short
dependency list and no cluster.

The package does not allow either yet. A base install carries the database drivers, the
migration framework, the HTTP server, a vector column type and numpy, and a node expects a
database. Those are right for a node that holds the medallion or serves people. They are
wrong for a machine that reads instruments, steps a control law and may move an actuator:
every dependency there is trusted code beside the law, each is a source of timing jitter, and
each has to be reviewed under whatever rules the site applies to control software.

The first site with a control zone met this by writing its own package with no dependencies.
That package now holds a frame builder, a loop period, an envelope check, an authority gate, a
hash-chained journal and spool, an actuator interface, a model host, a registry lookup, a
status command and a hold command. None of it is specific to that site once the domain nouns
are removed, and all of it is what ADR-164 calls the `control` function and ADR-270 calls a
realtime processor. A second site would write it again.

There is a second cost. A machine with no platform installed has no platform command. Its
operators learn a set of scripts that exist nowhere else, the node cannot be asked what it is
by the same verbs as its neighbours, and a tool that installs or checks nodes cannot treat it
as one.

## Decision

1. **The platform is published as a core with no third-party dependencies, and one extra per
   function.** The core imports only the standard library. Each ADR-164 function names the
   dependencies it needs as an extra of its own (`data_platform`, `front_end`, `assistant`,
   `ingest`, and so on). The present distribution name keeps installing everything, so nothing
   that installs today changes.

2. **A node's install is the core plus the extras of its declared functions.** The installer
   resolves the extras from the node's function list (ADR-164) and the machine's role
   (ADR-270). It installs nothing a function did not ask for, and it reports the list.

3. **The core holds what every node needs to be a node, and what the `control` and `acquire`
   functions need to run with no dependencies:**

   | In the core | From |
   |---|---|
   | The command line, the node and machine declarations, the three layers of settings | ADR-164, ADR-270 |
   | The timeline: readings, frames, measured offsets and lag | ADR-266 |
   | The command path: a loop period, the envelope check, interlocks, the authority gate | spec-embodied-surfaces |
   | The journal lane and the hash-chained spool that carries it across a one-way conduit | ADR-163 |
   | The actuator interface, and the worker protocol's host side for a model | ADR-235 |
   | A registry snapshot: reading one, verifying it, looking a reference up | ADR-235 |
   | Status frames, and the verbs that read them | ADR-270 |
   | A roster of principals and the check of a name against it | the identity model |

   A function that needs more than the standard library is not in the core. A model's own
   environment is a worker's, outside the core by construction.

4. **A control-zone machine installs the core alone.** Its function set is `acquire` and
   `control`. It has the platform's command and its status, hold and declaration verbs. It has
   no database, no HTTP listener, no model and no agent. The image ADR-270 describes is this
   install, pinned by digest and verified with no network.

5. **The rule is enforced, not remembered.** A test fails if any module of the core imports
   outside the standard library and the core. A second test installs the core into an empty
   environment with no index and runs its verbs. A third installs each function's extra alone
   and fails if it pulls in a dependency another function declared and it did not.

6. **A consumer layer names its profiles and adds no function.** A profile is a named function
   set with the consumer's adapters and declarations. The platform does not name any consumer's
   profile.

7. **Stand-ins are part of the install.** For each outside thing a function binds to (a source,
   an actuator, a model, a registry), the core carries the interface and the setting that
   chooses what answers it, and an install can be shown to work with stand-ins before the real
   thing is connected. The emulators themselves may need more than the standard library; where
   they do, they are extras or their own packages, never core dependencies.

## Options considered

- **Each site writes its own dependency-free package.** It is what exists. It duplicates the
  command path per site, gives the machine no platform command, and leaves the review of
  control software to be done again for every copy.
- **Install the whole platform on the control machine.** It puts a database driver, an HTTP
  server and numerical libraries beside a control law, which ADR-270 rejected for a large node
  per site, and it makes every one of them control software for review.
- **Vendor the needed modules into the site's package at build time.** One source, but the
  machine still has no platform command, and what is installed no longer matches a released
  version of anything.
- **A second repository for the core.** It separates the core's release from the platform's,
  which helps a slow-moving control machine. It also splits the declaration, the timeline and
  the journal from the code that is tested against them every day. Not chosen now; it stays
  open if the core's cadence and the platform's pull apart.

## Consequences

- The dependency list moves from one base list to per-function extras. Every import of a
  third-party package in a module the core keeps has to move behind the function that needs
  it. This is the bulk of the work, and it is mechanical once the boundary is drawn.
- Extension discovery, the settings store and the command line must work with no database and
  no optional package present. Discovery that walks installed distributions has to stay
  bounded, as it already must on the slowest interpreter.
- The first site's package is the reference for the `control` function. Its modules move here
  with their tests, in an order that keeps that site running: the timeline first (it is
  already here), then the loop period and the command path, then the spool and journal lane,
  then the actuator interface and the model host, then status and hold.
- A control-zone machine becomes a node the installer, the node steward and the fleet view can
  address in a maintenance window, by the same verbs as any other.
- Code on a control path is reviewed under the strictest rules a site applies. Keeping it in
  one place means it is reviewed once.
- No release is cut for this alone. It lands behind the existing packaging until every
  function's extra is proven by the tests in decision 5.
- Follow-up: the journal lane's landing on the storage side (ADR-163), so that a control
  machine's records appear in the Log; and the offset exchange for machines that can both talk
  (ADR-266 decision 3).
