"""Why a pull request is red, when the reason is not the pull request (#2930, #2935).

The queue calls ``review`` once per full pass with the pull requests whose counted checks
failed. Each failed job's log says one of three things:

* **Infrastructure.** No test failed; the runner was lost, or a registry or the network
  refused. One pull request: its failed jobs are rerun once. Several at once: the oldest is
  the probe and the rest wait, so an outage costs one rerun and not one each. When the probe
  fails the same way, one issue is opened and nothing is rerun until the check passes
  somewhere; then the waiting ones are rerun.
* **A test that also fails on another, unrelated pull request.** Main or a dependency moved.
  One issue per check names the tests, the pull requests, the packages that changed since the
  check last passed on main, and an open pull request that looks like the fix. When main
  passes the check again, each affected branch is brought up to date once.
* **The same last words on three or more pull requests that share no file**, from a check that
  has passed nowhere since. The pipeline is broken (#2287). It needs no test name and the check
  need not be required: the ones that are not are exactly the ones nobody watches.
* **Anything else** is the pull request's own failure and is left exactly as before.

"Unrelated" is strict: a pull request that changes the failing test's file does not count, and
at least two of them must share no changed file. Whatever cannot be read counts as the pull
request's own failure. The incident issue is the only memory (a runner keeps none).
"""

from __future__ import annotations

import json
import re
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta

LABEL = "rivet:incident"
_STATE = re.compile(r"<!-- rivet-incident (\{.*?\}) -->", re.S)

#: Job logs read in one pass. A log is about a second; a pass stays short on a bad day.
MAX_LOGS = 16
_MAX_LISTED = 8
#: A failure older than this says nothing about main or the runners today.
MAX_AGE = timedelta(days=14)

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_STAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z ?")
_PYTEST = re.compile(r"^(?:FAILED|ERROR) ([\w./\[\]-]+\.py(?:::\S+)?)")
_VITEST = re.compile(r"^\s*FAIL\s+(?:\|[^|]*\|\s+)?(\S+\.(?:test|spec)\.[cm]?[jt]sx?)(?:\s+>\s+(.+?))?\s*$")
#: A test runner's own word that tests failed, in a log whose test names were not recognised.
_SOME_TEST = re.compile(r"\b[1-9]\d* (?:failed|failing|errors?)\b|^--- FAIL|test result: FAILED", re.I)
_ERROR_LINE = "##[error]"
_WINDOW = 40

#: This many unrelated pull requests failing a check the same way is the pipeline's fault.
PIPELINE_MIN = 3
#: Logs read for one check when looking for that.
_PIPELINE_LOGS = 6
_CLOSING_LINES = 6
_VARIES = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{7,}\b|\d+")
_EXIT = re.compile(r"^(?:##\[error\])?(?:Process completed with exit code|exit) #\.?$")

_INFRA = (
    ("the registry refused the login", re.compile(
        r"unauthorized: (?:incorrect username or password|authentication required)|"
        r"denied: requested access to the resource is denied", re.I)),
    ("the registry's rate limit was reached", re.compile(r"toomanyrequests|pull rate limit", re.I)),
    ("the runner was lost", re.compile(
        r"runner has received a shutdown signal|lost communication with the server|"
        r"exit code 137\b", re.I)),
    ("the network failed", re.compile(
        r"TLS handshake timeout|Temporary failure in name resolution|Could not resolve host|"
        r"net/http: request canceled while waiting for connection", re.I)),
)

_PIP = re.compile(r"^Successfully installed (.+)$")
_UV = re.compile(r"^ \+ ([A-Za-z0-9._-]+)==(\S+)$")
_PIP_ITEM = re.compile(r"^(.+)-(\d[^-]*)$")


@dataclass(frozen=True)
class Reading:
    #: tests, infra or other
    kind: str
    tests: tuple[str, ...] = ()
    infra: str = ""


@dataclass
class Red:
    """One red pull request and what its failed counted checks said."""

    number: int
    row: Mapping
    failing: tuple
    readings: dict[str, Reading] = field(default_factory=dict)

    def started(self, name: str) -> str:
        return next((c.started for c in self.failing if c.name == name), "")

    @property
    def all_infra(self) -> bool:
        return bool(self.readings) and all(r.kind == "infra" for r in self.readings.values())


@dataclass
class Incident:
    number: int
    key: str
    pulls: list[int]
    refreshed: list[int]
    body: str = ""


