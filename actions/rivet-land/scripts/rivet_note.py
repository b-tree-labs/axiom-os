# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The text of RIVET's one note on a pull request: honest, current, and deep-linked.

Pure functions over a ``Facts`` record, so every claim is testable without the forge. A
note says "RIVET is handling this" only when RIVET did something in the last 24 hours;
it says when it was written; an open note older than two hours is rewritten even when
its verdict is unchanged; a merged or closed pull request's note is finalised once; and
every check and next step is a link to the exact page. Standard library only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

#: An open note older than this is rewritten even when nothing about the verdict changed.
STALE_AFTER = timedelta(hours=2)
#: A RIVET action older than this is not evidence that RIVET is handling the pull request.
RECENT_ACTION = timedelta(hours=24)

_RUN = re.compile(r"^(https://github\.com/[^/]+/[^/]+/actions/runs/\d+)")


@dataclass(frozen=True)
class Check:
    name: str
    url: str


@dataclass(frozen=True)
class Action:
    at: datetime
    what: str
    url: str = ""


@dataclass(frozen=True)
class Facts:
    repo: str
    number: int
    now: datetime
    state: str = "open"  # open | merged | closed
    run_url: str = ""
    failing: list = field(default_factory=list)
    passed: int = 0
    running: int = 0
    last_action: Action | None = None
    merged_at: datetime | None = None
    merged_by: str = ""
    merge_sha: str = ""
    #: Set when the required checks have no run that counts (#2354): the plain sentence and
    #: the exact fix, from the lander's report.
    tests_not_run: str = ""
    tests_not_run_fix: str = ""


def terminal_key(state: str) -> str:
    return f"final-{state}"


def honest_state(group: str, facts: Facts) -> str:
    """The verdict's state, except that "RIVET is handling" needs evidence."""
    if group != "rivet":
        return group
    act = facts.last_action
    if act is not None and facts.now - act.at <= RECENT_ACTION:
        return "rivet"
    return "stalled"


def needs_rewrite(*, existing_key: str, new_key: str, updated_at: datetime, now: datetime, state: str) -> bool:
    """Whether to write the note again. A finished note is written once; an open one
    is rewritten when its verdict changed or when it is more than two hours old."""
    if state in {"merged", "closed"}:
        return existing_key != terminal_key(state)
    if existing_key != new_key:
        return True
    return now - updated_at > STALE_AFTER


def ago(then: datetime, now: datetime) -> str:
    seconds = max(int((now - then).total_seconds()), 0)
    if seconds < 90:
        return "just now"
    if seconds < 5400:
        return f"{round(seconds / 60)} min ago"
    if seconds < 172800:
        return f"{round(seconds / 3600)} h ago"
    return f"{round(seconds / 86400)} days ago"


def stamp(when: datetime) -> str:
    return when.strftime("%Y-%m-%d %H:%M UTC")


def _pr(facts: Facts, number: int | str = "") -> str:
    base = f"https://github.com/{facts.repo}/pull/"
    return f"{base}{number or facts.number}"


def _run_of(facts: Facts) -> str:
    for check in facts.failing:
        found = _RUN.match(check.url or "")
        if found:
            return found.group(1)
    return ""


def _link_prs(text: str, facts: Facts) -> str:
    return re.sub(r"(?<![\w/\[])#(\d+)\b", lambda m: f"[#{m.group(1)}]({_pr(facts, m.group(1))})", text)


#: What leads the note: a colour a person reads before the words. Plain text on purpose. The
#: note was led by an image kept in the repository, and in a private repository that is a large
#: broken box wherever GitHub's sign-in does not reach.
MARKS = {"lands": "🟢", "checks": "🔵", "rivet": "🔵", "stalled": "🔴", "failing": "🔴", "person": "🟡",
         "held": "🟡", "author": "⚪", "superseded": "⚪", "closed": "⚪", "merged": "🟣"}


def failing_links(failing) -> str:
    return ", ".join(f"[{c.name}]({c.url})" if c.url else c.name for c in failing)


def counts(facts: Facts) -> str:
    """How the checks stand. Empty when a pass count would mislead (#2354)."""
    if facts.tests_not_run:
        return ""
    said = ((facts.passed, "passed"), (len(facts.failing), "failing"), (facts.running, "running"))
    return ", ".join(f"{n} {word}" for n, word in said if n)


