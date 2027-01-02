"""What RIVET's notes say about checks: each judged by the run that still stands, and lander
reason codes in words. Standard library only.

It used to draw a status image for every note and keep it on a branch. In a private repository
that image is a large broken box wherever GitHub's sign-in does not reach, so notes are text now
(``rivet_note``). The module keeps its name because other repositories' pinned scripts import it.
"""

from __future__ import annotations

import re

#: The lander's reason codes that reach a person, in words.
_PLAIN = {
    "human_route": "it changes a protected path, so an owner approves it",
    "held_for_owner_review": "it is waiting for its owner's review",
    "try-cap": "RIVET tried to repair it as often as it is allowed to, and it still fails",
    "round cap": "RIVET tried to repair it as often as it is allowed to, and it still fails",
    "foreign-claim:do-not-merge": "it carries the do-not-merge label",
    "raci-skip": "the settings here do not let RIVET do the next step",
}


def plain_reason(reason: str, failing: tuple[str, ...] = ()) -> str:
    """A reason a person can act on. A code becomes words; words are left alone."""
    text = str(reason or "").strip()
    if text.lower() == "unknown":
        if failing:
            return f"{', '.join(failing)} failed, and RIVET could not tell why from the log"
        return "RIVET could not read enough to say why"
    return _PLAIN.get(text, text)


_RUN_ID = re.compile(r"/actions/runs/(\d+)")


def without_replaced(rollup: object) -> list[dict]:
    """The rollup without the cancelled jobs of a run that a newer run of its workflow replaced.

    A job the first run listed under a name the second never uses ("Unit Shard" before it becomes
    "Unit Shard (1)") has no later row, and was shown as failing when nothing had failed. A newer
    run that skipped every job tested nothing, so it replaces nothing.
    """
    rows = [row for row in rollup if isinstance(row, dict)] if isinstance(rollup, list) else []
    newest: dict[str, int] = {}

    def run_of(row: dict) -> int:
        found = _RUN_ID.search(str(row.get("detailsUrl") or ""))
        return int(found[1]) if found and row.get("workflowName") else 0

    for row in rows:
        if run_of(row) and str(row.get("conclusion") or "").upper() != "SKIPPED":
            flow = str(row["workflowName"])
            newest[flow] = max(newest.get(flow, 0), run_of(row))
    return [
        row for row in rows
        if str(row.get("conclusion") or "").upper() != "CANCELLED"
        or run_of(row) == 0 or run_of(row) >= newest.get(str(row.get("workflowName")), 0)
    ]


def _latest_rows(rollup: object) -> list[dict]:
    """Each check's newest run on the head. A newer run of the same check replaces an older
    one (a cancelled first run beside a green second is one green check, not a failure)."""
    best: dict[tuple[str, str], tuple[str, dict]] = {}
    order: list[tuple[str, str]] = []
    for index, check in enumerate(without_replaced(rollup)):
        key = (str(check.get("workflowName") or ""), str(check.get("name") or check.get("context") or index))
        status = str(check.get("status") or "").upper()
        newest = "9999" if status in {"IN_PROGRESS", "QUEUED", "PENDING", "WAITING", "REQUESTED"} else str(
            check.get("completedAt") or check.get("startedAt") or ""
        )
        if key not in best:
            order.append(key)
        if key not in best or newest >= best[key][0]:
            best[key] = (newest, check)
    return [best[k][1] for k in order]


def check_counts(rollup: object) -> tuple[int, int, int]:
    """Passed, failing and running checks, each check judged by its latest run."""
    passed = failing = running = 0
    for check in _latest_rows(rollup):
        conclusion = str(check.get("conclusion") or check.get("state") or "").upper()
        status = str(check.get("status") or "").upper()
        if conclusion == "SUCCESS":
            passed += 1
        elif conclusion in {"FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "ERROR"}:
            failing += 1
        elif conclusion == "CANCELLED" or conclusion in {"NEUTRAL", "SKIPPED", "STALE"}:
            continue
        elif status in {"IN_PROGRESS", "QUEUED", "PENDING", "WAITING", "REQUESTED"} or not conclusion:
            running += 1
    return passed, failing, running
