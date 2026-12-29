# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Land a pull request that GitHub counts as part of a stack, through the asynchronous merge.

When another pull request is based on a pull request's branch, GitHub counts the two as a
stack and refuses ``gh pr merge`` (GraphQL ``mergePullRequest``) for either of them: "This
pull request is part of a stack and must be merged using the asynchronous merge REST API".
The lander then could not land the bottom of a stack, even green, and asked its owner for a
decision it could not act on either.

The required API is ``PUT /repos/{repo}/pulls/{n}/merge-async``. It merges every open pull
request below the one named, so it is used only for a pull request whose base is the default
branch: the bottom of its stack, with nothing below it. A pull request stacked on another one
waits for it, as before. The request is pinned to the head that passed CI (GitHub cancels it
if the branch moves), and the lander waits for its result before it reports a landing.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable

from axiom.extensions.builtins.release.lander.loop_guard import LanderRefused

#: What GitHub says when it refuses to merge a stacked pull request the ordinary way.
STACK_REFUSAL = "part of a stack"
#: How long a landing waits for GitHub to finish the merge, and how often it asks.
WAIT_S, EVERY_S = 300.0, 5.0


def is_stack_refusal(detail: str) -> bool:
    """True when a refused merge failed only because the pull request is in a stack."""
    return STACK_REFUSAL in detail and "asynchronous" in detail


def merge_async(
    repo: str,
    number: int,
    sha: str,
    run: Callable[[list[str]], str],
    *,
    method: str = "merge",
    wait_s: float = WAIT_S,
    every_s: float = EVERY_S,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    """Merge pull request ``number`` at ``sha`` through the asynchronous merge.

    Returns GitHub's final status (``merged``). Raises :class:`LanderRefused` when the pull
    request is not the bottom of its stack, has moved past ``sha``, the merge failed, or it
    is still pending after ``wait_s`` (it may still land; the next pass reads it).
    """
    n = int(number)
    pr = json.loads(
        run(["gh", "pr", "view", str(n), "--repo", repo, "--json", "baseRefName,headRefOid"])
    )
    default = (
        json.loads(run(["gh", "repo", "view", repo, "--json", "defaultBranchRef"]))
        .get("defaultBranchRef", {})
        .get("name")
    )
    base = str(pr.get("baseRefName") or "")
    if not default or base != default:
        raise LanderRefused(
            f"#{n} is stacked on {base or 'another branch'}, not {default or 'the default branch'}: "
            "the asynchronous merge would merge the pull requests below it too, so it waits for them"
        )
    if str(pr.get("headRefOid") or "") != sha:
        raise LanderRefused(f"#{n} moved past {sha[:9]}, the head that passed CI; not merged")
    reply = _status(
        run(
            ["gh", "api", "-X", "PUT", f"repos/{repo}/pulls/{n}/merge-async",
             "-f", f"sha={sha}", "-f", f"merge_method={method}", "-f", "merge_action=direct_merge"]
        )
    )  # fmt: skip
    uuid = str((reply.get("details") or {}).get("uuid") or "")
    deadline = clock() + wait_s
    while reply.get("status") == "pending":
        if not uuid:
            raise LanderRefused(f"#{n}: GitHub accepted the merge and named no request to follow")
        if clock() >= deadline:
            raise LanderRefused(
                f"#{n}: the merge is still pending after {wait_s:g} s; it may still land"
            )
        sleep(every_s)
        reply = _status(run(["gh", "api", f"repos/{repo}/pulls/{n}/merge-async/{uuid}"]))
    status = str(reply.get("status") or "")
    if status != "merged":
        message = str((reply.get("details") or {}).get("message") or "no reason given")
        raise LanderRefused(f"#{n}: the asynchronous merge ended {status or 'unread'}: {message}")
    return status


def _status(raw: str) -> dict:
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise LanderRefused(f"the asynchronous merge answered something unreadable: {exc}") from exc
    if not isinstance(body, dict):
        raise LanderRefused("the asynchronous merge answered something unreadable")
    return body
