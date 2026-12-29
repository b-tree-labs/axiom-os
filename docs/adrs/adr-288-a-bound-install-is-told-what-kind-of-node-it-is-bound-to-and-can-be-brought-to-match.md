# ADR-288: A bound install is told what kind of node it is bound to, and can be brought to match

**Status:** Draft (2026-11-25)
**Related:** ADR-207 (one serving mode; rule 7, the node tells the client what it needs), [ADR-195](adr-195-a-node-has-a-binding-and-a-sandbox.md) (a node has a binding and a sandbox), [ADR-164](adr-164-a-node-declares-its-functions.md) (functions), ADR-179 (a remote node updates by approval and swaps with rollback), ADR-044 (extension distribution), ADR-254 (the features switchboard), ADR-287 (a node installs only what its functions need)

## Context

A person binds an install on their own computer to a site's node. Two things can differ
between the two machines, and the platform handles only one.

**The node lacks something the client wants, or the client is too old.** This is handled
(ADR-207 rule 7, `infra/node_compat`). The node advertises the oldest client it accepts and the
capabilities it serves, read off the routes it mounted. The client checks once a day, says once
what to do, and switches off a read the node does not serve while everything else keeps working.

**The client lacks what the node's kind would give it.** This is not handled. The node's
advertisement lists eight capabilities and nothing else: not the product layered on the
platform, not its extensions, not the site's configuration. A bare platform install bound to a
product's site node can read the site's data through the generic door, and has none of the
product's verbs, tools, pages or the site's names, flags and personas. Nothing fails and nothing
says so. A missing extension has no commands to refuse with; it is simply not there, and to a
person or an assistant that looks the same as "this site has nothing of that kind".

An install set up from the site's own repository at its pinned versions has everything. So the
gap is felt by exactly the people least able to see it: a new colleague, a visitor from another
site, someone who installed the platform and bound.

## Decision

1. **A node says what kind it is.** Beside its capabilities, a node advertises a **client
   manifest**: the product distribution and version it runs, the extensions a client of this
   site is expected to have (each with a version range and whether it is required or optional),
   a digest of the site's client-side configuration and the door that serves it, and the
   persona sets the site defines. The manifest names things. It carries no code.

2. **Bind and status compare, and say the difference in words.** For each entry: present and
   matching, present and older, present and newer, or missing, with the command that fixes it.
   A missing required entry is a warning on every status until it is fixed or declined. The
   comparison runs on bind, on status, and at most once a day otherwise, with the same cache and
   the same never-blocks rule as the existing client check.

3. **A verb the node's kind has and this install lacks answers, and says where it is.** The
   manifest lists the verbs each extension brings. Asked for one that is not installed, the
   install answers "not installed here; this site's node has it; install it with ...". Absence
   never looks like emptiness, to a person or to an assistant.

4. **An install can be brought to match, by approval.** `bind` offers it and a `match` verb
   does it later: it shows a plan (what would be installed or upgraded, to which pinned
   versions, from which index, and which configuration would be fetched), and applies it only
   when approved, with the plan's hash, as an update is (ADR-179). It installs into an
   environment of its own for that binding, keeps the previous one, and can be rolled back. So
   a person can go from the platform alone to a product's node, or from a product's node to a
   site's, on bind, when the packages can be reached.

5. **Matching is never silent, never a downgrade in place, and never required to read.** When
   matching is not possible (no index can be reached, a package is not allowed on this
   computer, the platform does not fit), the reads that work keep working and the report lists
   what is missing and why it cannot be fetched.

6. **Versions are settled at bind, in both directions.** Today only the node states a floor
   (the oldest client it accepts). Each side now states a range: the node the API levels it
   serves, the client the API levels it speaks. Bind compares them before anything else and
   ends in one of four ways, each said in words:

   | The two sides | What bind does |
   |---|---|
   | The ranges overlap | Binds at the highest level both have. Features above that level are listed as off, with which side lacks them |
   | The client is older than the node accepts | Does not bind. Says the version needed and offers to match (decision 4) |
   | The node is older than the client speaks | Does not bind with this environment. Offers an environment at the node's version beside the present one, which stays untouched. The client is never downgraded in place |
   | No index can supply the version needed | Does not bind. Says which version of which package is needed and that it could not be fetched |

   A binding that worked and stops overlapping, because either side was updated, is found by
   the daily check and reported the same way. Reads that both sides still speak keep working
   until the person acts.

7. **One binding, one environment.** An install bound to more than one site keeps an
   environment and a database for each, and says which one it is running as. Matching one never
   changes another.

8. **What must hold is enforced by the node.** A client that has not matched may lack the
   site's wording and conventions. Access, labels and release rules are decided at the node's
   door for every caller, matched or not. The manifest is presentation and convenience, never
   the control.

