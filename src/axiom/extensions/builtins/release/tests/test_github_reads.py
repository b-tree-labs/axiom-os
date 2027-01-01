# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Background GitHub reads pay nothing for an unchanged answer and leave calls for people."""

from __future__ import annotations

import os

import pytest

from axiom.extensions.builtins.release.github_reads import GitHubReads, ReadFailed, ReserveReached


class Forge:
    def __init__(self, *, left=4000, limit=5000, reset=2000.0):
        self.left, self.limit, self.reset = left, limit, reset
        self.tag, self.body = 'W/"one"', b'{"a": 1}'
        self.asked: list[list[str]] = []
        self.counted = 0
        self.fail = 0

    def __call__(self, args):
        self.asked.append(args)
        head = f"X-Ratelimit-Limit: {self.limit}\r\nX-Ratelimit-Remaining: {self.left}\r\nX-Ratelimit-Reset: {self.reset:.0f}\r\n"
        if self.fail:
            return 1, f"HTTP/2.0 {self.fail} No\r\n{head}\r\n{{}}".encode(), b"gh: no (HTTP 404)"
        if f"If-None-Match: {self.tag}" in args:
            return 1, f"HTTP/2.0 304 Not Modified\r\n{head}\r\n".encode(), b"gh: HTTP 304"
        self.counted += 1
        return 0, f"HTTP/2.0 200 OK\r\n{head}Etag: {self.tag}\r\n\r\n".encode() + self.body, b""


def _reads(tmp_path, forge, now=1000.0, **kw):
    return GitHubReads(tmp_path, run=forge, clock=lambda: now, **kw)


def test_an_unchanged_answer_is_not_paid_for_even_by_the_next_process(tmp_path):
    forge = Forge()
    assert _reads(tmp_path, forge)(["repos/o/r/x"]) == b'{"a": 1}'
    assert _reads(tmp_path, forge)(["repos/o/r/x"]) == b'{"a": 1}'
    assert forge.counted == 1
    forge.tag, forge.body = 'W/"two"', b'{"a":\n\n2}'
    assert _reads(tmp_path, forge)(["repos/o/r/x"]) == b'{"a":\n\n2}'
    assert _reads(tmp_path, forge)(["repos/o/r/x"]) == b'{"a":\n\n2}'
    assert forge.counted == 2


def test_two_paths_never_share_an_answer(tmp_path):
    forge = Forge()
    reads = _reads(tmp_path, forge)
    reads(["repos/o/r/x"])
    reads(["repos/o/r/y"])
    assert forge.counted == 2


def test_graphql_and_downloads_are_not_kept(tmp_path):
    reads = _reads(tmp_path, Forge())
    reads(["graphql", "-f", "query=q"])
    reads(["repos/o/r/actions/artifacts/5/zip"])
    assert not list(tmp_path.rglob("*.answer"))


def test_the_reserve_stops_every_reader_until_the_hour_turns(tmp_path):
    forge = Forge(left=1499)
    reads = _reads(tmp_path, forge)
    reads(["repos/o/r/x"])  # this answer is used; the next call is not made
    with pytest.raises(ReserveReached, match="kept for people"):
        reads(["repos/o/r/y"])
    with pytest.raises(ReserveReached):
        _reads(tmp_path, forge)(["repos/o/r/y"])
    assert len(forge.asked) == 1
    forge.left, forge.reset = 5000, 6000.0
    assert _reads(tmp_path, forge, now=2001.0)(["repos/o/r/y"])


def test_a_small_separate_allowance_is_not_the_shared_one(tmp_path):
    reads = _reads(tmp_path, Forge(left=20, limit=30))
    reads(["repos/o/r/x"])
    reads(["repos/o/r/y"])


def test_a_refusal_is_an_error_and_is_not_kept(tmp_path):
    forge = Forge()
    forge.fail = 404
    with pytest.raises(ReadFailed, match="404"):
        _reads(tmp_path, forge)(["repos/o/r/x"])
    assert not list(tmp_path.rglob("*.answer"))


def test_an_answer_nobody_asks_for_is_removed(tmp_path):
    forge = Forge()
    _reads(tmp_path, forge)(["repos/o/r/x"])
    (kept,) = tmp_path.rglob("*.answer")
    os.utime(kept, (1000, 1000))
    _reads(tmp_path, forge, now=1000 + 15 * 86400)
    assert not kept.exists()
