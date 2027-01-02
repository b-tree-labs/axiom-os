# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A release lands on its owner's word (#2937).

``axi release ship patch --act``, or a comment ``/rivet release patch`` from an approver, starts
a release. RIVET then carries it: the version pull request, its landing, the tag, the publish,
the shared action. Every call reads GitHub and does the one step that is due, so nothing is
remembered between runs and a release that was interrupted goes on where it stopped.

What the one command covers, and what it does not:

* The pull request lands without a second approval only while it is exactly the version change
  the command asked for. Every changed file is worked out again from the base and compared; one
  other character, and it waits for a person like any other pull request.
* The pull request must come from an approver, or name the comment an approver wrote. The
  comment is read again before anything is landed or tagged.
* The tag is made only on a commit whose own CI run passed.
* Notes are public. Only words somebody wrote for the release reach the tag. Without any, the
  pull request lists what landed and the tag stays bare, so the public repository gets no notes.
"""

from __future__ import annotations

import base64
import json
import re
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .repo_align import Gh, Unread, gh

PARTS = ("patch", "minor", "major")
_STATE = re.compile(r"<!-- rivet-release (\{.*?\}) -->", re.S)
_COMMAND = re.compile(r"^\s*/rivet\s+release\s+(patch|minor|major)\b[ \t]*\n?(.*)\Z", re.I | re.S)
_TAG = re.compile(r"^refs/tags/v(\d+)\.(\d+)\.(\d+)$")
_VERSION_LINE = re.compile(r'^version = "(\d+\.\d+\.\d+)"$', re.M)
_DONE = "<!-- rivet-release-done -->"
PYPROJECT = "pyproject.toml"


class Refused(RuntimeError):
    """Not started, with the reason."""


@dataclass(frozen=True)
class Settings:
    package: str
    #: Files that carry the version being released.
    pins: tuple[str, ...]
    #: Files that name the release before it, because they install from PyPI in CI.
    trailing: tuple[str, ...] = ()
    approvers: frozenset[str] = frozenset()
    ci: str = "ci.yml"
    publish: str = "publish.yml"
    #: Run once the package is out. Empty: nothing follows the publish.
    after: str = ""
    after_inputs: Mapping[str, str] | None = None
    labels: tuple[str, ...] = ()


def read_settings(path: Path) -> Settings:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    table = data.get("ship")
    if not isinstance(table, dict) or not table.get("package"):
        raise Refused(f"no [ship] table with a package in {path}")
    people = (data.get("raci") or {}).get("approvers") or []
    names = {str(p).removeprefix("@").split(":")[0].lower() for p in table.get("approvers") or people}
    return Settings(
        package=str(table["package"]), pins=tuple(table.get("pins") or ()), trailing=tuple(table.get("trailing") or ()),
        approvers=frozenset(names), ci=str(table.get("ci") or "ci.yml"), publish=str(table.get("publish") or "publish.yml"),
        after=str(table.get("after") or ""), after_inputs={k: str(v) for k, v in (table.get("after_inputs") or {}).items()},
        labels=tuple(table.get("labels") or ()),
    )


def parse_command(body: str) -> tuple[str, str] | None:
    """The part and the written notes of a ``/rivet release`` comment."""
    found = _COMMAND.match((body or "").replace("\r\n", "\n"))
    return (found.group(1).lower(), found.group(2).strip()) if found else None


def bump(version: str, part: str) -> str:
    major, minor, patch = (int(n) for n in version.split("."))
    return {"major": f"{major + 1}.0.0", "minor": f"{major}.{minor + 1}.0"}.get(part, f"{major}.{minor}.{patch + 1}")


def on_pypi(package: str, version: str) -> bool:
    try:
        with urllib.request.urlopen(f"https://pypi.org/pypi/{package}/{version}/json", timeout=20) as answer:  # noqa: S310
            return answer.status == 200
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise


def _swap(text: str, old: str, new: str) -> str:
    return re.sub(rf"(?<![\d.]){re.escape(old)}(?!\.?\d)", new, text)


class Ship:
    def __init__(self, repo: str, settings: Settings, *, run: Gh = gh,
                 pypi: Callable[[str, str], bool] = on_pypi, act: bool = False) -> None:
        self.repo, self.cfg, self.run, self.pypi, self.act = repo, settings, run, pypi, act
        self.branch = "main"

    # ---- reads

    def _api(self, path: str, body: Any = None, method: str = "") -> Any:
        args = ["api", f"repos/{self.repo}/{path}" if path else f"repos/{self.repo}"]
        if method:
            args += ["-X", method]
        out = self.run(args, body)
        return json.loads(out) if out.strip() else None

    def _file(self, path: str, ref: str) -> str:
        raw = self._api(f"contents/{quote(path)}?ref={ref}")
        return base64.b64decode(raw["content"]).decode("utf-8")

    def versions(self) -> list[tuple[int, int, int]]:
        refs = self._api("git/matching-refs/tags/v") or []
        found = [_TAG.match(str(r.get("ref"))) for r in refs]
        return sorted(tuple(int(n) for n in m.groups()) for m in found if m)  # type: ignore[misc]

    def _edits(self, ref: str, old: str, new: str, before: str) -> dict[str, tuple[str, str]]:
        """Every file of the version change, as it is at ``ref`` and as it becomes."""
        found: dict[str, tuple[str, str]] = {}
        text = self._file(PYPROJECT, ref)
        if _VERSION_LINE.findall(text) != [old]:
            raise Refused(f'{PYPROJECT} does not have exactly one line version = "{old}"')
        found[PYPROJECT] = (text, _VERSION_LINE.sub(f'version = "{new}"', text))
        for paths, was, now in ((self.cfg.pins, old, new), (self.cfg.trailing, before, old)):
            for path in paths:
                text = self._file(path, ref)
                changed = _swap(text, was, now) if was else text
                if changed == text:
                    raise Refused(f"{path} does not name {was or 'an earlier release'}")
                found[path] = (text, changed)
        return found

    def _main_ci(self, sha: str) -> tuple[str, str]:
        """The newest CI run on this commit of the default branch: its conclusion, or its status."""
        raw = self._api(f"actions/workflows/{self.cfg.ci}/runs?head_sha={sha}&branch={self.branch}&event=push&per_page=1")
        runs = (raw or {}).get("workflow_runs") or []
        return (str(runs[0].get("conclusion") or runs[0].get("status")), str(runs[0].get("html_url"))) if runs else ("none", "")

    # ---- starting

    def start(self, part: str, notes: str = "", comment: int = 0) -> dict:
        if part not in PARTS:
            raise Refused(f"say which part to raise: {', '.join(PARTS)}")
        self.branch = self._api("")["default_branch"]
        flying = self._current()
        if flying and flying["state"] == "open":
            raise Refused(f"a release is already on its way: {flying['html_url']}")
        head = self._api(f"git/ref/heads/{self.branch}")["object"]["sha"]
        found = _VERSION_LINE.findall(self._file(PYPROJECT, head))
        if len(found) != 1:
            raise Refused(f"{PYPROJECT} does not state one version")
        old, tags = found[0], self.versions()
        if tuple(int(n) for n in old.split(".")) not in tags:
            raise Refused(f"{old} is on {self.branch} and has no tag yet: finish that release first")
        earlier = [t for t in tags if t < tuple(int(n) for n in old.split("."))]
        new, before = bump(old, part), ".".join(map(str, earlier[-1])) if earlier else ""
        edits = self._edits(head, old, new, before)
        landed = self._landed(old)
        if not landed:
            raise Refused(f"nothing has landed since {old}")
        state = {"version": new, "old": old, "before": before, "written": bool(notes.strip()), "comment": comment}
        plan = {"step": "start", "version": new, "files": sorted(edits), "landed": landed, "written": state["written"],
                "text": self._plan_text(new, sorted(edits), landed, notes)}
        if not self.act:
            return plan
        who = self._signature()
        name = f"release/{new}"
        tree = self._api("git/trees", {"base_tree": head, "tree": [
            {"path": p, "mode": "100644", "type": "blob", "content": after} for p, (_, after) in edits.items()]}, "POST")
        made: dict[str, Any] = {"message": f"release: {new}{who[0]}", "tree": tree["sha"], "parents": [head]}
        if who[1]:
            made["author"] = who[1]
        commit = self._api("git/commits", made, "POST")
        self._api("git/refs", {"ref": f"refs/heads/{name}", "sha": commit["sha"]}, "POST")
        body = notes.strip() or "What landed (this list stays private; the tag carries no notes):\n\n" + "\n".join(landed)
        pull = self._api("pulls", {"title": f"release: {new}", "head": name, "base": self.branch,
                                   "body": f"{body}\n\n<!-- rivet-release {json.dumps(state, sort_keys=True)} -->\n"}, "POST")
        if self.cfg.labels:
            self._api(f"issues/{pull['number']}/labels", {"labels": list(self.cfg.labels)}, "POST")
        return {**plan, "url": pull["html_url"], "text": f"{new} is on its way: {pull['html_url']}"}

    def _landed(self, old: str) -> list[str]:
        raw = self._api(f"compare/v{old}...{self.branch}?per_page=100")
        merged, plain = [], []
        for commit in raw.get("commits") or []:
            message = str(commit["commit"]["message"])
            found = re.match(r"Merge pull request (#\d+) from \S+\s+(.+)", message)
            if found:
                merged.append(f"- {found.group(2).splitlines()[0]} ({found.group(1)})")
            elif len(commit.get("parents") or []) < 2:
                plain.append(f"- {message.splitlines()[0]}")
        # Where work lands as merge commits, the others are the commits inside them.
        return merged or plain

    def _signature(self) -> tuple[str, dict | None]:
        """A person signs their commit. An app's token cannot read a user, and GitHub names it."""
        try:
            me = json.loads(self.run(["api", "user"]))
        except Unread:
            return "", None
        who = {"name": me.get("name") or me["login"], "email": f"{me['id']}+{me['login']}@users.noreply.github.com"}
        return f"\n\nSigned-off-by: {who['name']} <{who['email']}>", who

    def _plan_text(self, new: str, files: list[str], landed: list[str], notes: str) -> str:
        then = ["land it when its checks and the default branch are green", f"tag v{new} on the landed commit once its CI passes",
                f"wait for {self.cfg.package} {new} on PyPI"]
        if self.cfg.after:
            then.append(f"run {self.cfg.after}")
        lines = [f"Release {new}", "", "Files:", *(f"  {f}" for f in files), "", f"Landed since the last one: {len(landed)}",
                 *(f"  {line}" for line in landed), "", "Then:", *(f"  {i}. {t}" for i, t in enumerate(then, 1)), "",
                 "Tag message:", f"  Axiom {new}" if not notes.strip() else notes.strip()]
        if not notes.strip():
            lines.append("  (no notes were written, so none are published)")
        return "\n".join(lines)

    # ---- carrying

    def _current(self) -> dict | None:
        """The newest release pull request that a command started."""
        pulls = self._api("pulls?state=all&sort=created&direction=desc&per_page=50") or []
        for pull in pulls:
            head = pull.get("head") or {}
            ours = (head.get("repo") or {}).get("full_name") == self.repo and str(head.get("ref")).startswith("release/")
            if ours and _STATE.search(str(pull.get("body") or "")):
                return pull
        return None

    def _word(self, pull: dict, state: dict) -> str:
        """Who asked for it. Empty when no approver did."""
        author = str((pull.get("user") or {}).get("login") or "")
        if author.lower() in self.cfg.approvers:
            return author
        if not state.get("comment"):
            return ""
        said = self._api(f"issues/comments/{int(state['comment'])}")
        by = str((said.get("user") or {}).get("login") or "")
        asked = parse_command(str(said.get("body") or ""))
        right = asked is not None and bump(state["old"], asked[0]) == state["version"]
        return by if right and by.lower() in self.cfg.approvers else ""

    def _exact(self, pull: dict, state: dict) -> str:
        """Empty when the pull request is the version change and nothing else; or what differs."""
        head = pull["head"]["sha"]
        base = self._api(f"compare/{self.branch}...{head}")["merge_base_commit"]["sha"]
        wanted = self._edits(base, state["old"], state["version"], state["before"])
        files = self._api(f"pulls/{pull['number']}/files?per_page=100") or []
        names = {str(f["filename"]) for f in files}
        if names != set(wanted) or any(f.get("status") != "modified" for f in files):
            return "it changes other files than the version change does"
        for path, (_, after) in wanted.items():
            if self._file(path, head) != after:
                return f"{path} has more than the version change"
        return ""

    def carry(self) -> dict:
        self.branch = self._api("")["default_branch"]
        pull = self._current()
        if pull is None:
            return {"step": "none", "text": "no release is on its way"}
        state = json.loads(_STATE.search(pull["body"]).group(1))  # type: ignore[union-attr]
        new, url = str(state["version"]), pull["html_url"]

        def say(step: str, text: str, **more: Any) -> dict:
            return {"step": step, "version": new, "url": url, "text": f"{new}: {text}", **more}

        if pull["state"] == "closed" and not pull.get("merged_at"):
            return say("none", "its pull request was closed, so nothing follows")
        by = self._word(pull, state)
        if not by:
            return say("held", "no approver asked for this release, so RIVET leaves it alone")
        if pull["state"] == "open":
            return self._land(pull, state, by, say)
        if tuple(int(n) for n in new.split(".")) not in self.versions():
            return self._tag(pull, state, by, say)
        return self._finish(pull, new, say)

    def _land(self, pull: dict, state: dict, by: str, say: Callable[..., dict]) -> dict:
        other = self._exact(pull, state)
        if other:
            return say("held", f"{other}, so a person has to approve it")
        full = self._api(f"pulls/{pull['number']}")
        if full.get("draft") or full.get("mergeable_state") != "clean":
            red = self._red(pull["head"]["sha"])
            why = f"these checks failed: {', '.join(red)}" if red else f"its checks are not all green yet ({full.get('mergeable_state')})"
            return say("waiting", why)
        tip = self._api(f"git/ref/heads/{self.branch}")["object"]["sha"]
        ran, _ = self._main_ci(tip)
        if ran != "success":
            return say("waiting", f"{self.branch} is not green yet ({ran})")
        if self.act:
            self._api(f"pulls/{pull['number']}/merge", {
                "merge_method": "merge", "sha": pull["head"]["sha"],
                "commit_message": f"{pull['title']}\n\nAsked for by @{by}."}, "PUT")
        return say("landed", f"landed on @{by}'s word", did=self.act)

    def _red(self, sha: str) -> list[str]:
        """Failed checks by name. One that is broken on the default branch too has to be fixed first."""
        raw = self._api(f"commits/{sha}/check-runs?per_page=100&filter=latest") or {}
        return sorted({str(r["name"]) for r in raw.get("check_runs") or [] if r.get("conclusion") in {"failure", "timed_out"}})

    def _tag(self, pull: dict, state: dict, by: str, say: Callable[..., dict]) -> dict:
        sha = pull["merge_commit_sha"]
        if _VERSION_LINE.findall(self._file(PYPROJECT, sha)) != [state["version"]]:
            return say("held", f"{sha[:9]} does not carry this version, so it is not tagged")
        ran, run = self._main_ci(sha)
        if ran in {"failure", "cancelled", "timed_out", "startup_failure"}:
            return say("stuck", f"CI on {sha[:9]} ended in {ran}, so it is not tagged. Run it again: {run}")
        if ran != "success":
            return say("waiting", f"CI on {sha[:9]} has not passed yet ({ran})")
        title = f"Axiom {state['version']}"
        notes = _STATE.sub("", pull["body"]).strip() if state.get("written") else ""
        message = title if not notes else notes if notes.startswith(title) else f"{title}\n\n{notes}"
        if self.act:
            made = self._api("git/tags", {"tag": f"v{state['version']}", "message": message + "\n", "object": sha,
                                          "type": "commit"}, "POST")
            self._api("git/refs", {"ref": f"refs/tags/v{state['version']}", "sha": made["sha"]}, "POST")
        return say("tagged", f"tagged {sha[:9]}; it is being published", did=self.act, message=message)

    def _finish(self, pull: dict, new: str, say: Callable[..., dict]) -> dict:
        notes = self._api(f"issues/{pull['number']}/comments?per_page=100") or []
        if any(_DONE in str(c.get("body") or "") for c in notes):
            return say("none", "is out")
        if not self.pypi(self.cfg.package, new):
            raw = self._api(f"actions/workflows/{self.cfg.publish}/runs?branch=v{new}&per_page=1")
            last = ((raw or {}).get("workflow_runs") or [{}])[0]
            if last.get("conclusion") in {"failure", "cancelled", "timed_out"}:
                return say("stuck", f"publishing ended in {last['conclusion']}: {last.get('html_url')}")
            return say("waiting", "is tagged and not on PyPI yet")
        if self.act:
            if self.cfg.after:
                self._api(f"actions/workflows/{self.cfg.after}/dispatches",
                          {"ref": self.branch, "inputs": dict(self.cfg.after_inputs or {})}, "POST")
            then = f" `{self.cfg.after}` was started." if self.cfg.after else ""
            self._api(f"issues/{pull['number']}/comments",
                      {"body": f"{self.cfg.package} {new} is on PyPI.{then}\n\n{_DONE}"}, "POST")
        return say("finished", f"is on PyPI{'; started ' + self.cfg.after if self.cfg.after else ''}", did=self.act)


def from_comment(ship: Ship, number: int) -> dict:
    """Start the release a comment asks for, when an approver wrote it."""
    said = ship._api(f"issues/comments/{number}")
    asked = parse_command(str(said.get("body") or ""))
    by = str((said.get("user") or {}).get("login") or "")
    if asked is None or by.lower() not in ship.cfg.approvers:
        raise Refused("only an approver's comment `/rivet release patch|minor|major` starts a release")
    return ship.start(asked[0], asked[1], comment=number)
