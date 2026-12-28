#!/usr/bin/env python3
# Copyright (c) 2026 The University of Texas at Austin
# SPDX-License-Identifier: Apache-2.0
"""Keep the public `rivet-land-v1` tag on the mirror's current commit.

Every repo that runs RIVET calls `actions/rivet-land@rivet-land-v1`. That tag is the
only thing between a release and those repos, so it must move with the mirror. It moves
only when the axiom-os-lm release the action pins (`axiom-version` in action.yml) is
already on PyPI; a tag on a pin nobody can install would break RIVET everywhere.

    rivet_land_tag_sync.py <action.yml> <owner/repo> <commit-sha>   (GH_TOKEN in the env)
    rivet_land_tag_sync.py --pin <action.yml>                       (prints the pin)

When the action itself changes, `rivet-land-previous` keeps the version that worked, dated
now, and scripts/rivet_land_rollback.py moves the tag back to it if the new one crashes.
That version is then named by `rivet-land-rejected`, and the tag does not return to it.

Exit 0 when the tag is current or was moved, or when the pin is not published yet (a
warning, and the tag stays where it is). Exit 1 on an API error, so it surfaces.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta

TAG = "rivet-land-v1"
PREVIOUS = "rivet-land-previous"
REJECTED = "rivet-land-rejected"
#: A version that ran for less than this has not proved itself, so it is not kept as the
#: one to go back to: two bad versions in a row still lead back to a good one.
PROVEN = timedelta(hours=6)
PIN = re.compile(r"^  axiom-version:\n(?:    .*\n)*?    default:\s*[\"']?([0-9][^\"'\s]*)", re.M)


def pinned_version(action_yml: str) -> str | None:
    m = PIN.search(action_yml)
    return m.group(1) if m else None


def _call(url: str, token: str | None = None, method: str = "GET", body: dict | None = None):
    req = urllib.request.Request(url, method=method)
    req.add_header("Accept", "application/vnd.github+json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    data = json.dumps(body).encode() if body is not None else None
    with urllib.request.urlopen(req, data, timeout=30) as r:
        return json.loads(r.read() or b"null")


def published(version: str) -> bool:
    try:
        _call(f"https://pypi.org/pypi/axiom-os-lm/{version}/json")
        return True
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise


def ref_sha(api: str, tag: str, token: str) -> str | None:
    """What the tag's ref points at: a commit, or the tag object of an annotated tag."""
    try:
        return _call(f"{api}/refs/tags/{tag}", token)["object"]["sha"]
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def put_ref(api: str, tag: str, sha: str, token: str) -> None:
    if ref_sha(api, tag, token) is None:
        _call(f"{api}/refs", token, "POST", {"ref": f"refs/tags/{tag}", "sha": sha})
    else:
        _call(f"{api}/refs/tags/{tag}", token, "PATCH", {"sha": sha, "force": True})


def previous(api: str, token: str) -> tuple[str, datetime] | None:
    """The version to go back to, and when the version after it went live."""
    found = ref_sha(api, PREVIOUS, token)
    if not found:
        return None
    note = _call(f"{api}/tags/{found}", token)
    return note["object"]["sha"], datetime.fromisoformat(note["tagger"]["date"].replace("Z", "+00:00"))


def action_tree(repo: str, sha: str, token: str) -> str:
    """The id of actions/rivet-land at a commit: the same id is the same action."""
    for item in _call(f"https://api.github.com/repos/{repo}/contents/actions?ref={sha}", token):
        if item["name"] == "rivet-land":
            return item["sha"]
    raise SystemExit(f"::error::no actions/rivet-land at {sha[:9]}")


def remember(api: str, current: str, token: str, now: datetime) -> None:
    before = previous(api, token)
    keep = before[0] if before and now - before[1] < PROVEN else current
    note = _call(f"{api}/tags", token, "POST", {
        "tag": PREVIOUS, "object": keep, "type": "commit",
        "message": f"The rivet-land version to go back to. The one after it went live {now:%Y-%m-%d %H:%M}Z.",
        "tagger": {"name": "axiom-mirror", "email": "no-reply@axiom-os.ai", "date": f"{now:%Y-%m-%dT%H:%M:%S}Z"},
    })
    put_ref(api, PREVIOUS, note["sha"], token)


def sync(action_yml: str, repo: str, sha: str, token: str) -> str:
    version = pinned_version(action_yml)
    if not version:
        raise SystemExit("::error::no axiom-version default found in action.yml")
    if not published(version):
        return f"::warning::{TAG} stays: axiom-os-lm {version} is not on PyPI yet"
    api = f"https://api.github.com/repos/{repo}/git"
    current = ref_sha(api, TAG, token)
    if current is None:
        put_ref(api, TAG, sha, token)
        return f"{TAG} created at {sha[:9]} (pins axiom-os-lm {version})"
    if current == sha:
        return f"{TAG} already at {sha[:9]} (pins axiom-os-lm {version})"
    new = action_tree(repo, sha, token)
    rejected = ref_sha(api, REJECTED, token)
    if rejected and action_tree(repo, rejected, token) == new:
        return (f"::warning::{TAG} stays at {current[:9]}: RIVET moved it back from this version of the "
                "action. It moves again when actions/rivet-land changes")
    if action_tree(repo, current, token) != new:
        remember(api, current, token, datetime.now(UTC))
    put_ref(api, TAG, sha, token)
    return f"{TAG} moved {current[:9]} -> {sha[:9]} (pins axiom-os-lm {version})"


def main(argv: list[str]) -> int:
    if argv[1:2] == ["--pin"]:
        with open(argv[2], encoding="utf-8") as fh:
            print(pinned_version(fh.read()) or "")
        return 0
    path, repo, sha = argv[1:4]
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    try:
        print(sync(text, repo, sha, os.environ["GH_TOKEN"]))
    except urllib.error.HTTPError as exc:
        print(f"::error::{TAG}: {exc.code} {exc.reason} from {exc.url}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