def _lines(log: str) -> list[str]:
    return [_ANSI.sub("", _STAMP.sub("", line)) for line in (log or "").splitlines()]


def read_log(log: str) -> Reading:
    """What a failed job's log says. A named failing test wins over everything else."""
    lines = _lines(log)
    tests: dict[str, None] = {}
    for line in lines:
        found = _PYTEST.match(line)
        if found:
            tests.setdefault(found.group(1).rstrip(","), None)
            continue
        found = _VITEST.match(line)
        if found:
            tests.setdefault(" > ".join(part for part in found.groups() if part), None)
    if tests:
        return Reading("tests", tuple(tests))
    # Only what stands right above the step's error counts: a passing test may print any of it.
    near: list[str] = []
    for at, line in enumerate(lines):
        if line.startswith(_ERROR_LINE):
            near.extend(lines[max(0, at - _WINDOW): at + 1])
    if any(_SOME_TEST.search(line) for line in near):
        return Reading("other")
    for name, pattern in _INFRA:
        if any(pattern.search(line) for line in near):
            return Reading("infra", infra=name)
    return Reading("other")


def last_words(log: str) -> tuple[str, ...]:
    """What a failed job said as it stopped, without numbers and ids, so two logs compare.

    Its failing tests when it named some. Empty when it only gave an exit code: two jobs that
    say nothing have nothing in common.
    """
    named = read_log(log).tests
    if named:
        return tuple(sorted(named))
    lines = [line.strip() for line in _lines(log) if line.strip()]
    at = next((i for i, line in enumerate(lines) if line.startswith(_ERROR_LINE)), None)
    if at is None:
        return ()
    said = [line for line in lines[max(0, at - _CLOSING_LINES): at + 1] if not line.startswith("##[endgroup]")]
    plain = tuple(_VARIES.sub("#", line) for line in said)
    return plain if any(not _EXIT.match(line) for line in plain) else ()


def apart(changed: Mapping[int, Iterable[str]]) -> list[int]:
    """Pull requests of which no two share a changed file (docs and changelogs aside)."""
    taken: set[str] = set()
    chosen: list[int] = []
    for number in sorted(changed):
        files = _code(changed[number])
        if not files & taken:
            chosen.append(number)
            taken |= files
    return chosen


def packages(log: str) -> dict[str, str]:
    """Package versions pip or uv said it installed."""
    found: dict[str, str] = {}
    for line in _lines(log):
        listed = _PIP.match(line)
        for item in listed.group(1).split() if listed else ():
            split = _PIP_ITEM.match(item)
            if split:
                found[split.group(1).lower()] = split.group(2)
        added = _UV.match(line)
        if added:
            found[added.group(1).lower()] = added.group(2)
    return found


def moved(before: str, after: str) -> list[str]:
    old, new = packages(before), packages(after)
    return [f"{name} {old[name]} -> {new[name]}" for name in sorted(old.keys() & new.keys()) if old[name] != new[name]]


def test_file(test: str) -> str:
    return test.split(" > ", 1)[0].split("::", 1)[0]


def touches(files: Iterable[str], test: str) -> bool:
    """A test id is relative to where the runner started, so the end of the path decides."""
    path = test_file(test).removeprefix("./")
    return any(name == path or name.endswith("/" + path) for name in files)


def _code(files: Iterable[str]) -> set[str]:
    return {name for name in files if not name.lower().endswith((".md", ".rst", ".txt"))}


def unrelated(changed: Mapping[int, Iterable[str]]) -> bool:
    """At least two of the pull requests share no changed file (docs and changelogs aside)."""
    sets = [_code(files) for files in changed.values()]
    return any(not (one & two) for at, one in enumerate(sets) for two in sets[at + 1:])


