# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Which landing broke main, found by running the failing tests, and what may be taken off main.

``auto_revert`` judges a red commit from what CI already said. When that is not enough (several
landings since the last green head, a failing test that touches nothing the merge changed, a
commit that is itself a revert) it used to ask a person. This settles it with evidence instead:

* ``landings_between`` groups the first-parent commits since the last green head into landings.
  A commit that was never a head of main (one push carried several commits) belongs to the
  landing whose head came next; a commit whose run a newer push cancelled is a landing of its own.
* ``investigate`` runs only the failing tests, first on the last green head (a test that fails
  there is not this range's doing: an outage, a dependency release, the clock, a flake), then on
  main's head, then by bisection, trying the landing static evidence points at first. It then
  reverts the culprits in a scratch tree and runs the tests again. Nothing here writes to a forge.
* ``protected`` names what is never reverted, whatever the evidence says.

``investigate`` takes a ``Prober``; ``probe.GitProber`` is the real one. Every probe is counted
against a cap, and a cap that is reached is an answer ("not settled"), never a guess.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

PASS = "pass"
FAIL = "fail"
#: The test does not exist at that commit, so it cannot be failing there.
ABSENT = "absent"

#: A trailer on every commit RIVET makes to take a landing off main: how reverts are counted.
TRAILER = "Auto-Revert-Of:"


class ProbeError(RuntimeError):
    """A probe could not run, or the cap was reached. Nothing is concluded from it."""


class RevertConflict(ProbeError):
    """The landings do not revert cleanly from main's head."""


@dataclass(frozen=True)
class RestoreConfig:
    """``[main_restore]`` in the lander TOML. The defaults suit a repository without the table."""

    #: Settle an unclear red by running the failing tests. Off: a person is asked, as before.
    probe: bool = True
    #: Main red this long with no repair on the way: restore the last green state.
    after_minutes: int = 60
    #: A repair that is green or running holds the restore back this much longer, once.
    repair_grace_minutes: int = 60
    #: Commits RIVET may make to restore main in one incident (one red spell since a green head).
    max_reverts: int = 2
    #: Caps on one investigation: how many times tests are run, for how long, and how many tests.
    probe_max_runs: int = 10
    probe_max_minutes: int = 25
    probe_max_tests: int = 40
    #: A command run from the checkout before the tests of each commit, with ``RIVET_PROBE_TREE`` set to
    #: the scratch tree (install what it needs, empty a database). Empty: none.
    probe_prepare: str = ""
    #: The workflow the watch starts when main stays red past ``after_minutes``. Empty: none.
    workflow: str = "loop-auto-revert.yml"
    #: Paths that are never taken off main once a release carries them.
    migrations: tuple[str, ...] = (r"(^|/)migrations?/", r"(^|/)alembic/", r"\.sql$")
    #: Labels of the issue that keeps reverted work from being lost.
    reland_labels: tuple[str, ...] = ("reverted-work",)


def parse_restore(data: dict) -> RestoreConfig:
    from axiom.extensions.builtins.release.lander.loop_guard import LanderRefused

    table = data.get("main_restore") or {}
    if not isinstance(table, dict):
        raise LanderRefused("main_restore must be a table")
    base = RestoreConfig()
    lows = {"after_minutes": 0, "repair_grace_minutes": 0, "max_reverts": 0}
    values: dict[str, Any] = {}
    for key, default in asdict(base).items():
        raw = table.get(key, default)
        if isinstance(default, bool):
            ok = isinstance(raw, bool)
        elif isinstance(default, int):
            ok = isinstance(raw, int) and not isinstance(raw, bool) and raw >= lows.get(key, 1)
        elif isinstance(default, tuple):
            ok = isinstance(raw, (list, tuple)) and all(isinstance(item, str) for item in raw)
            raw = tuple(raw) if ok else raw
        else:
            ok = isinstance(raw, str)
        if not ok:
            raise LanderRefused(f"main_restore.{key} is not valid: {raw!r}")
        values[key] = raw
    unknown = sorted(set(table) - set(values))
    if unknown:
        raise LanderRefused(f"main_restore has unknown keys: {', '.join(unknown)}")
    for pattern in values["migrations"]:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise LanderRefused(
                f"main_restore.migrations: {pattern!r} is not a pattern ({exc})"
            ) from exc
    return RestoreConfig(**values)


# -- landings ---------------------------------------------------------------------------


@dataclass
class Landing:
    """One landing on main: its head, and the first-parent commits it brought, oldest first."""

    head: str
    commits: list[dict] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    #: ``failure``, ``success`` or empty when no run of its own finished.
    verdict: str = ""

    @property
    def subject(self) -> str:
        text = str(self.commits[-1].get("message") or "").strip() if self.commits else ""
        return text.splitlines()[0] if text else ""

    @property
    def message(self) -> str:
        return "\n".join(str(c.get("message") or "") for c in self.commits)

    @property
    def pull(self) -> int:
        # Imported here: the lander reads ci_health's config, which reads this module's.
        from axiom.extensions.builtins.release.lander.decisions import pull_number_from_subject

        return pull_number_from_subject(self.subject)

    def name(self) -> str:
        return f"#{self.pull} ({self.head[:10]})" if self.pull else self.head[:10]


def landings_between(
    commits: Sequence[dict], verdict_of: Callable[[str], str | None]
) -> list[Landing]:
    """Group first-parent ``commits`` (oldest first) into landings.

    ``verdict_of`` answers ``None`` for a commit no run was ever recorded for. Such a commit that names
    no pull request was pushed together with later ones and main never pointed at it.
    """
    out: list[Landing] = []
    held: list[dict] = []
    for index, commit in enumerate(commits):
        held.append(commit)
        sha = str(commit.get("sha") or "")
        verdict = verdict_of(sha)
        landing = Landing(sha, held, verdict=verdict or "")
        if verdict is None and not landing.pull and index < len(commits) - 1:
            continue
        out.append(landing)
        held = []
    return out


def reverts_made(landings: Sequence[Landing]) -> int:
    """How many commits in the range are RIVET's own reverts."""
    return sum(
        1
        for landing in landings
        for commit in landing.commits
        if TRAILER in str(commit.get("message") or "")
    )


class Tags(Protocol):
    def at(self, sha: str) -> str:
        """The version tag on this very commit; empty when there is none or it cannot be read."""

    def carried(self, sha: str) -> bool | None:
        """Whether a version tag contains the commit. ``None``: cannot tell."""


def protected(
    landing: Landing,
    config: RestoreConfig,
    *,
    release_prefixes: Sequence[str],
    tags: Tags,
) -> str:
    """Why ``landing`` may not be taken off main; empty when it may.

    A release is never reverted. A migration is applied by the nodes that install a release, so one that
    no version tag carries has not been applied by any; "cannot tell" counts as applied.
    """
    for commit in landing.commits:
        named = tags.at(str(commit.get("sha") or ""))
        if named:
            return f"{landing.name()} is released as {named}"
        subject = str(commit.get("message") or "").strip().splitlines()[:1]
        branch = (
            re.match(r"Merge pull request #\d+ from [^/\s]+/(\S+)", subject[0]) if subject else None
        )
        if branch and branch.group(1).startswith(tuple(release_prefixes)):
            return f"{landing.name()} is a release"
    hit = next(
        (path for path in landing.files if any(re.search(p, path) for p in config.migrations)), ""
    )
    if hit and tags.carried(landing.head) is not False:
        return f"{landing.name()} carries a database migration that may already be applied ({hit})"
    return ""


# -- the investigation -----------------------------------------------------------------------


class Prober(Protocol):
    def at(self, sha: str, tests: Sequence[str]) -> dict[str, str]:
        """Each test's outcome at ``sha``: ``pass``, ``fail`` or ``absent``."""

    def reverted(
        self, head: str, commits: Sequence[tuple[str, int | None]], tests: Sequence[str]
    ) -> dict[str, str]:
        """The same with ``commits`` (newest first, each with its mainline) reverted on top of ``head``."""


@dataclass
class Plan:
    repo: str
    green: str
    #: Main's head when the plan was made. A result for another head is not used.
    head: str
    landings: list[dict]  # {"head": sha, "commits": [[sha, mainline or None], ...]}, oldest first
    tests: list[str]
    #: Landings static evidence points at (indexes into ``landings``), tried first.
    suspects: list[int] = field(default_factory=list)
    max_runs: int = 10
    max_minutes: int = 25
    prepare: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Findings:
    green: str = ""
    head: str = ""
    tests: list[str] = field(default_factory=list)
    #: Tests that also fail on the last green head: not this range's doing.
    not_ours: list[str] = field(default_factory=list)
    #: True once some failing test was seen to pass on the last green head.
    green_passes: bool = False
    #: True when every other failing test passes on main's head when run alone.
    head_passes: bool = False
    #: test -> index of the landing that broke it.
    culprits: dict[str, int] = field(default_factory=dict)
    #: The tests pass once the culprits are reverted from main's head.
    proven: bool = False
    #: Why the culprits were not found or not proven; empty when they were.
    unsettled: str = ""
    runs: int = 0
    seconds: float = 0.0
    trail: list[str] = field(default_factory=list)

    @property
    def ours(self) -> list[str]:
        return [t for t in self.tests if t not in self.not_ours]

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> Findings:
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        found = cls(**known)
        found.culprits = {str(k): int(v) for k, v in dict(found.culprits).items()}
        return found


class _Counted:
    """Runs probes against the cap and remembers each commit's outcomes."""

    def __init__(self, prober: Prober, plan: Plan, findings: Findings) -> None:
        self.prober, self.plan, self.findings = prober, plan, findings
        self.seen: dict[str, dict[str, str]] = {}

    def spend(self, what: str, run: Callable[[], dict[str, str]]) -> dict[str, str]:
        if self.findings.runs >= self.plan.max_runs:
            raise ProbeError(
                f"the cap of {self.plan.max_runs} probe runs was reached before {what}"
            )
        self.findings.runs += 1
        out = run()
        failed = sum(1 for state in out.values() if state == FAIL)
        self.findings.trail.append(f"{what}: {failed} of {len(out)} failing test(s) fail")
        return out

    def at(self, sha: str, tests: Sequence[str], what: str) -> dict[str, str]:
        if sha not in self.seen:
            self.seen[sha] = self.spend(f"{what} {sha[:10]}", lambda: self.prober.at(sha, tests))
        return self.seen[sha]


def _break_point(probes: _Counted, plan: Plan, test: str, tests: Sequence[str]) -> int:
    """The landing after which ``test`` starts to fail.

    ``low`` always passes and ``high`` always fails, so the answer is a real pass-to-fail step. It is
    not always the last one: a test broken, mended and broken again has two (``_last_break``).
    """
    heads = [plan.green, *(str(row["head"]) for row in plan.landings)]
    low, high = 0, len(heads) - 1

    def fails(position: int) -> bool:
        return probes.at(heads[position], tests, "at").get(test) == FAIL

    for suspect in sorted(plan.suspects, reverse=True):
        # Landing i takes main from position i to position i + 1.
        for position in (suspect + 1, suspect):
            if low < position < high:
                if fails(position):
                    high = position
                else:
                    low = position
    while high - low > 1:
        middle = (low + high) // 2
        if fails(middle):
            high = middle
        else:
            low = middle
    return high - 1


def _last_break(probes: _Counted, plan: Plan, test: str, tests: Sequence[str]) -> int:
    """The newest landing after which ``test`` starts to fail: one step back from main's head at a time."""
    position = len(plan.landings) - 1
    while (
        position
        and probes.at(str(plan.landings[position - 1]["head"]), tests, "at").get(test) == FAIL
    ):
        position -= 1
    return position


def _prove(probes: _Counted, plan: Plan, findings: Findings) -> list[str]:
    """Check the culprits; returns the tests that still fail without them, and sets ``proven``."""
    chosen, ours = sorted(set(findings.culprits.values()), reverse=True), findings.ours
    findings.proven, findings.unsettled = False, ""
    # The step is a pass, then a fail. The pass is run twice: a flaky test shows itself here.
    for index in chosen:
        parent = str(plan.landings[index - 1]["head"]) if index else plan.green
        again = probes.spend(
            f"again at {parent[:10]}", lambda sha=parent: probes.prober.at(sha, ours)
        )
        flaky = [t for t, at in findings.culprits.items() if at == index and again.get(t) == FAIL]
        if flaky:
            findings.unsettled = "passes and fails on the same commit: " + ", ".join(flaky)
            return []
    commits = [
        (str(sha), mainline)
        for index in chosen
        for sha, mainline in reversed(plan.landings[index]["commits"])
    ]
    after = probes.spend(
        f"main's head without {len(chosen)} landing(s)",
        lambda: probes.prober.reverted(plan.head, commits, ours),
    )
    left = [t for t in ours if after.get(t) == FAIL]
    findings.proven = not left
    if left:
        findings.unsettled = "still fails with the culprits reverted: " + ", ".join(left)
    return left


def investigate(plan: Plan, prober: Prober) -> Findings:
    """Find the landings that broke ``plan.tests`` and prove that reverting them mends main."""
    findings = Findings(green=plan.green, head=plan.head, tests=list(plan.tests))
    probes = _Counted(prober, plan, findings)
    try:
        before = probes.at(plan.green, plan.tests, "the last green head")
        findings.not_ours = [t for t in plan.tests if before.get(t) == FAIL]
        ours = findings.ours
        if not ours:
            return findings
        findings.green_passes = True
        now = probes.at(plan.head, ours, "main's head")
        failing = [t for t in ours if now.get(t) == FAIL]
        if not failing:
            findings.head_passes = True
            return findings
        for test in failing:
            findings.culprits[test] = _break_point(probes, plan, test, ours)
        left = [t for t in _prove(probes, plan, findings) if t in findings.culprits]
        if left:
            newer = {t: _last_break(probes, plan, t, ours) for t in left}
            if any(findings.culprits[t] != at for t, at in newer.items()):
                findings.culprits.update(newer)
                _prove(probes, plan, findings)
    except ProbeError as exc:
        findings.proven, findings.unsettled = False, str(exc)
    return findings


__all__ = [
    "ABSENT",
    "FAIL",
    "PASS",
    "TRAILER",
    "Findings",
    "Landing",
    "Plan",
    "ProbeError",
    "Prober",
    "RestoreConfig",
    "RevertConflict",
    "Tags",
    "investigate",
    "landings_between",
    "parse_restore",
    "protected",
    "reverts_made",
]
