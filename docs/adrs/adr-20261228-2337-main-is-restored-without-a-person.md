# ADR-20261228-2337: A red main is put back by evidence and a time limit, not by a person

**Status:** Proposed (2026-12-28).
**Amends:** ADR-257 D6. "A revert of a revert needs a person" is replaced by D4 below; the rest of D6 stands.
**Related:** ADR-257 D7 (irreversible steps), [release spec](../../src/axiom/extensions/builtins/release/docs/specs/spec.md) §Automatic revert, #2392, #2601

## Context

RIVET reverted a commit only when it was the single landing since the last green head
and a rule could tie a failing test to its files. Everything else was given to a person.
Thirteen red mains were recorded: four were reverted, nine waited for someone. In five of the
nine the evidence was there and nobody had looked at it: running the failing tests on the
candidate landings names the culprit. One was caused by no landing, one was never
explained because its logs could not be read, one was a platform race, and one was a revert that crossed a repair already on main.

A red main stops every workstream, so waiting costs more than a revert, which an ordinary
commit undoes.

## Decision

- **D1. The failing tests are the judge.** When continuous integration alone does not
  name one landing, only the failing tests are run: on the last green head, on main's
  head, on the candidates (evidence first, then by halves), and with the culprit
  reverted. A culprit is reverted when its step goes from pass to fail, the pass
  repeats, and main passes without it. Runs, minutes and tests are capped.

- **D2. There is a time limit.** When main is still red after `after_minutes` and the
  culprit is not settled, every landing since the last green head is reverted in one
  commit. It is pushed only if its files are exactly those of the green commit. A pull
  request labelled `fixes-main` whose checks pass or run holds this back for
  `repair_grace_minutes`, once.

- **D3. A failure the last green head shares is nobody's commit.** It is an outage, a
  dependency, the date or a flaky test. Nothing is reverted, and it is written on main's
  one incident.

- **D4. A red revert is judged like any other landing,** with the tests and never on
  static evidence alone. RIVET makes at most `max_reverts` commits in one red spell, so
  it cannot loop.

- **D5. Some things are never taken off main by RIVET:** a tagged commit or a release merge, a
  database migration that a version tag carries (or when that cannot be told), and
  anything while the release lock is held. `AXIOM_LANDER_KILL=1` stops it all. Nothing
  is ever force-pushed.

- **D6. A person is asked once, last, with one recommended action.** What is left: no
  failing test can be named, the culprit is protected, there is no green head to compare
  with, the cap is reached, the tests could not be run before the time limit and its
  grace, or the push is refused.

- **D7. Reverted work is kept.** One issue lists every landing taken off with the command
  to land it again, its authors are assigned, and each pull request is told.

- **D8. Main's own code never runs beside a write token.** The tests run in a job that
  holds no secret and can only read; a second job checks every limit again and acts.

## Consequences

- Good landings can be taken off main with a bad one when the culprit cannot be found in
  time. They come back by one command each. This is the price of a limit on how long
  everyone waits.
- The watch runs hourly, so a restore comes up to an hour after the limit.
- One investigation costs one job of at most 40 minutes, instead of a full test run per
  candidate.
- A pull request wrongly labelled `fixes-main` can hold a restore back, for the grace only.

## Alternatives considered

- **Re-run the whole suite per candidate.** The same answer at ten or more times the cost.
- **Always restore at once.** Fast, and it throws away good work whenever the culprit
  could have been named in minutes. It also reverts for outages.
- **Test every landing before it lands (a merge queue).** It prevents most of these cases
  and is not replaced by this; a failure from outside the repository still needs D3.
