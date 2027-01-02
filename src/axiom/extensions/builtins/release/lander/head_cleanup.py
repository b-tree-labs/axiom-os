# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Delete a landed pull request's head branch, when that is safe.

Nothing deleted the head branch of a landed pull request, so the branches piled up
(more than a thousand in one repository). The lander calls :func:`tidy_head` right
after a merge. It deletes the branch through the hosting API (``gh api``; a
``git push --delete`` can block on a credential prompt) and keeps it when:

* the pull request is not merged (an enqueued landing has not happened yet);
* the head lives in a fork, or is the default or a protected branch;
* the branch has moved past the commit that landed: a commit made after the merge
  is work;
* an open pull request uses it as its base: deleting a base closes the pull
  requests stacked on it.

Every outcome is a :class:`Cleanup` with a note. Nothing here raises: a branch left
behind is reported and the landing stands.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass

#: Never deleted, whatever landed from them.
PROTECTED = re.compile(r"^(main|master|develop|trunk|release[/-].*|hotfix[/-].*)$")


@dataclass(frozen=True)
class Cleanup:
    deleted: bool
    note: str


def tidy_head(repo: str, number: int, sha: str, run: Callable[[list[str]], str]) -> Cleanup:
    """Delete pull request ``number``'s head branch if it still points at ``sha``."""
    try:
        pr = json.loads(
            run(["gh", "pr", "view", str(int(number)), "--repo", repo, "--json",
                 "state,headRefName,isCrossRepository,baseRefName"])
        )  # fmt: skip
        branch = str(pr.get("headRefName") or "")
        if str(pr.get("state") or "").upper() != "MERGED":
            return Cleanup(False, f"#{number} is not merged yet; its branch stays")
        if pr.get("isCrossRepository"):
            return Cleanup(False, f"{branch} is in a fork; the fork's owner deletes it")
        if not branch:
            return Cleanup(False, f"#{number} names no head branch")
        if PROTECTED.match(branch):
            return Cleanup(False, f"{branch} is a protected branch; it stays")
        default = (
            json.loads(run(["gh", "repo", "view", repo, "--json", "defaultBranchRef"]))
            .get("defaultBranchRef", {})
            .get("name")
        )
        if branch == default:
            return Cleanup(False, f"{branch} is the default branch; it stays")
        try:
            ref = json.loads(run(["gh", "api", f"repos/{repo}/git/ref/heads/{branch}"]))
        except Exception as exc:
            if "404" in str(exc):  # the repository's delete_branch_on_merge was faster
                return Cleanup(False, f"{branch} is already gone; GitHub deleted it after the merge")
            raise
        tip = str(((ref or {}).get("object") or {}).get("sha") or "")
        if tip != sha:
            return Cleanup(
                False, f"{branch} moved past the commit that landed ({tip[:9] or 'gone'}); it stays"
            )
        stacked = json.loads(
            run(["gh", "pr", "list", "--repo", repo, "--base", branch, "--state", "open",
                 "--json", "number"])
        )  # fmt: skip
        if stacked:
            names = ", ".join(f"#{row.get('number')}" for row in stacked[:5])
            return Cleanup(False, f"{branch} is the base of open pull request(s) {names}; it stays")
        run(["gh", "api", "-X", "DELETE", f"repos/{repo}/git/refs/heads/{branch}"])
        return Cleanup(
            True,
            f"deleted {branch} at {sha[:9]}; restore with "
            f"gh api repos/{repo}/git/refs -f ref=refs/heads/{branch} -f sha={sha}",
        )
    except Exception as exc:  # noqa: BLE001 - a branch left behind never fails a landing
        return Cleanup(False, f"head branch of #{number} left in place: {str(exc)[:160]}")


__all__ = ["Cleanup", "PROTECTED", "tidy_head"]