9. **Packages come from where packages come from.** The manifest is trusted as far as the
   binding's key. It never widens the indexes an install may use and never supplies a URL to
   fetch code from. What is installed is resolved at pinned versions and hashes from the
   install's own allowed sources, as any install is.

10. **Between federated nodes the same advertisement is exchanged, and nothing is installed.**
    Two nodes that federate are peers, not a client and its node. Each advertises its kind, its
    API range and its capabilities to the other, and the pair uses the highest level both
    have. An exchange one side cannot take part in is refused with the reason, and the rest of
    the federation carries on. Three things differ from a bound install:

    - **No peer changes what another node runs.** There is no match between nodes. A node is
      updated by its own operator, by approval (ADR-179). A peer's manifest can tell that
      operator what would be needed to take part in an exchange, and no more.
    - **Kinds may differ on purpose.** A node of one product can federate with a node of
      another, or with the platform alone. What crosses is what both declare, at the level both
      speak, under the rules the federation's governor sets for what may cross at all.
    - **Skew across more than two nodes is per pair.** A federation is not held to its oldest
      member. Each pair settles its own level, and a view across the federation says, for each
      member, which exchanges it takes part in and which it is too old or too new for.

    An install bound to a node that federates sees its own node's kind, not the peers'. What
    reaches it from a peer reaches it through its node, already settled.

11. **Where a site has several kinds of machine, an install can run as one of them.** A site
    declares its machines and their roles (ADR-270). The manifest lists those roles, with the
    functions and configuration of each. A local install may then be asked to **run as** a
    role: it takes that machine's function set and configuration, and a stand-in for
    everything that machine binds to that the local install cannot reach. This is how a
    person develops against, rehearses or demonstrates one machine of a site without it.

    Running as a role is a second choice beside the persona, not a replacement for it: the
    persona says who is at the keyboard and what they are shown, the role says which of the
    site's machines the install is standing in for.

    **There is always a default, and it is the one that stands in for nothing.** An install
    that is not told what to run as runs as an ordinary bound node: it reads the site through
    its binding and emulates no machine. The persona defaults to what the site has granted the
    signed-in person, and to a reader where it has granted nothing. A site may name a
    different default role for each persona in its manifest. Running as a machine is always
    asked for, by the person or by a persona's declared default, and the status says which
    of the two it was.

    **A person can switch, as far as their access allows.** Changing persona or role is one
    command, with no reinstall. What a person may switch to is what the site has granted them:
    the manifest says which personas and which roles each granted role opens, and a switch
    outside that is refused with the reason and who can grant it. A switch is recorded, with
    who made it and from what to what. It moves to that combination's own environment and
    database, and carries nothing across: no key, no session and no data from the mode left.
    The status always shows the persona and the role in force. Where the site has changed what
    a person is granted, the next check finds it, and a mode no longer allowed is left for the
    default.

    Three rules keep a rehearsal from being taken for the machine:

    - **It says so everywhere.** Every status line, record and page of an install running as a
      role is marked as a rehearsal of that role, with what is stood in for.
    - **It is never on the site's conduits.** It is given none of that machine's keys, joins
      none of its one-way paths, and cannot reach a control zone. A stand-in answers in place of
      each.
    - **Its records are its own.** What it writes is kept locally and labelled a rehearsal. It
      is never landed as the site's record, and a site refuses a record so labelled.

## Options considered

- **Leave it.** The cost is the quiet failure above: a wrong answer from a missing tool, given
  with confidence.
- **Refuse to bind unless the install matches.** It is the safest reading and the least useful:
  a person who only wants to read a site's data would have to install a product first, and a
  person who cannot install it could not bind at all.
- **Match automatically on bind.** It changes what is installed on a person's computer without
  asking, and it makes the node able to cause installs on its clients, which is a supply-chain
  path the platform has otherwise kept closed.
- **Have the node send its extensions' code.** One step, and it turns every node into a package
  source with none of an index's controls.

## Consequences

- The version read grows. A node must be able to state its product, its site's client
  expectations and its configuration digest, which today live in a site's repository and its
  pins.
- An extension's manifest must list its verbs in a form the node can republish, so that an
  install without it can answer for them.
- The install path gains an environment per binding. Local modes that today share one
  environment and bleed into each other get the separation they need.
- A site decides what is required and what is optional for a client, and what a client may be
  offered at all. A package that may not leave the site is never listed as installable.
- Every release states the API levels it speaks and serves, and a test fails a release that
  drops a level without saying so. The range kept is a policy: how many releases back a node
  and a client are expected to meet.
- A federation's view gains a column per pair: the level settled, and what is off.
- An assistant reading a bound install's tool list sees the missing tools as missing, with a
  reason, and can say so.
- Each role needs its stand-ins to exist before it can be run as. A role with no stand-in for
  something it binds to says which, and does not start.
- Follow-up: persona sets as named subsets of the manifest; the site's client-side
  configuration served through the binding; the same comparison in the web app's binding report.
