"""Test the ready pull requests together with main before any of them lands (#2399).

With ``batch-test-checks`` set, RIVET no longer lands a batch and then learns from main's run
whether it was good. It merges the ready pull requests, oldest first, onto main's head on a
branch ``rivet-queue/<numbers>-<id>`` and lets the named checks run there:

* **Green:** the members land in the same order, pinned to the tested heads, and only while
  main is still the commit they were tested on. Main then holds exactly the tested tree, so
  its own run can skip what already passed.
* **Red, a test is named:** the first half is tested next. If it passes it lands and the
  culprit is in the rest; if not, it is halved again. Eight pull requests take at most three
  more runs. The one left gets a failed ``RIVET batch test`` check on its head and is held
  until that head changes.
* **Red, no test is named:** the run is repeated once. A step that fails twice on its own (a
  compile, a build) is searched for like a failing test. A lost runner, the network or a
  budget is not: the batch is given up, nobody is blamed, and one pull request lands as before.

One pull request alone lands as before: main's run tests the same tree one step later. Unless
it changes ``batch_alone_paths``: checks that run only on a batch would never see it, so it is
tested as a batch of one.

A runner remembers nothing between passes, so the record is the message of the branch's last
commit. The branch is built under ``rivet-build/`` first, because every push to
``rivet-queue/`` starts a run. RIVET deletes only branches that carry its own record.
"""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

import rivet_failures

PREFIX = "rivet-queue/"
BUILD_PREFIX = "rivet-build/"
#: Marks a main on which no batch could be built, so the next pass lands one pull request
#: as before instead of trying again for ever. It points at that main and holds nothing.
ALONE_PREFIX = BUILD_PREFIX + "alone-"
#: The check a pull request gets when the batch test finds it at fault. It starts with
#: "RIVET", so the queue never counts it among the real checks.
CHECK = "RIVET batch test"
_RECORD = re.compile(r"^Rivet-Batch: (\{.*\})$", re.M)
_MAX_TESTS = 10
#: The job never ran its steps to an end: nothing here is about the code.
_NOT_THE_CODE = re.compile(
    r"was not started because|lost communication with the server|received a shutdown signal|"
    r"operation was canceled|exceeded the maximum execution time|no space left on device", re.I)
#: One read for every batch branch with its record, and the marks of a main no batch fits.
_BRANCHES = """query($owner:String!,$name:String!){repository(owner:$owner,name:$name){
  queue: refs(refPrefix:"refs/heads/rivet-queue/",first:20){nodes{name target{oid ... on Commit{message committedDate}}}}
  marks: refs(refPrefix:"refs/heads/rivet-build/",query:"alone-",first:20){nodes{name target{oid}}}}}"""

Members = tuple[tuple[int, str], ...]


@dataclass(frozen=True)
class Record:
    ref: str
    tip: str
    base: str
    #: What this branch tests.
    members: Members
    #: While narrowing: the pull requests one of which breaks ``tests``. Includes ``members``.
    suspects: Members = ()
    tests: tuple[str, ...] = ()
    started: datetime | None = None


def _pairs(raw: object) -> Members:
    return tuple((int(n), str(sha)) for n, sha in raw) if isinstance(raw, list) else ()


def _list(members: Members) -> str:
    return ", ".join(f"#{number}" for number, _ in members)