def compose(state: str, headline: str, facts: Facts, *, why: str = "", who: str = "", steps=()) -> str:
    """The one layout of every RIVET note: what is true, why, and what a person does, if anything.

    A line that would say "nothing" is left out.
    """
    lines = _not_run_lines(facts) + [f"{MARKS.get(state, '⚪')} **{headline}**", ""]
    if facts.failing:
        lines += [f"**Failing:** {failing_links(facts.failing)}", ""]
    if why:
        lines += [_link_prs(why, facts), ""]
    steps = [_link_prs(step, facts) for step in steps if step]
    lead = f"**Next, {who}:**" if who not in {"nobody", "RIVET", ""} else "**Next:**"
    if len(steps) == 1:
        lines += [f"{lead} {steps[0]}", ""]
    elif steps:
        lines += [lead, *(f"- {step}" for step in steps), ""]
    return "\n".join([*lines, _footer(facts)]) + "\n"


def without_time(body: str) -> str:
    """A note's text without when it was written, to tell whether it still says the same."""
    return re.sub(r"<sub>.*?</sub>", "", body or "", flags=re.S).strip()


def _not_run_lines(facts: Facts) -> list[str]:
    """A caution above everything, so a person approving sees that no test ran."""
    if not facts.tests_not_run:
        return []
    fix = f" **Fix:** {facts.tests_not_run_fix}" if facts.tests_not_run_fix else ""
    said = facts.tests_not_run.removeprefix("tests: not run. ")
    return ["> [!CAUTION]", f"> **tests: not run.** {said}{fix}", ""]


def _footer(facts: Facts) -> str:
    bits = ["RIVET"]
    if facts.state == "open" and counts(facts):
        bits.append(f"[{counts(facts)}]({_pr(facts)}/checks)")
    bits.append(f"as of {stamp(facts.now)}")
    if facts.run_url:
        bits.append(f"[lander run]({facts.run_url})")
    return "<sub>" + " · ".join(bits) + "</sub>"


def _state_text(state: str, facts: Facts) -> tuple[str, str, list[str]]:
    """(headline, who acts next, next steps). No steps when nobody has to do anything."""
    run = _run_of(facts)
    merge_box = f"[the merge box]({_pr(facts)}#partial-pull-merging)"
    rerun = f"[re-run the failed jobs]({run})" if run else f"[open the checks]({_pr(facts)}/checks)"
    if state == "stalled":
        return ("A check is failing and nothing is repairing it.", "the author",
                [f"{rerun}, or update the branch in {merge_box}."])
    if state == "rivet":
        act = facts.last_action
        what = f"RIVET {act.what} {ago(act.at, facts.now)}"
        what = f"[{what}]({act.url})" if act.url else what
        return (f"{what}. Waiting on the result.", "RIVET", [f"If it stays red, {rerun}."])
    if state == "lands":
        return ("Ready: RIVET merges this on its next pass.", "nobody", [])
    return ("Its checks are still running.", "nobody", [])


def finished(facts: Facts) -> str:
    """The last note on a merged or closed pull request."""
    if facts.state != "merged":
        return compose("closed", "Closed without merging.", facts)
    sha = facts.merge_sha
    by = f" by {facts.merged_by.removeprefix('app/')}" if facts.merged_by else ""
    where = f" as [`{sha[:8]}`](https://github.com/{facts.repo}/commit/{sha})" if sha else ""
    # "3 h ago" would be wrong a day later, and this note is never written again.
    at = f" on {stamp(facts.merged_at)}" if facts.merged_at else ""
    return compose("merged", f"Merged{at}{by}{where}.", facts)


def render(verdict, facts: Facts) -> str:
    """The note's text after its marker, from the lander's verdict and what RIVET really did."""
    if facts.state in {"merged", "closed"}:
        from dataclasses import replace

        return finished(replace(facts, failing=[], tests_not_run=""))
    state = honest_state(verdict.state, facts)
    if state in {"stalled", "rivet", "lands", "checks"}:
        headline, who, steps = _state_text(state, facts)
        # The verdict's own reason ("RIVET is trying to repair it") is a claim; say only what is true.
        if state == "stalled":
            why = "RIVET has taken no action on this pull request in the last 24 hours (no fix attempt, no branch update)."
        else:
            why = "" if state == "rivet" else " ".join(verdict.why)
    else:  # person, author, superseded: the verdict's own words
        headline = re.sub(r"^RIVET:\s*", "", getattr(verdict, "headline", "") or "")
        who, steps, why = verdict.who, verdict.next_steps, " ".join(verdict.why)
    return compose(state, headline, facts, why=why, who=who, steps=steps)
