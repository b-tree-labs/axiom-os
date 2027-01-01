"""A landing pass asks about its open pull requests together, not one after another.

With 23 open, asking one at a time took over four minutes of every pass (2026-12-30).
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

ACTION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ACTION / "scripts"))

from rivet_remind import Cmd, GhClient, _reading_ahead, _timeline_read  # noqa: E402


def _client(run) -> GhClient:
    return GhClient(run, lambda _s: None)


def test_reads_run_together():
    together = threading.Barrier(4, timeout=10)  # breaks, and fails the test, unless four overlap

    def run(args):
        together.wait()
        return Cmd(0, args[-1], "")

    client = _client(run)
    client.ahead([_timeline_read("o/r", n) for n in range(4)])
    assert "issues/2/" in client(_timeline_read("o/r", 2)).stdout


def test_an_answer_is_used_once_so_the_next_read_is_fresh():
    asked = []

    def run(args):
        asked.append(args[1])
        return Cmd(0, str(asked.count(args[1])), "")

    client = _client(run)
    client.ahead([["api", "a"], ["api", "b"]])
    assert [client(["api", "a"]).stdout for _ in range(2)] == ["1", "2"]


def test_a_failed_read_is_asked_again_by_its_caller():
    answers = {"a": [Cmd(1, "", "boom"), Cmd(0, "ok", "")], "b": [Cmd(0, "ok", "")]}
    client = _client(lambda args: answers[args[1]].pop(0))
    client.ahead([["api", "a"], ["api", "b"]])
    assert client(["api", "a"]).stdout == "ok"


def test_the_forge_gets_the_same_pulls_and_asks_nothing_twice():
    """The words must match the installed forge's own, or every read would be made twice."""
    from axiom.extensions.builtins.release.lander.adapters import GitHubForge

    green = [{"__typename": "CheckRun", "name": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"}]
    rows = [
        {"number": n, "title": f"t{n}", "headRefName": f"b{n}", "headRefOid": str(n) * 40, "baseRefName": "main",
         "author": {"login": "octo"}, "isDraft": n == 3, "createdAt": "2026-12-01T00:00:00Z",
         "updatedAt": "2026-12-01T00:00:00Z"}
        for n in (1, 2, 3)
    ]

    def forge_reads(ahead: bool):
        asked: list[str] = []

        def run(args):
            asked.append(" ".join(args))
            if args[:2] == ["pr", "list"] and "open" in args:
                return Cmd(0, json.dumps(rows), "")
            if args[:2] == ["pr", "view"]:
                return Cmd(0, json.dumps({"files": [], "statusCheckRollup": green}), "")
            if "graphql" in args:
                nodes = {"data": {"repository": {"pullRequest": {"timelineItems": {"nodes": []}}}}}
                return Cmd(0, json.dumps(nodes), "")
            return Cmd(0, "[]", "")

        client = _client(run)
        runner = _reading_ahead(client, "octo/widgets") if ahead else (lambda args: client(args).stdout)
        return GitHubForge(runner=runner).list_open("octo/widgets"), sorted(asked)

    pulls, asked = forge_reads(True)
    plain_pulls, plain = forge_reads(False)
    assert pulls == plain_pulls
    assert len(asked) == len(set(asked))
    assert set(plain) <= set(asked)
    # When a pull request was marked ready only matters for a green one, known a read later.
    assert all("graphql" in extra for extra in set(asked) - set(plain))