def _half(members: Members) -> Members:
    return members[: (len(members) + 1) // 2]


def blamed(rollup: object) -> bool:
    """The batch test found this head at fault. A new head has no such check."""
    rows = [
        row for row in (rollup if isinstance(rollup, list) else [])
        if isinstance(row, Mapping) and row.get("name") == CHECK
    ]
    return bool(rows) and str(rows[-1].get("conclusion") or "").upper() == "FAILURE"


#: The longest one member waits for a check that restarted just before its merge.
_SETTLE_SECONDS = 120


class Batch:
    """The batch test for one landing pass. ``read`` at the end of the queue's ``prepare``,
    ``may_land`` before each merge, ``finish`` after the last one."""

    def __init__(self, queue) -> None:
        self.q = queue
        self.sleep = time.sleep
        self.on = bool(queue.cfg.batch_checks)
        self.focus = False
        self.testing: Record | None = None
        self.green: Record | None = None
        #: The next narrowing step: what to test, the suspects, the failing tests.
        self.plan: tuple[Members, Members, tuple[str, ...]] | None = None
        self.gave_up = ""
        self.alone = False
        self.moved = False
        self.unread = False
        self.marks: list[Mapping] = []
        self.waiting: dict[int, str] = {}
        self.tip = ""
        self.waited = 0
        self.built: Record | None = None

    @property
    def _acts(self) -> bool:
        return self.on and not self.focus and self.q.writes and "merge" in self.q.allowed

    # ---- the record

    def _records(self) -> list[Record] | None:
        """The batch branches RIVET made, oldest first. None when GitHub did not answer."""
        owner, _, name = self.q.repo.partition("/")
        found_refs = self.q._json(
            ["api", "graphql", "-f", f"query={_BRANCHES}", "-f", f"owner={owner}", "-f", f"name={name}",
             "--jq", ".data.repository | {queue: .queue.nodes, marks: .marks.nodes}"]
        )
        if not isinstance(found_refs, Mapping) or not isinstance(found_refs.get("queue"), list):
            return None
        self.marks = [m for m in found_refs.get("marks") or [] if isinstance(m, Mapping)]
        found: list[Record] = []
        for item in found_refs["queue"]:
            info = item.get("target") or {}
            ref, tip = PREFIX + str(item.get("name") or ""), str(info.get("oid") or "")
            text = _RECORD.search(str(info.get("message") or ""))
            if text is None:
                print(f"{ref}: not a branch RIVET made; left alone")
                continue
            try:
                data = json.loads(text.group(1))
                found.append(Record(
                    ref, tip, str(data["base"]), _pairs(data["members"]), _pairs(data.get("suspects")),
                    tuple(str(t) for t in data.get("tests") or ()),
                    datetime.fromisoformat(str(info.get("committedDate")).replace("Z", "+00:00")),
                ))
            except (KeyError, TypeError, ValueError) as exc:
                print(f"{ref}: unreadable batch record ({exc}); left alone")
        return sorted(found, key=lambda r: r.started)

    def _drop(self, record: Record, why: str, runs: tuple[str, ...] = ()) -> None:
        if not self._acts:
            return
        print(f"batch {_list(record.members)}: {why}; removing {record.ref}")
        for run_id in runs:
            self.q._gh(["api", "-X", "POST", f"repos/{self.q.repo}/actions/runs/{run_id}/cancel"])
        good, out = self.q._gh(["api", "-X", "DELETE", f"repos/{self.q.repo}/git/refs/heads/{record.ref}"])
        if not good:
            print(f"::warning::RIVET could not remove {record.ref}: {out.strip()[:160]}")

    def _marked(self) -> bool:
        """No batch could be built on this main. Marks of an older main are removed."""
        here = False
        for item in self.marks:
            ref, sha = BUILD_PREFIX + str(item.get("name") or ""), str((item.get("target") or {}).get("oid") or "")
            if sha == self.tip:
                here = here or ref.startswith(ALONE_PREFIX)
            elif self._acts and ref == f"{ALONE_PREFIX}{sha[:12]}":
                self.q._gh(["api", "-X", "DELETE", f"repos/{self.q.repo}/git/refs/heads/{ref}"])
        return here

    # ---- before the merges

    def read(self, focus: int | None) -> None:
        self.focus = focus is not None
        if not self.on:
            return
        if not self.q.main.sha:
            self.on = False  # main is unreadable: the queue lands as it did before
            return
        self.tip = self.q.main.sha
        records = self._records()
        if records is None:
            self.unread = True  # a batch may be under test: neither land nor build blind
            return
        for old in records[:-1]:
            self._drop(old, "a newer batch replaced it", self._going(old))
        if records:
            self._judge(records[-1])
        elif self._marked():
            self.gave_up = f"no batch could be built on {self.q.default} at {self.tip[:7]}"
        ready = [n for n in self.q.rows if n not in self.q.reasons and n not in self.q.excluded]
        self.alone = (self.focus or len(ready) <= 1) and not any(self._needs_batch(n) for n in ready)

    def under_way(self) -> set[int]:
        """The members of the batch in progress, and the suspects of a red one."""
        found: set[int] = set()
        for record in (self.testing, self.green):
            if record is not None:
                found |= {n for n, _ in (*record.members, *record.suspects)}
        if self.plan is not None:
            found |= {n for n, _ in self.plan[1]}
        return found

    def _needs_batch(self, number: int) -> bool:
        """It changes files whose checks run only on a batch. Unreadable or very many: yes."""
        wanted = self.q.cfg.batch_alone_paths
        if not wanted or self.q.main.state == "red":
            return False
        files = self.q._json(
            ["api", f"repos/{self.q.repo}/pulls/{number}/files?per_page=100", "--jq", "[.[].filename]"])
        if not isinstance(files, list) or len(files) >= 100:
            return True
        return any(p.search(str(name)) for p in wanted for name in files)

    def _checks(self, record: Record):
        import rivet_queue

        raw = self.q._json(
            ["api", f"repos/{self.q.repo}/commits/{record.tip}/check-runs?per_page=100", "--jq", ".check_runs"]
        )
        return rivet_queue.check_rows(raw) if isinstance(raw, list) else None

    def _going(self, record: Record) -> tuple[str, ...]:
        return tuple(sorted({r.run_id for r in self._checks(record) or [] if r.state == "pending" and r.run_id}))

    def _changed(self, record: Record) -> str:
        """Why the members are no longer what was tested. Empty when they are."""
        for number, sha in record.members:
            row = self.q.rows.get(number)
            if row is None:
                return f"#{number} is no longer open"
            if str(row.get("headRefOid") or "") != sha:
                return f"#{number} has a new head"
            reason = self.q.reasons.get(number)
            if number in self.q.excluded or (reason is not None and reason.kind == "held"):
                return f"#{number} may not land now"
        return ""

    def _judge(self, record: Record) -> None:
        import rivet_queue

        if record.base != self.q.main.sha:
            if not self.focus:
                self._drop(record, f"{self.q.default} moved since it was built", self._going(record))
            return
        if self.focus:
            self.testing = record  # a landing pass decides; a report on one pull request waits
            return
        changed = self._changed(record)
        if changed:
            self._drop(record, changed, self._going(record))
            return
        rows = self._checks(record)
        if rows is None:
            self.testing = record
            return
        if any(row.state == "pending" for row in rows):
            self.testing = record  # judge a finished run only
            return
        wanted = self.q.cfg.batch_checks
        ours = [row for row in rows if any(p.search(row.name) for p in wanted)]
        missing = [p.pattern for p in wanted if not any(p.search(row.name) for row in ours)]
        found = rivet_queue.verdict(ours, [row.name for row in ours], self.q.cfg, self.q._attempt)
        if found.state == "red":
            self._red(record, found.failing)
        elif found.state == "retry" and not any([self.q._rerun(row.run_id) for row in found.retry]):
            self._red(record, found.retry)
        elif found.state == "retry":
            self.testing = record
        elif missing:
            limit = timedelta(minutes=self.q.cfg.batch_start_minutes)
            if record.started is not None and self.q.now - record.started > limit:
                self._give_up(record, f"{', '.join(missing)} never ran on {record.ref}")
            else:
                self.testing = record
        else:
            self.green = record

    def _ended(self, run_id: str) -> bool:
        good, out = self.q._gh(["api", f"repos/{self.q.repo}/actions/runs/{run_id}", "--jq", ".status"])
        return good and out.strip() == "completed"

    def _red(self, record: Record, failing: tuple) -> None:
        # A job that runs again but waits for another still shows its first result.
        if not all(self._ended(run_id) for run_id in {row.run_id for row in failing if row.run_id}):
            self.testing = record
            return
        logs = rivet_failures.Review(self.q)
        tests: dict[str, None] = {}
        for row in failing:
            reading = rivet_failures.read_log(logs._log(row.job_id)) if row.job_id else None
            for test in reading.tests if reading is not None else ():
                tests.setdefault(test, None)
        names = ", ".join(sorted({row.name for row in failing}))
        if not tests:
            first = [row for row in failing if row.run_id and self.q._attempt(row.run_id) == 1]
            if any([self.q._rerun(row.run_id) for row in first]):
                self.testing = record
                return
            texts = [logs._log(row.job_id) if row.job_id else "" for row in failing]
            readings = [rivet_failures.read_log(text) for text in texts]
            if not all(text.strip() for text in texts) or any(
                reading.kind == "infra" or _NOT_THE_CODE.search(text) for reading, text in zip(readings, texts, strict=True)
            ):
                self._give_up(record, f"{names} failed twice and the code was not the reason")
                return
            tests = dict.fromkeys(sorted({row.name for row in failing}))
        found = tuple(tests)
        self._drop(record, f"{names} failed: {', '.join(found[:3])}")
        if len(record.members) == 1:
            self._blame(record.members[0], found, record.base)
        else:
            self.plan = (_half(record.members), record.members, found)

    def _give_up(self, record: Record, why: str) -> None:
        self.gave_up = why
        self._drop(record, why)

    def _blame(self, member: tuple[int, str], tests: tuple[str, ...], base: str) -> None:
        number, sha = member
        more = f"\n- and {len(tests) - _MAX_TESTS} more" if len(tests) > _MAX_TESTS else ""
        summary = (
            f"Tested together with {self.q.default} at {base[:7]}, this pull request fails:\n\n"
            + "\n".join(f"- `{test}`" for test in tests[:_MAX_TESTS]) + more
            + f"\n\nIts own checks did not show this: they ran without {self.q.default}'s newest changes, and "
            f"some checks run only here. Merge {self.q.default} into the branch, fix it and push: the new head "
            "is tested again."
        )
        payload = {
            "name": CHECK, "head_sha": sha, "status": "completed", "conclusion": "failure",
            "output": {"title": f"Fails with {self.q.default}: {tests[0]}"[:200], "summary": summary},
        }
        self.q.excluded.add(number)
        self.q._set(number, "held", f"failed the batch test with {self.q.default}: {', '.join(tests[:3])}; "
                    "push a fix and it is tested again")
        if not self._acts:
            return
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as handle:
            json.dump(payload, handle)
        good, out = self.q._gh(["api", "-X", "POST", f"repos/{self.q.repo}/check-runs", "--input", handle.name])
        if not good:
            self.q._alarm(f"#{number} fails with {self.q.default} but RIVET could not mark it: {out.strip()[:160]}")

    # ---- each merge

    def _main_is(self, sha: str) -> bool:
        """Main is still this commit. Read again: GitHub can lag a second behind a merge."""
        for wait in (0, 2, 4):
            if wait:
                self.sleep(wait)
            good, out = self.q._gh(["api", f"repos/{self.q.repo}/git/ref/heads/{self.q.default}", "--jq", ".object.sha"])
            if good and out.strip() == sha:
                return True
        return False

    def may_land(self, number: int, sha: str) -> str:
        """The queue would take it. Empty when the batch test allows it too."""
        if not self.on or self.q.main.state == "red":
            return ""
        if self.unread:
            return "RIVET could not read whether a batch is being tested; it tries again on the next pass"
        if self.testing is not None:
            members = self.testing.members
            if number in dict(members):
                return f"being tested with {self.q.default} ({_list(members)}); it lands when that passes"
            return f"{_list(members)} are being tested with {self.q.default}; it joins the next batch"
        if self.plan is not None:
            return f"one of {_list(self.plan[1])} breaks {self.plan[2][0]}; RIVET is finding which one"
        if self.gave_up:
            if not self.q.landed_numbers:
                return ""
            return f"the batch test could not finish ({self.gave_up}), so one lands at a time"
        if self.green is not None:
            members = self.green.members
            if (number, sha) not in members:
                self.waiting[number] = sha
                return f"{_list(members)} land first; it joins the next batch"
            ahead = [n for n, _ in members if n not in self.q.landed_numbers]
            if number != ahead[0]:
                self.waiting[number] = sha
                return f"it was tested on top of #{ahead[0]}, which has not landed"
            if not self._main_is(self.tip):
                self.moved = True
                return f"{self.q.default} moved since the batch was tested; it is tested again"
            return ""
        if self.alone and not self.q.landed_numbers:
            return ""
        self.waiting[number] = sha
        return f"it joins the batch RIVET tests with {self.q.default} next"

    def landed(self, oid: str) -> None:
        self.tip = oid
        self.waited = 0

    def wait_for(self, number: int, sha: str) -> bool:
        """Wait a little for the next member of a batch that passed. False: do not try again.

        RIVET's claim label starts the workflows that listen for labels, a required check among
        them, and GitHub refuses the merge until that run ends. Giving up there throws away the
        result for every member behind it (SoilMetrix, 2026-12-26: a 17-minute run for one landing).
        """
        if self.green is None or not self._acts or self.waited >= _SETTLE_SECONDS:
            return False
        ahead = [m for m in self.green.members if m[0] not in self.q.landed_numbers]
        if not ahead or ahead[0] != (number, sha):
            return False
        pause = min(5 + self.waited // 2, _SETTLE_SECONDS - self.waited)
        self.waited += pause
        print(f"#{number}: tested, but a check just restarted; trying again in {pause} s")
        self.sleep(pause)
        return self._main_is(self.tip)

    # ---- after the merges

    def finish(self) -> None:
        """Start the next test. Only from a main that is known good: untouched in this pass,
        or moved by a batch that landed whole."""
        if not self._acts or self.unread or self.testing is not None or self.gave_up:
            return
        landed = set(self.q.landed_numbers)
        members, suspects, tests = tuple(sorted(self.waiting.items())), (), ()
        if self.green is not None:
            if not landed and self.q._gate(()):
                return  # main is busy with something else; the result still stands
            whole = {n for n, _ in self.green.members} == landed
            self._drop(self.green, "landed" if whole else "not every member could land")
            if self.moved or (landed and not whole):
                return
            rest = tuple(m for m in self.green.suspects if m not in self.green.members)
            if whole and len(rest) == 1:
                self._blame(rest[0], self.green.tests, self.tip)
                members = tuple(m for m in members if m != rest[0])
            elif whole and rest:
                members, suspects, tests = _half(rest), rest, self.green.tests
        elif landed:
            return
        elif self.plan is not None:
            members, suspects, tests = self.plan
        if members and self.q.main.state in {"green", "none"}:
            self._build(members[: self.q.cfg.batch_size], suspects, tests)

    def _build(self, members: Members, suspects: Members, tests: tuple[str, ...]) -> None:
        api = f"repos/{self.q.repo}"
        base = self.tip
        ident = hashlib.sha256(json.dumps([base, members]).encode()).hexdigest()[:8]
        name = "-".join(str(n) for n, _ in members) + f"-{ident}"
        scratch = BUILD_PREFIX + name
        ref = f"refs/heads/{scratch}"
        good, out = self.q._gh(["api", "-X", "POST", f"{api}/git/refs", "-f", f"ref={ref}", "-f", f"sha={base}"])
        if not good and "already exists" in out:  # a pass that died half way
            good, out = self.q._gh(["api", "-X", "PATCH", f"{api}/git/{ref}", "-f", f"sha={base}", "-F", "force=true"])
        if not good:
            self._not_built(base, out)
            return
        try:
            self._fill(members, suspects, tests, base, scratch, name)
        finally:
            self.q._gh(["api", "-X", "DELETE", f"{api}/git/{ref}"])

    def _not_built(self, base: str, out: str) -> None:
        print(f"::warning::RIVET could not build the batch: {out.strip()[:200]}")
        good, out = self.q._gh(["api", "-X", "POST", f"repos/{self.q.repo}/git/refs", "-f",
                                f"ref=refs/heads/{ALONE_PREFIX}{base[:12]}", "-f", f"sha={base}"])
        if not good and "already exists" not in out:
            self.q._alarm(f"RIVET can neither build a batch nor land without one: {out.strip()[:160]}")

    def _fill(self, members, suspects, tests, base: str, scratch: str, name: str) -> None:
        api = f"repos/{self.q.repo}"
        last: Mapping | None = None
        refused = "nothing to merge"
        taken: list[tuple[int, str]] = []
        for number, sha in members:
            good, out = self.q._gh(
                ["api", "-X", "POST", f"{api}/merges", "-f", f"base={scratch}", "-f", f"head={sha}",
                 "-f", f"commit_message=Batch test: #{number}", "--jq", "{sha, tree: .commit.tree.sha}"]
            )
            if not good:
                ahead = f" or {_list(tuple(taken))}" if taken else ""
                why = (f"conflicts with {self.q.default}{ahead}" if re.search(r"merge conflict|HTTP 409", out, re.I)
                       else f"GitHub refused to merge it onto the batch branch ({out.strip()[:120]})")
                self.q._set(number, "queued", f"{why}, so it is not in this batch; it is tried again in the next "
                            "one, or lands alone when it is the only one ready")
                refused = out
                continue
            if out.strip():  # empty: the branch already contains it
                last = json.loads(out)
            taken.append((number, sha))
        if last is None:
            self._not_built(base, refused)
            return
        kept = tuple(taken)
        record = json.dumps(
            {"base": base, "members": kept, "suspects": suspects, "tests": tests[:_MAX_TESTS]}, separators=(",", ":"))
        message = f"Batch test of {_list(kept)} on {self.q.default} {base[:7]}\n\nRivet-Batch: {record}"
        good, tip = self.q._gh(
            ["api", "-X", "POST", f"{api}/git/commits", "-f", f"message={message}", "-f", f"tree={last['tree']}",
             "-f", f"parents[]={last['sha']}", "--jq", ".sha"]
        )
        if good:
            good, out = self.q._gh(["api", "-X", "POST", f"{api}/git/refs", "-f", f"ref=refs/heads/{PREFIX}{name}",
                                    "-f", f"sha={tip.strip()}"])
        else:
            out = tip
        if not good:
            self._not_built(base, out)
            return
        self.built = Record(PREFIX + name, tip.strip(), base, kept, suspects, tests, self.q.now)
        print(f"batch {_list(kept)}: testing with {self.q.default} {base[:7]} on {PREFIX}{name}")
        for number, _ in kept:
            self.q._set(number, "queued", f"being tested with {self.q.default} ({_list(kept)}); it lands when that passes")

    # ---- report

    def reason(self, number: int) -> str:
        """The reason that became true after the merges, for a pull request in the new batch."""
        seen = self.q.reasons.get(number)
        return seen.text if self.on and seen is not None and number in {*self.waiting, *dict(self.plan[1] if self.plan else ())} else ""

    def notice(self) -> str:
        if not self.gave_up:
            return ""
        return f"**The batch test gave no answer:** {self.gave_up}. One pull request lands at a time until it does."

    def line(self) -> str:
        if not self.on:
            return ""
        now = self.built or self.testing
        return f"Batch test: {_list(now.members)} on {now.ref}" if now else f"Batch test: {self.gave_up or 'none running'}"
