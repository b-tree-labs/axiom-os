"""Test the ready pull requests together with main before any of them lands (#2399).

With ``batch-test-checks`` set, RIVET no longer lands a batch and then learns from main's run
whether it was good. It merges the ready pull requests, oldest first, onto main's head on a
branch ``rivet-queue/<numbers>-<id>`` and lets the named checks run there:

* **Green:** the members land in the same order, pinned to the tested heads, and only while
  main is still the commit they were tested on. Main then holds exactly the tested tree, so
  its own run can skip what already passed.
* **Red, a test is named:** if the failing tests point at some members (their own file, or the
  file they are named for, changed there), the others are tested next, else the first half. If
  that passes it lands and the culprit is in the rest; if not, it is halved again. Eight pull requests take at most three
  more runs. The one left gets a failed ``RIVET batch test`` check on its head and is held
  until that head changes.
  When another pull request was already blamed for the same tests and is not in this batch, main
  itself is the suspect: its own check runs again first, and the one blamed is cleared.
* **Red, no test is named:** the run is repeated once. A step that fails twice on its own (a
  compile, a build) is searched for like a failing test. A lost runner, the network or a
  budget is not: the batch is given up, nobody is blamed, and one pull request lands as before.

Main may move while a batch is tested. The result still counts when the movement is unrelated
to every member (``rivet_unrelated``) and main's own checks passed on it. By the same rule a
pull request whose own required and batch checks really ran and passed lands without a batch.
A member that gets a new head, closes or is held leaves the batch, and the result still counts
for the others when what was tested of it is unrelated to them.

One pull request alone lands as before: main's run tests the same tree one step later. Unless
it changes ``batch_alone_paths``: checks that run only on a batch would never see it, so it is
tested as a batch of one. Not when those checks ran on it with main as it is now: a batch
would test the same tree again.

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
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import rivet_budget
import rivet_failures
import rivet_unrelated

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


_TEST_MARKS = re.compile(r"^test_|_unit$|_test$|\.(?:test|spec)$", re.I)


def _stem(path: str) -> str:
    """``test_crop_calendar.py``, ``CropCalendar.test.jsx``: the name of what it tests."""
    stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    while (shorter := _TEST_MARKS.sub("", stem)) != stem:
        stem = shorter
    return stem.lower()


def likely(files: Mapping[int, list[str] | None], tests: tuple[str, ...]) -> set[int]:
    """The members the failing tests point at: those that change a failing test's own file, else
    those that change the file it is named for. Empty when the names tell nothing."""
    own = {n for n, names in files.items() if any(rivet_failures.touches(names or (), t) for t in tests)}
    if own:
        return own
    stems = {_stem(rivet_failures.test_file(t)) for t in tests if "." in rivet_failures.test_file(t)}
    return {n for n, names in files.items() if any(_stem(name) in stems for name in names or ())}


def blamed(rollup: object) -> bool:
    """The batch test found this head at fault. A new head has no such check."""
    rows = [
        row for row in (rollup if isinstance(rollup, list) else [])
        if isinstance(row, Mapping) and row.get("name") == CHECK
    ]
    return bool(rows) and str(rows[-1].get("conclusion") or "").upper() == "FAILURE"


#: How long before the push that started its checks main may have been read for them.
_PUSH_MARGIN = timedelta(minutes=5)


def read_files(read, repo: str, number: int) -> list[str] | None:
    """What a pull request changes, old names included. None: unreadable or very many."""
    raw = read(["api", f"repos/{repo}/pulls/{number}/files?per_page=100",
                "--jq", "[.[] | .filename, (.previous_filename // empty)]"])
    return [str(f) for f in raw] if isinstance(raw, list) and len(raw) < 100 else None


def owed(files: list[str] | None, cfg) -> tuple[re.Pattern[str], ...]:
    """The batch checks that must have run on a pull request with these files before it may land
    without a batch. By parts: all. By files: what ``batch_alone_paths`` asks for its paths."""
    if cfg.land_unrelated != "files" or not cfg.batch_owed or files is None:
        return cfg.batch_checks
    asked = [check for check, paths in cfg.batch_owed if any(paths.search(name) for name in files)]
    return cfg.batch_checks if None in asked else tuple(dict.fromkeys(asked))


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
        #: Suspects of a search an urgent one interrupted. They do not share its run.
        self.doubted: set[int] = set()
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
        #: The green batch was tested on an older main than the one it lands on.
        self.kept = False
        #: Why some members of the batch no longer count. Empty: all of them do.
        self.partly = ""
        #: Allowed to land on their own checks in this pass.
        self.direct: set[int] = set()
        self._why_not: dict[tuple[str, str], str] = {}
        self._changed_files: dict[int, list[str] | None] = {}
        #: The own machines are down, so the next batch is urgent ones only, on GitHub's.
        self.hosted = False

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
        files = self._files(number)
        return files is None or any(p.search(name) for p in wanted for name in files)

    def _files(self, number: int) -> list[str] | None:
        if number not in self._changed_files:
            self._changed_files[number] = read_files(self.q._json, self.q.repo, number)
        return self._changed_files[number]

    def _all_files(self, numbers) -> list[str] | None:
        """What these change together. None when one of them is unreadable or shows nothing."""
        lists = [self._files(n) for n in numbers]
        return [f for files in lists for f in files] if all(lists) else None

    # ---- main moved: does the result still count?

    def _related(self, ours, theirs) -> str:
        cfg = self.q.cfg
        return rivet_unrelated.related(ours, theirs, cfg.shared_paths, parts=cfg.land_unrelated != "files")

    def _pushed(self, sha: str) -> tuple[str, set[str]]:
        """Main as it was when this head was pushed, and the pull request's runs on the head.

        Those runs test the head merged with main as of the push or later, so main's movement
        counts from there. Main's own list of moves says where it was: commit dates do not, a
        commit can be older than its landing. Empty when either is unreadable."""
        import rivet_queue

        api = f"repos/{self.q.repo}"
        seen = self.q._json(["api", f"{api}/actions/runs?head_sha={sha}&event=pull_request&per_page=100",
                             "--jq", "{total: .total_count, runs: [.workflow_runs[] | {id, at: .created_at}]}"])
        runs = seen.get("runs") if isinstance(seen, Mapping) else None
        if not isinstance(runs, list) or not runs or seen.get("total") != len(runs):
            return "", set()
        times = [rivet_queue._parse_time(run.get("at")) for run in runs]
        moves = self.q._json(["api", f"{api}/activity?ref=refs/heads/{self.q.default}&per_page=100",
                              "--jq", "[.[] | {at: .timestamp, after}]"])
        if None in times or not isinstance(moves, list):
            return "", set()
        push = min(times) - _PUSH_MARGIN
        before = [(at, str(m.get("after") or "")) for m in moves if (at := rivet_queue._parse_time(m.get("at")))
                  and at <= push]
        return (max(before)[1] if before else ""), {str(run.get("id")) for run in runs}

    def _ran(self, record: Record) -> set[str] | None:
        """The workflow files that test this batch, the ones they call included. None: unreadable."""
        seen = self.q._json(["api", f"repos/{self.q.repo}/actions/runs?head_sha={record.tip}&per_page=100", "--jq",
                             "[.workflow_runs[] | .path, (.referenced_workflows // [])[].path]"])
        if not isinstance(seen, list) or not seen:
            return None
        return {str(path).split("@")[0].rpartition(".github/")[2] for path in seen}

    def _matters(self, start: str, numbers, *, straight: bool, ran: set[str] | None = None) -> str:
        """Why main's movement since ``start`` may matter to these. Empty when it is unrelated.

        For a pull request ``start`` is its head: GitHub then compares from the merge base.
        ``straight``: main must contain ``start``, or its history was rewritten.
        ``ran``: the workflows that gave the result. A change to any other one cannot matter to it."""
        cfg = self.q.cfg
        if not cfg.land_unrelated:
            return "land_unrelated is off"
        seen = self.q._json(["api", f"repos/{self.q.repo}/compare/{start}...{self.tip}", "--jq",
                             "{status, commits: .total_commits, files: [(.files // [])[] | .filename, "
                             "(.previous_filename // empty)]}"])
        if not isinstance(seen, Mapping) or not isinstance(seen.get("files"), list):
            return "the movement could not be read"
        if straight and seen.get("status") not in {"ahead", "identical"}:
            return f"{self.q.default} no longer contains {start[:7]}"
        if not isinstance(seen.get("commits"), int) or seen["commits"] > cfg.unrelated_max_commits:
            return f"more than {cfg.unrelated_max_commits} commits"
        files = seen["files"] if len(seen["files"]) < 300 else None  # GitHub lists no more than 300
        if seen["commits"] and not files:
            files = None
        if files and ran is not None:
            files = [f for f in files if not re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", f)
                     or f.removeprefix(".github/") in ran]
        return self._related(self._all_files(numbers), files)

    def _stale(self, record: Record) -> str:
        """Why a batch tested on an older main does not count any more."""
        limit = timedelta(minutes=self.q.cfg.unrelated_max_minutes)
        if record.started is None or self.q.now - record.started > limit:
            return f"built more than {self.q.cfg.unrelated_max_minutes:g} minutes ago"
        return self._matters(record.base, dict(record.members), straight=True, ran=self._ran(record))

    def _needs_test(self, number: int, sha: str) -> str:
        """Why its own checks are not enough to land it on main as it is now. Empty: they are."""
        key = (sha, self.tip)
        if key not in self._why_not:
            self._why_not[key] = self._judge_own(number, sha)
        return self._why_not[key]

    def _only_waits_for_main(self, member: tuple[int, str]) -> bool:
        """Alone, it lands on its own checks once main's have passed: a run would only repeat them."""
        number, sha = member
        return not self._needs_batch(number) or not self._judge_own(number, sha, settled=True)

    def _judge_own(self, number: int, sha: str, *, settled: bool = False) -> str:
        import rivet_queue

        row = self.q.rows.get(number) or {}
        if not (settled or self.q.main.state in {"green", "none"}) or row.get("headRefOid") != sha:
            return "main or its head is not settled"
        by_files, runs = self.q.cfg.land_unrelated == "files", set()
        start = sha
        if by_files:
            start, runs = self._pushed(sha)
            if not start:
                return f"where {self.q.default} was when it was pushed could not be read"
        why = self._matters(start, [number], straight=by_files)
        if why and not by_files:
            # That counts from where the branch began. Its checks ran on it merged with main as of
            # the push: when main is still that commit, a batch of one would test the same tree.
            pushed, seen_runs = self._pushed(sha)
            if pushed and pushed == self.tip:
                why, runs = "", seen_runs
        beside = self.under_way()
        if not why and beside:
            why = self._related(self._files(number), self._all_files(beside))
        if why:
            return why
        rows = {r.name: r for r in rivet_queue.check_rows(row.get("statusCheckRollup"))}
        # By files a required check only has to be green, as for any landing.
        needed = {n for n in self.q.required if not by_files and rivet_queue.counts(n, self.q.required, self.q.cfg)}
        for pattern in owed(self._files(number), self.q.cfg):
            needed |= {n for n in rows if pattern.search(n)} or {pattern.pattern}
        for name in sorted(needed):
            seen = rows.get(name)
            job = self.q._json(["api", f"repos/{self.q.repo}/actions/jobs/{seen.job_id}"]) if seen and seen.job_id else None
            if seen is None or not rivet_queue.really_ran(seen, job) or (runs and seen.run_id not in runs):
                return f"{name} did not really run on it"
        return ""

    def _checks(self, record: Record):
        return self._checks_on(record.tip)

    def _checks_on(self, sha: str):
        import rivet_queue

        raw = self.q._json(
            ["api", f"repos/{self.q.repo}/commits/{sha}/check-runs?per_page=100", "--jq", ".check_runs"]
        )
        return rivet_queue.check_rows(raw) if isinstance(raw, list) else None

    def _going(self, record: Record) -> tuple[str, ...]:
        return tuple(sorted({r.run_id for r in self._checks(record) or [] if r.state == "pending" and r.run_id}))

    def _changed(self, record: Record) -> dict[tuple[int, str], str]:
        """The members that are no longer what was tested, and why. Empty when all are."""
        found: dict[tuple[int, str], str] = {}
        for number, sha in record.members:
            row, reason = self.q.rows.get(number), self.q.reasons.get(number)
            if row is None:
                found[number, sha] = f"#{number} is no longer open"
            elif str(row.get("headRefOid") or "") != sha:
                found[number, sha] = f"#{number} has a new head"
            elif number in self.q.excluded or (reason is not None and reason.kind == "held"):
                found[number, sha] = f"#{number} may not land now"
        return found

    def _tested_files(self, record: Record, sha: str) -> list[str] | None:
        """What a member changed at the head that was tested. Its list on GitHub shows the new one."""
        seen = self.q._json(["api", f"repos/{self.q.repo}/compare/{record.base}...{sha}", "--jq",
                             "[(.files // [])[] | .filename, (.previous_filename // empty)]"])
        return [str(f) for f in seen] if isinstance(seen, list) and 0 < len(seen) < 300 else None

    def _without(self, record: Record, gone: Mapping[tuple[int, str], str]) -> Record | None:
        """The same test without the members that changed. None: its result says nothing about the
        others. They were tested with the old heads beside them, so those must not matter to them.

        One late push threw away a batch that had passed, twice in 20 minutes, and both times it
        changed documents only (SoilMetrix, 2026-12-30, #3022)."""
        left = tuple(m for m in record.members if m not in gone)
        if not left or record.suspects or not self.q.cfg.land_unrelated:
            return None
        ours = self._all_files(n for n, _ in left)
        if any(self._related(ours, self._tested_files(record, sha)) for _, sha in gone):
            return None
        return replace(record, members=left)

    def _judge(self, record: Record) -> None:
        import rivet_queue

        self.kept = record.base != self.q.main.sha
        if self.kept:
            why = self._stale(record)
            if why:
                if not self.focus:
                    self._drop(record, f"{self.q.default} moved since it was built ({why})", self._going(record))
                return
            print(f"batch {_list(record.members)}: kept; {self.q.default} moved from {record.base[:7]} to "
                  f"{self.tip[:7]} only in files unrelated to it")
        if self.focus:
            self.testing = record  # a landing pass decides; a report on one pull request waits
            return
        gone = self._changed(record)
        if gone:
            why = "; ".join(gone.values())
            smaller = self._without(record, gone)
            if smaller is None:
                self._drop(record, why, self._going(record))
                return
            print(f"batch {_list(record.members)}: {why}; the result still counts for {_list(smaller.members)}")
            record = smaller
            self.kept = True  # what lands is not the tree that was tested: main's own run comes next
            self.partly = why
        if self.q.main.state not in {"green", "none"}:
            # Main's own checks come first: on a broken main every batch fails, and the pull
            # requests in it are not the reason.
            self.testing = record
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
        if self.partly:  # the one that changed may be the reason: test the others afresh
            self._drop(record, f"it failed, and {self.partly}", self._going(record))
            return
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
        elif self._ask_main(record, tuple(tests), {row.name for row in failing}):
            self.testing = record
            return
        found = tuple(tests)
        self._drop(record, f"{names} failed: {', '.join(found[:3])}")
        if len(record.members) == 1:
            self._blame(record.members[0], found, record.base)
        else:
            # Urgent ones first, so they are the first to be cleared and land.
            suspects = tuple(sorted(record.members, key=lambda m: not self.q.urgent(m[0])))
            self.plan = (self._next_step(suspects, found, {row.name for row in failing}), suspects, found)

    def _ask_main(self, record: Record, tests: tuple[str, ...], names: set[str]) -> bool:
        """Another pull request was blamed for these very tests and is not in this batch. Then it
        was likely main: a date, a service or a dependency moved. Main's own check runs once more
        before anybody is searched for. True while that is so; one that passes, or already ran
        again, leaves the search as it was.

        On 2027-01-01 the year changed under eight tests. Six batches with different members failed
        on them in two hours, and two pull requests were blamed in turn (SoilMetrix)."""
        if not self._acts:
            return False
        members = dict(record.members)
        cleared = [
            (number, check) for number, row in sorted(self.q.rows.items())
            if number not in members and blamed(row.get("statusCheckRollup"))
            and (check := self._blamed_for(str(row.get("headRefOid") or ""), tests))
        ]
        if not cleared:
            return False
        runs = {row.run_id for row in self._checks_on(self.q.main.sha) or () if row.name in names and row.run_id}
        if not any([self.q._rerun(run_id) for run_id in sorted(runs) if self.q._attempt(run_id) == 1]):
            return False
        others = ", ".join(f"#{number}" for number, _ in cleared)
        print(f"batch {_list(record.members)}: {tests[0]} also failed with {others}, which is not in it; "
              f"{self.q.default}'s own checks run again before RIVET looks for a culprit")
        for number, check in cleared:
            good, out = self.q._gh([
                "api", "-X", "PATCH", f"repos/{self.q.repo}/check-runs/{check}", "-f", "conclusion=neutral",
                "-f", "output[title]=Not its fault: the same tests fail without it",
                "-f", f"output[summary]={_list(record.members)} failed the same tests without this pull request, so "
                f"RIVET is testing {self.q.default} itself. This one joins a later batch.",
            ])
            if not good:
                print(f"::warning::#{number} could not be cleared: {out.strip()[:160]}")
        return True

    def _blamed_for(self, sha: str, tests: tuple[str, ...]) -> str:
        """The check that blames this head for some of these tests and no others. Empty: none does."""
        name = CHECK.replace(" ", "%20")
        seen = self.q._json(["api", f"repos/{self.q.repo}/commits/{sha}/check-runs?check_name={name}&filter=latest",
                             "--jq", "[.check_runs[] | {id, summary: .output.summary}]"]) if sha else None
        for check in seen if isinstance(seen, list) else ():
            named = set(re.findall(r"^- `([^`]+)`$", str(check.get("summary") or ""), re.M))
            if named and named <= set(tests):
                return str(check.get("id") or "")
        return ""

    def _next_step(self, suspects: Members, tests: tuple[str, ...], failed: Iterable[str] = ()) -> Members:
        """Who is tested next. When the failing tests, or the paths the failed checks are there for
        (``batch_alone_paths``), leave one or a few under suspicion, all the others: if they pass
        they land together, and one left over is at fault without a run of its own. Otherwise half
        of those under suspicion, and everybody who is not."""
        covered = self._covered(suspects, failed)
        pointed = likely({n: self._files(n) for n, _ in covered}, tests)
        if not pointed and len(covered) == 1:
            pointed = {covered[0][0]}
        others = tuple(m for m in suspects if m[0] not in pointed)
        if pointed and others:
            return others
        first = {n for n, _ in _half(covered)}
        cleared = {n for n, _ in suspects} - {n for n, _ in covered}
        return tuple(m for m in suspects if m[0] in first | cleared)

    def _covered(self, suspects: Members, failed: Iterable[str]) -> Members:
        """The suspects that change what a failed check is there for: it would not have run for the
        others. All of them when that is not written down for every failed check, when a file list
        cannot be read, or when it leaves nobody."""
        asked: list[re.Pattern[str]] = []
        for name in failed:
            paths = [where for check, where in self.q.cfg.batch_owed if check is not None and check.search(name)]
            if not paths:
                return suspects
            asked += paths
        kept = []
        for member in suspects:
            files = self._files(member[0])
            if files is None or any(where.search(name) for where in asked for name in files):
                kept.append(member)
        return tuple(kept) if asked and kept else suspects

    def _filling(self, members: Members) -> bool:
        """A new batch waits while company is on its way: a run costs the same for one as for
        eight. Only for pull requests whose own checks are running, because their end wakes
        RIVET. Replayed on 238 landings of four days that is a quarter fewer runs and no later
        landing, since a shorter queue gives back what the wait takes."""
        cfg = self.q.cfg
        fill = min(cfg.batch_fill, cfg.batch_size)
        coming = sorted(self.q.checking - {n for n, _ in members})
        if not members or not coming or len(members) >= fill or cfg.batch_fill_minutes <= 0:
            return False
        if self.q.budget.state != "ok" or any(self.q.urgent(n) for n, _ in members):
            return False  # a short budget has its own, longer wait
        # Nothing is remembered: the wait counts from when a member's own last check ended.
        since = [rivet_budget.ready_since(self.q.rows.get(n) or {}) for n, _ in members]
        if None in since:
            return False
        by = min(since) + timedelta(minutes=cfg.batch_fill_minutes)
        if self.q.now >= by:
            return False
        named = ", ".join(f"#{n}" for n in coming[:3]) + (" and others" if len(coming) > 3 else "")
        why = (f"ready; {named} may be soon, and tested together they cost one run. It waits for {fill} "
               f"or until {by.astimezone(UTC):%H:%M} UTC; label it urgent to start now")
        print(f"batch {_list(members)}: {why}")
        for number, _ in members:
            self.q._set(number, "queued", why)
        return True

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
        if self.q.urgent(number) and self._goes_first(number):
            self.waiting[number] = sha
            return "urgent: RIVET tests it next, ahead of the others"
        if self.testing is not None:
            members = self.testing.members
            if number not in self.under_way() and self._lands_directly(number, sha):
                return ""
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
                return f"{self.q.default} moved since the batch was tested; the next pass sees if the result still counts"
            return ""
        if self.alone and not self.q.landed_numbers:
            return ""
        if self._lands_directly(number, sha):
            return ""
        self.waiting[number] = sha
        return f"it joins the batch RIVET tests with {self.q.default} next"

    def _goes_first(self, number: int) -> bool:
        """An urgent one does not wait behind a batch still being tested, nor behind the search for
        a bad one: that test is given up. One that already passed lands first; it is minutes away."""
        if not self._acts or self.gave_up or self.green is not None:
            return False
        if self.testing is not None:
            if any(self.q.urgent(n) for n in self.under_way()) or self._lands_directly(number, self.q.rows[number]["headRefOid"]):
                return False
            self._drop(self.testing, f"#{number} is urgent and goes first", self._going(self.testing))
            self.doubted = {n for n, _ in self.testing.suspects}
            self.testing = None
            return True
        if self.plan is not None:
            if any(self.q.urgent(n) for n in self.under_way()):
                return False  # the search is about an urgent one: starting over would never end
            self.doubted = {n for n, _ in self.plan[1]}
            self.plan = None
            return True
        return False

    def test_meanwhile(self, number: int, sha: str) -> None:
        """Only main's own checks hold it back, and they need no company: test it now, with main
        as it is. It still lands only when main has passed too."""
        if self.on and not (self.unread or self.testing or self.green or self.plan or self.gave_up):
            self.waiting[number] = sha

    def _lands_directly(self, number: int, sha: str) -> bool:
        """Its own checks tested it, and nothing on main since then, what landed earlier in
        this pass included, or in the batch under test is related to it."""
        if self._needs_test(number, sha) or not self._main_is(self.tip):
            return False
        self.direct.add(number)
        print(f"#{number}: lands without a batch; its own checks ran and passed, and {self.q.default} "
              "moved only in files unrelated to it")
        return True

    def landed(self, oid: str) -> None:
        self.tip = oid
        self.waited = 0

    def wait_for(self, number: int, sha: str) -> bool:
        """Wait a little for the next member of a batch that passed, or for one that lands on its
        own checks. False: do not try again.

        RIVET's claim label starts the workflows that listen for labels, a required check among
        them, and GitHub refuses the merge until that run ends. Giving up there throws away the
        result for every member behind it (SoilMetrix, 2026-12-26: a 17-minute run for one landing).
        """
        if not self._acts or self.waited >= _SETTLE_SECONDS:
            return False
        if self.green is not None:
            ahead = [m for m in self.green.members if m[0] not in self.q.landed_numbers]
            if not ahead or ahead[0] != (number, sha):
                return False
        elif self.unread or self.plan is not None or self.gave_up or number in self.under_way() or self._needs_test(number, sha):
            return False
        pause = min(5 + self.waited // 2, _SETTLE_SECONDS - self.waited)
        self.waited += pause
        print(f"#{number}: tested, but a check just restarted; trying again in {pause} s")
        self.sleep(pause)
        return self._main_is(self.tip)

    # ---- after the merges

    def finish(self) -> None:
        """Start the next test. Only from a main that is known good: untouched in this pass, or
        moved by a batch that landed whole. One whose checks still run may turn out good."""
        if not self._acts or self.unread or self.testing is not None or self.gave_up:
            return
        landed = set(self.q.landed_numbers)
        first = {n: sha for n, sha in self.waiting.items() if self.q.urgent(n)}
        # The others fill the run: tested alone, each urgent one held up everything behind it for
        # a whole run (SoilMetrix, 2026-12-30: batches of two with forty waiting). Only an outage
        # is worth a run of its own, and not when the budget is short.
        self.hosted = self.q.own.only_urgent(first)
        if first and not self.hosted and (self.q.budget.state != "ok" or not any(self.q.outage(n) for n in first)):
            others = sorted((n, sha) for n, sha in self.waiting.items() if n not in first and n not in self.doubted)
            first |= dict(others[: max(self.q.cfg.batch_size - len(first), 0)])
        members, suspects, tests = tuple(sorted((first or self.waiting).items())), (), ()
        if self.green is not None:
            if not landed and self.q._gate(()):
                return  # main is busy with something else; the result still stands
            if self.moved and not landed and self.q.cfg.land_unrelated:
                return  # the next pass sees what moved
            whole = {n for n, _ in self.green.members} == landed
            self._drop(self.green, "landed" if whole else "not every member could land")
            if self.moved or (landed and (self.kept or not whole)):
                return  # nobody has tested this main as a whole yet
            rest = tuple(m for m in self.green.suspects if m not in self.green.members)
            if whole and len(rest) == 1:
                self._blame(rest[0], self.green.tests, self.tip)
                members = tuple(m for m in members if m != rest[0])
            elif whole and rest:
                members, suspects, tests = _half(rest), rest, self.green.tests
        elif landed:
            if not landed <= self.direct:
                return
            # Main as it was before them is the last one that passed. Build there: the next pass
            # keeps the batch, because what landed is unrelated to these.
            near = self._all_files(landed)
            apart = tuple(m for m in members if not self._related(self._files(m[0]), near))
            whole = len(apart) == len(members)
            if whole:
                self.tip = self.q.main.sha
            # Otherwise test all of them with main as it is now, as the next pass would while main's
            # own checks run; nothing lands before those pass. Left to the next pass, they waited
            # for as long as each pass landed another one (SoilMetrix, 2026-12-30: a crash fix).
            if not members or (len(members) == 1 and not self._needs_batch(members[0][0])):
                return  # alone it needs no batch. One that always does would starve here: each
                #         pass lands another one directly
        elif self.plan is not None:
            members, suspects, tests = self.plan
        if self.q.main.state == "running" and len(members) == 1 and not suspects and self._only_waits_for_main(members[0]):
            return
        if not suspects and self._filling(members):
            return
        if members and not landed and self.green is None:
            # A pass takes minutes and something else may have landed since it began. A batch
            # built on the older main is thrown away by the next pass (SoilMetrix, 2026-12-30).
            good, out = self.q._gh(["api", f"repos/{self.q.repo}/git/ref/heads/{self.q.default}", "--jq", ".object.sha"])
            if good and out.strip():
                self.tip = out.strip()
        if members and self.q.main.state in {"green", "none", "running"}:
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
            if self.hosted and all(self.q.urgent(n) for n, _ in kept):
                self.q.own.allow([PREFIX + name])  # before the push that starts its runs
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