def _when(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


def _later(one: str, two: str) -> bool:
    first, second = _when(one), _when(two)
    return first is not None and second is not None and first > second


class Review:
    """One pass over the red pull requests. Every GitHub call goes through the queue."""

    def __init__(self, queue, owners: tuple[str, ...] = ()) -> None:
        self.q = queue
        self.repo = queue.repo
        self.owners = owners
        self._files: dict[int, list[str] | None] = {}
        self._main: dict[str, tuple[str, str]] = {}
        self._logs: dict[str, str] = {}
        self._read = 0
        #: The failed checks of each pull request that an open incident accounts for.
        self._explained: dict[int, set[str]] = {}

    # ---- reads

    def _log(self, job: str) -> str:
        if job not in self._logs:
            args = ["api", f"repos/{self.repo}/actions/jobs/{job}/logs"]
            good, out = self.q._gh(args)
            if not good and "allow-escape-sequences" in out:
                good, out = self.q._gh([*args, "--allow-escape-sequences"])
            if not good or not out.strip():
                # A lost runner uploads no log; GitHub says so in the job's annotations.
                notes = self.q._json(["api", f"repos/{self.repo}/check-runs/{job}/annotations",
                                      "--jq", "[.[].message]"])
                out = "\n".join(f"{_ERROR_LINE}{note}" for note in notes) if isinstance(notes, list) else ""
            self._logs[job] = out
        return self._logs[job]

    def _changed(self, number: int) -> list[str] | None:
        """The files a pull request changes. None when unreadable or too many to read."""
        if number not in self._files:
            raw = self.q._json(["api", f"repos/{self.repo}/pulls/{number}/files?per_page=100",
                                "--jq", "[.[].filename]"])
            self._files[number] = [str(f) for f in raw] if isinstance(raw, list) and 0 < len(raw) < 100 else None
        return self._files[number]

    def _main_pass(self, check) -> tuple[str, str]:
        """The check's newest passing job on main: its id and when it started."""
        if check.name in self._main:
            return self._main[check.name]
        answer = ("", "")
        flow = self.q._json(["api", f"repos/{self.repo}/actions/runs/{check.run_id}", "--jq", "{id: .workflow_id}"])
        if isinstance(flow, Mapping) and flow.get("id"):
            runs = self.q._json(
                ["api", f"repos/{self.repo}/actions/workflows/{flow['id']}/runs"
                        f"?branch={self.q.default}&event=push&status=success&per_page=1",
                 "--jq", "[.workflow_runs[].id]"])
            if isinstance(runs, list) and runs:
                jobs = self.q._json(
                    ["api", f"repos/{self.repo}/actions/runs/{runs[0]}/jobs?per_page=100",
                     "--jq", "[.jobs[] | {id, name, conclusion, started_at}]"])
                for job in jobs if isinstance(jobs, list) else []:
                    if job.get("name") == check.name and job.get("conclusion") == "success":
                        answer = (str(job.get("id") or ""), str(job.get("started_at") or ""))
        self._main[check.name] = answer
        return answer

    def open_incidents(self) -> dict[str, Incident]:
        raw = self.q._json(["issue", "list", "--repo", self.repo, "--label", LABEL, "--state", "open",
                            "--limit", "50", "--json", "number,body"])
        found: dict[str, Incident] = {}
        for item in raw if isinstance(raw, list) else []:
            match = _STATE.search(str(item.get("body") or ""))
            try:
                state = json.loads(match.group(1)) if match else {}
            except json.JSONDecodeError:
                state = {}
            if state.get("key"):
                found[state["key"]] = Incident(
                    int(item["number"]), state["key"], [int(n) for n in state.get("pulls") or []],
                    [int(n) for n in state.get("refreshed") or []], str(item.get("body") or ""))
        return found

    def _check_of(self, number: int, name: str):
        from rivet_queue import check_rows

        row = self.q.rows.get(number) or {}
        return next((c for c in check_rows(row.get("statusCheckRollup")) if c.name == name), None)

    def _elsewhere(self, name: str, state: str, after: str) -> bool:
        """The same check is in ``state`` on another open pull request, started after ``after``."""
        for number in self.q.rows:
            check = self._check_of(number, name)
            if check is not None and check.state == state and _later(check.started, after):
                return True
        return False

    # ---- the pass

    def run(self, reds: list[tuple[int, Mapping, tuple]], updates: list[int]) -> None:
        found: list[Red] = []
        # Newest failure first, so long-abandoned pull requests never use up the log reads.
        for number, row, failing in sorted(reds, key=lambda r: max(c.started for c in r[2]), reverse=True):
            begun = _when(max(c.started for c in failing))
            if begun is None or self.q.now - begun > MAX_AGE:
                continue
            red = Red(number, row, failing)
            for check in failing:
                if check.state != "fail" or not check.job_id or self._read >= MAX_LOGS:
                    red.readings[check.name] = Reading("other")
                    continue
                self._read += 1
                red.readings[check.name] = read_log(self._log(check.job_id))
            found.append(red)
        found.sort(key=lambda red: red.number)
        incidents = self.open_incidents()
        kept: set[str] = set()
        self._infra(found, incidents, kept)
        self._shared(found, incidents, kept, updates)
        self._pipeline(found, incidents, kept)
        self._close(incidents, kept)

    def _infra(self, found: list[Red], incidents: dict[str, Incident], kept: set[str]) -> None:
        groups: dict[str, list[Red]] = {}
        for red in found:
            if red.all_infra:
                groups.setdefault(next(iter(red.readings.values())).infra, []).append(red)
        for why, members in groups.items():
            key = f"infra:{why}"
            known = incidents.get(key)
            attempts = {red.number: [self.q._attempt(c.run_id) for c in red.failing] for red in members}
            fresh = [red for red in members if set(attempts[red.number]) == {1}]
            tried = [red for red in members if max(attempts[red.number]) > 1]
            waiting: list[Red] = []
            failed: list[Red] = []
            for red in members:
                # An attempt that could not be read is never rerun: no loop on an unknown.
                probe = red in fresh and known is None and not tried and red is fresh[0] and (
                    len(members) == 1
                    or not any(self._elsewhere(c.name, "pending", c.started) for c in red.failing))
                back = min(attempts[red.number]) >= 1 and max(attempts[red.number]) <= 2 and (
                    red in fresh or known is not None) and self._recovered(red, known)
                names = ", ".join(sorted(red.readings))
                if (probe or back) and self._rerun_all(red):
                    self.q._set(red.number, "queued", f"infrastructure: {why} in {names}, not a failure of this "
                                "pull request; rerunning it once")
                    self.q.excluded.add(red.number)
                else:
                    (failed if red in tried else waiting).append(red)
            incident = known
            if known is not None or (failed and len(members) >= 2):
                kept.add(key)
                incident = self._publish(
                    key, known, [red.number for red in members], f"RIVET: {why} on several pull requests",
                    [f"Checks fail before any test runs: **{why}**. The same thing happened again after a rerun, "
                     "so RIVET has stopped rerunning.",
                     "",
                     "**What to check:** " + _HINTS[why],
                     "",
                     "RIVET reruns the waiting pull requests by itself once the check passes on any of them."],
                    known.refreshed if known else [])
            for red in [*failed, *waiting]:
                names = ", ".join(sorted(red.readings))
                where = f"; see #{incident.number}" if incident else ""
                kind = "queued" if red in waiting else "held"
                then = ("RIVET reruns it when the check passes elsewhere" if red in waiting
                        else "it failed the same way after a rerun")
                self.q._set(red.number, kind, f"infrastructure: {why} in {names}, not a failure "
                            f"of this pull request; {then}{where}")
                self.q.excluded.add(red.number)

    def _recovered(self, red: Red, known: Incident | None) -> bool:
        """Every check that failed has since passed on another pull request, or on main."""
        return all(
            self._elsewhere(c.name, "pass", c.started)
            or (known is not None and _later(self._main_pass(c)[1], c.started))
            for c in red.failing
        )

    def _rerun_all(self, red: Red) -> bool:
        """Two failed checks are often one run: rerun each run once."""
        return all([self.q._rerun(run) for run in sorted({c.run_id for c in red.failing})])

    def _shared(self, found: list[Red], incidents: dict[str, Incident], kept: set[str], updates: list[int]) -> None:
        by_check: dict[str, dict[str, list[Red]]] = {}
        for red in found:
            for name, reading in red.readings.items():
                for test in reading.tests:
                    by_check.setdefault(name, {}).setdefault(test, []).append(red)
        explained = self._explained
        groups: dict[str, tuple[list[str], list[Red]]] = {}
        for name, tests in by_check.items():
            if name in self.q.main.failing:
                continue  # main is red on it: the queue already says so and pauses
            known = incidents.get(f"check:{name}")
            shared: list[str] = []
            members: dict[int, Red] = {}
            for test, reds in tests.items():
                if len(reds) < 2 and not (known and reds[0].number in known.pulls):
                    continue
                changed = {red.number: self._changed(red.number) for red in reds}
                mine = {n: files for n, files in changed.items() if files is not None and not touches(files, test)}
                if not (len(mine) >= 2 and unrelated(mine)) and not (known and set(mine) & set(known.pulls)):
                    continue
                shared.append(test)
                members.update({red.number: red for red in reds if red.number in mine})
            whole = [red for red in members.values() if set(red.readings[name].tests) <= set(shared)]
            if shared and whole:
                groups[name] = (shared, whole)
                for red in whole:
                    explained.setdefault(red.number, set()).add(name)
        for name, (tests, members) in groups.items():
            key = f"check:{name}"
            known = incidents.get(key)
            refreshed = list(known.refreshed) if known else []
            sample = next(c for c in members[0].failing if c.name == name)
            job, passed = self._main_pass(sample)
            again: list[Red] = []
            now: list[int] = []
            for red in members:
                if not _later(passed, red.started(name)):
                    continue
                if red.number in refreshed:
                    again.append(red)  # up to date with a passing main and still red: its own failure
                elif self._refresh(red, updates):
                    now.append(red.number)
            refreshed += now
            rest = [red for red in members if red not in again]
            if not rest:
                continue
            kept.add(key)
            incident = self._publish(
                key, known, [red.number for red in rest], f"RIVET: {name} fails on unrelated pull requests",
                None if known else self._story(name, tests, members, job, passed), refreshed)
            for red in rest:
                if not set(red.readings) <= explained.get(red.number, set()):
                    continue  # it also has a failure of its own, which is what its author needs to read
                if red.number in now:
                    text = f"{name} passes on {self.q.default} again; brought up to date, lands after its checks pass"
                    self.q._set(red.number, "queued", text)
                else:
                    self.q._set(red.number, "held", f"blocked{f' by #{incident.number}' if incident else ''}: {name} "
                                f"fails the same test on other pull requests, so this one did not cause it")
                self.q.excluded.add(red.number)

    def _pipeline(self, found: list[Red], incidents: dict[str, Incident], kept: set[str]) -> None:
        """One incident per check that is broken for everybody, required or not (#2287)."""
        from rivet_batch import CHECK as batch_check
        from rivet_queue import _SELF, check_rows

        counted = {red.number: red for red in found}
        fails: dict[str, list[tuple[int, object]]] = {}
        green: dict[str, str] = {}
        running: set[str] = set()
        for number, row in self.q.rows.items():
            for check in check_rows(row.get("statusCheckRollup")):
                name = check.name
                if name == batch_check or _SELF.search(name) or any(p.search(name) for p in self.q.cfg.ignore_checks):
                    continue
                begun = _when(check.started)
                if check.state == "pending":
                    running.add(name)
                elif check.conclusion == "SUCCESS":
                    if name not in green or _later(check.started, green[name]):
                        green[name] = check.started
                elif check.state == "fail" and check.job_id and begun and self.q.now - begun <= MAX_AGE:
                    fails.setdefault(name, []).append((number, check))
        names = set(fails) | {key.removeprefix("pipeline:") for key in incidents if key.startswith("pipeline:")}
        for name in sorted(names):
            key = f"pipeline:{name}"
            known = incidents.get(key)
            if name in self.q.main.failing or f"check:{name}" in kept:
                if known:
                    kept.add(key)
                continue  # already said, by the queue or by the incident that names the test
            # A failure from before the check last passed says nothing about it now.
            members = [(n, c) for n, c in fails.get(name, []) if name not in green or _later(c.started, green[name])]
            if members and (known or len(members) >= PIPELINE_MIN):
                passed = self._main_pass(members[0][1])[1]
                members = [(n, c) for n, c in members if not _later(passed, c.started)]
            if known is None:
                members = self._same_way(members, counted)
                if len(members) < PIPELINE_MIN:
                    continue
            elif not members:
                if name in running and name not in green:
                    kept.add(key)
                continue
            kept.add(key)
            incident = self._publish(
                key, known, [n for n, _ in members], f"RIVET: {name} is broken for every pull request",
                None if known else self._broken(name, members), [])
            for number, _ in members:
                red = counted.get(number)
                if red is None or name not in red.readings:
                    continue  # not a check that decides a landing
                self._explained.setdefault(number, set()).add(name)
                if set(red.readings) <= self._explained[number]:
                    self.q._set(number, "held", f"blocked{f' by #{incident.number}' if incident else ''}: {name} "
                                "is broken for every pull request, so this one did not cause it")
                    self.q.excluded.add(number)

    def _same_way(self, members: list, counted: Mapping[int, Red]) -> list:
        """The largest set of unrelated pull requests whose job stopped with the same words."""
        if len(members) < PIPELINE_MIN:
            return []
        alike: dict[tuple[str, ...], list] = {}
        looked = 0
        for number, check in sorted(members, key=lambda m: m[1].started, reverse=True):
            red = counted.get(number)
            if red is not None and check.name in red.readings and red.readings[check.name].kind == "infra":
                continue  # an outage has its own incident
            if check.job_id not in self._logs:
                if looked >= _PIPELINE_LOGS or self._read >= MAX_LOGS:
                    continue
                looked += 1
                self._read += 1
            words = last_words(self._log(check.job_id))
            if words:
                alike.setdefault(words, []).append((number, check))
        best: list = []
        for group in alike.values():
            if len(group) < PIPELINE_MIN:
                continue
            files = {n: self._changed(n) for n, _ in group}
            if len(apart({n: f for n, f in files.items() if f is not None})) >= PIPELINE_MIN and len(group) > len(best):
                best = group
        return best

    def _broken(self, name: str, members: list) -> list[str]:
        number, first = min(members, key=lambda m: m[1].started)
        need = "" if name in self.q.required else " It is not a required check, so nothing waits for it."
        said = "\n".join(line.replace("```", "...")[:300] for line in last_words(self._log(first.job_id)))
        return [f"**{name}** fails the same way on pull requests that share no changed file, and has passed on "
                f"none since. The check is broken, not the pull requests.{need}", "",
                f"**First seen:** {first.started[:16].replace('T', ' ')} UTC on #{number}, "
                f"https://github.com/{self.repo}/actions/runs/{first.run_id}/job/{first.job_id}", "",
                "**Its last lines** (numbers shown as #):", "```text", said, "```", "",
                "RIVET closes this once the check passes again."]

    def _refresh(self, red: Red, updates: list[int]) -> bool:
        q = self.q
        if not (q.writes and "update_branch" in q.allowed) or len(updates) >= q.cfg.update_per_pass:
            return False
        if red.row.get("isCrossRepository") or str(red.row.get("mergeStateStatus") or "").upper() == "DIRTY":
            return False
        if not q._update_branch(red.number, str(red.row.get("headRefOid") or "")):
            return False
        updates.append(red.number)
        return True

    def _story(self, name: str, tests: list[str], members: list[Red], job: str, passed: str) -> list[str]:
        first = min(members, key=lambda red: red.started(name))
        lines = [f"**{name}** fails on pull requests that share no code, so {self.q.default} or a dependency "
                 "moved. RIVET has stopped treating it as each pull request's own failure.", "", "**Failing:**"]
        lines += [f"- `{test}`" for test in tests[:_MAX_LISTED]]
        if len(tests) > _MAX_LISTED:
            lines.append(f"- and {len(tests) - _MAX_LISTED} more")
        if passed:
            lines += ["", f"**Last passed on {self.q.default}:** {passed[:16].replace('T', ' ')} UTC."]
            check = next(c for c in first.failing if c.name == name)
            changes = moved(self._log(job), self._log(check.job_id))
            if changes:
                more = f", and {len(changes) - _MAX_LISTED} more" if len(changes) > _MAX_LISTED else ""
                lines += ["", f"**Packages that changed since then:** {', '.join(changes[:_MAX_LISTED])}{more}. "
                          "A version range in CI that is not pinned lets this happen."]
            if not _later(passed, first.started(name)):
                lines += ["", f"{self.q.default} has not passed this check since, so its next run may fail too."]
        fixes = self._fixes(name, tests, first.started(name))
        if fixes:
            lines += ["", "**Likely fix:** " + ", ".join(f"#{n}" for n in fixes)
                      + " (changes the failing test, and passes)."]
        lines += ["", f"When {self.q.default} passes this check again, RIVET brings each pull request up to date once."]
        return lines

    def _fixes(self, name: str, tests: list[str], since: str) -> list[int]:
        found: list[int] = []
        looked = 0
        for number in sorted(self.q.rows, reverse=True):
            check = self._check_of(number, name)
            if check is None or check.state != "pass" or not _later(check.started, since) or looked >= 6:
                continue
            looked += 1
            files = self._changed(number)
            if files and any(touches(files, test) for test in tests):
                found.append(number)
        return sorted(found)

    # ---- the issue

    def _publish(
        self, key: str, known: Incident | None, pulls: list[int], title: str, story: list[str] | None,
        refreshed: list[int],
    ) -> Incident | None:
        """Open the incident, or bring its list of pull requests up to date. Writes only a change."""
        pulls = sorted(set(pulls) | set(known.pulls if known else []))
        refreshed = sorted(set(refreshed))
        if known is not None and (known.pulls, known.refreshed) == (pulls, refreshed):
            return known
        if not self.q.writes:
            return known
        state = json.dumps({"key": key, "pulls": pulls, "refreshed": refreshed}, sort_keys=True)
        tail = f"**Pull requests:** {', '.join(f'#{n}' for n in pulls)}\n\n<!-- rivet-incident {state} -->\n"
        if known is not None:
            head = known.body.split("**Pull requests:**", 1)[0]
            path = _file(head + tail)
            self.q._gh(["issue", "edit", str(known.number), "--repo", self.repo, "--body-file", path])
            return Incident(known.number, key, pulls, refreshed, head + tail)
        body = "\n".join([*(story or []), "", tail])
        self.q._gh(["label", "create", LABEL, "--repo", self.repo, "--color", "d93f0b", "--force",
                    "--description", "One failure that stops several pull requests"])
        args = ["issue", "create", "--repo", self.repo, "--title", title, "--label", LABEL,
                "--body-file", _file(body)]
        for owner in self.owners:
            args += ["--assignee", owner]
        good, out = self.q._gh(args)
        number = re.search(r"/issues/(\d+)", out) if good else None
        if number is None:
            print(f"could not open the incident for {key}: {out.strip()[:200]}")
            return None
        return Incident(int(number.group(1)), key, pulls, refreshed, body)

    def _close(self, incidents: dict[str, Incident], kept: set[str]) -> None:
        """Close an incident once none of its pull requests is red or running any more."""
        from rivet_queue import check_rows

        for key, incident in incidents.items():
            if key in kept or not self.q.writes:
                continue
            if key.startswith("pipeline:"):
                self.q._gh(["issue", "close", str(incident.number), "--repo", self.repo, "--reason", "completed",
                            "--comment", "The check passes again, or no open pull request fails it any more."])
                continue
            name = key.removeprefix("check:") if key.startswith("check:") else ""
            busy = False
            for number in incident.pulls:
                row = self.q.rows.get(number)
                if row is None:
                    continue
                checks = check_rows(row.get("statusCheckRollup"))
                if name:
                    states = {c.state for c in checks if c.name == name}
                    # Brought up to date and still red: from here on that is its own failure.
                    own = number in incident.refreshed and "fail" in states
                    busy = busy or (states != {"pass"} and not own)
                else:
                    counted = self._counted(checks)
                    busy = busy or any(c.state != "pass" for c in checks if c.name in counted)
            if not busy:
                self.q._gh(["issue", "close", str(incident.number), "--repo", self.repo, "--reason", "completed",
                            "--comment", "None of these pull requests fails this way any more."])

    def _counted(self, checks: list) -> set[str]:
        from rivet_queue import counts

        return {c.name for c in checks if counts(c.name, self.q.required, self.q.cfg)}


_HINTS = {
    "the registry refused the login": "the registry username and token secrets this workflow logs in with "
                                      "(names only; never paste a value here), then the registry's status page.",
    "the registry's rate limit was reached": "whether the job logs in to the registry before it pulls. "
                                             "Anonymous pulls share one small limit.",
    "the runner was lost": "the runner host's memory and disk, then GitHub's status page. Exit code 137 "
                           "usually means the job ran out of memory.",
    "the network failed": "GitHub's status page, then the host the log names.",
}


def _file(text: str) -> str:
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as handle:
        handle.write(text)
        return handle.name


def blocked_by(queue, number: int, failing: tuple) -> str:
    """For a pass that reads one pull request: the open incident it is already listed in."""
    names = {f"{kind}:{check.name}" for check in failing for kind in ("check", "pipeline")}
    for key, incident in Review(queue).open_incidents().items():
        if key in names and number in incident.pulls:
            kind, name = key.split(":", 1)
            if kind == "pipeline":
                return (f"blocked by #{incident.number}: {name} is broken for every pull request, "
                        "so this one did not cause it")
            return (f"blocked by #{incident.number}: {name} fails the same test on other pull requests, "
                    "so this one did not cause it")
    return ""
