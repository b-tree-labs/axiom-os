# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``/rivet merge`` lands the bottom of a stack through GitHub's asynchronous merge.

RIVET's "needs a decision" comment offers the owner ``/rivet merge``. For a pull request in
a stack GitHub refuses ``gh pr merge``, with ``--admin`` or without, so the owner's answer
failed the same way the lander had. A refusal for a stack now goes through ``merge-async``,
for the bottom of the stack only; any other refused merge is retried with ``--admin`` as
before.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ACTION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ACTION / "scripts"))
from rivet_remind import Cmd, merge_async, run_plan, stack_refused  # noqa: E402

REPO = "owner/repo"
HEAD = "c" * 40
REFUSAL = (
    "GraphQL: This pull request is part of a stack and must be merged using the asynchronous "
    "merge REST API. (mergePullRequest)"
)
MERGE = ["pr", "merge", "557", "--repo", REPO, "--squash"]


class FakeClient:
    def __init__(self, *, base="main", refuse=REFUSAL, replies=None):
        self.base, self.refuse = base, refuse
        self.replies = list(replies or [{"status": "merged", "details": {"message": "ok"}}])
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> Cmd:
        self.calls.append(args)
        if args[:2] == ["pr", "merge"]:
            return Cmd(1, "", self.refuse) if self.refuse else Cmd(0, "", "")
        if args[:2] == ["pr", "view"]:
            return Cmd(0, json.dumps({"baseRefName": self.base, "headRefOid": HEAD}), "")
        if args[:2] == ["repo", "view"]:
            return Cmd(0, json.dumps({"defaultBranchRef": {"name": "main"}}), "")
        if args[0] == "api" and "merge-async" in " ".join(args):
            return Cmd(0, json.dumps(self.replies.pop(0)), "")
        raise AssertionError(f"unexpected call {args}")

    def puts(self) -> list[list[str]]:
        return [a for a in self.calls if "PUT" in a]


class StackedMergeCommand(unittest.TestCase):
    def test_the_refusal_for_a_stack_is_told_from_others(self):
        self.assertTrue(stack_refused(Cmd(1, "", REFUSAL)))
        self.assertFalse(stack_refused(Cmd(1, "", "GraphQL: Pull request is not mergeable")))

    def test_the_bottom_of_a_stack_is_merged_asynchronously_and_not_as_admin(self):
        client = FakeClient()
        self.assertEqual(run_plan(client, [MERGE], REPO, 557), 0)
        (put,) = client.puts()
        self.assertEqual(put[:4], ["api", "-X", "PUT", f"repos/{REPO}/pulls/557/merge-async"])
        self.assertIn(f"sha={HEAD}", put)
        self.assertIn("merge_method=squash", put)
        self.assertIn("merge_action=direct_merge", put)
        self.assertFalse([a for a in client.calls if "--admin" in a])

    def test_a_pending_merge_is_followed_until_it_ends(self):
        pending = {"status": "pending", "details": {"uuid": "u-1", "message": "queued"}}
        client = FakeClient(replies=[pending, {"status": "merged", "details": {"message": "ok"}}])
        done = merge_async(client, REPO, 557, "squash", sleep=lambda s: None)
        self.assertEqual(done.returncode, 0)
        self.assertEqual(client.calls[-1], ["api", f"repos/{REPO}/pulls/557/merge-async/u-1"])

    def test_a_failed_merge_says_why(self):
        failed = {"status": "failed", "details": {"message": "Head branch was modified"}}
        done = merge_async(FakeClient(replies=[failed]), REPO, 557, "squash")
        self.assertEqual(done.returncode, 1)
        self.assertIn("Head branch was modified", done.stderr)

    def test_a_pull_request_stacked_on_another_is_not_merged_with_the_ones_below_it(self):
        client = FakeClient(base="feat/parent")
        self.assertEqual(run_plan(client, [MERGE], REPO, 558), 1)
        self.assertEqual(client.puts(), [])

    def test_any_other_refused_merge_is_still_tried_as_admin(self):
        client = FakeClient(refuse="GraphQL: Pull request is not mergeable")
        run_plan(client, [MERGE], REPO, 557)
        self.assertIn([*MERGE, "--admin"], client.calls)
        self.assertEqual(client.puts(), [])


if __name__ == "__main__":
    unittest.main()
