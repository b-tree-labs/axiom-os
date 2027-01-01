"""RIVET's repair job: find out why a pull request is red, then repair what is worth repairing.

It runs apart from the landing pass, so a repair that takes minutes holds up no landing. The
landing pass starts it when a red commit has no diagnosis yet, and shows what it found. For each:

1. a mechanical repair, when one is known (free);
2. a diagnosis (``rivet_diagnose``), with what RIVET remembers of failures like it;
3. what the diagnosis calls for: one re-run, a repair, or only the reason;
4. the diagnosis goes into RIVET's memory and onto the commit as the "RIVET diagnosis" check.

Each run first learns what became of earlier diagnoses. This job lands nothing.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
import urllib.parse
from dataclasses import replace
from pathlib import Path
from typing import Any

import rivet_diagnose
import rivet_memory
import rivet_remind
import rivet_room
from rivet_diagnose import FLAKY, MAIN, RUNNER, THIS

CHECK = "RIVET diagnosis"
#: Pull requests looked at in one run. The rest are taken by the run the next pass starts.
PER_RUN = 6
#: No new one is begun after this long: the cheap runner stops a job at 15 minutes.
BEGIN_WITHIN_S = 8 * 60
RERAN, REPAIRED, TOLD = "reran", "repaired", "told"


# -- the landing pass's side ------------------------------------------------
def found(client, repo: str, pulls: list) -> dict[int, dict]:
    """The latest diagnosis on each pull request's commit: ``{"title", "at"}``."""
    name = urllib.parse.quote(CHECK)

    def ask(pull) -> list[str]:
        return ["api", f"repos/{repo}/commits/{pull.head_sha}/check-runs?check_name={name}&filter=latest",
                "--jq", "[.check_runs[] | {title: .output.title, at: .completed_at}]"]

    rivet_remind._ask_ahead(client, [ask(pull) for pull in pulls])
    out = {}
    for pull in pulls:
        got = client(ask(pull))
        rows = json.loads(got.stdout or "[]") if got.returncode == 0 else None
        if rows is None:
            out[pull.number] = {"title": "", "at": "9999"}  # unreadable: never a reason to start a job
        elif rows:
            out[pull.number] = max(rows, key=lambda row: str(row["at"] or ""))
    return out


def due(pull, last: dict | None) -> bool:
    """Red, finished, and not diagnosed since its newest failure."""
    if pull.draft or getattr(pull, "pending_checks", ()):
        return False
    if last is None:
        return True
    return any(str(c.completed_at or "") > str(last["at"]) for c in pull.failing_checks)


def telling(titles: dict[int, str]):
    """The landing pass's provider: it repairs nothing itself and says what the repair job found."""
    from axiom.extensions.builtins.release.fixes import Fix
    from axiom.extensions.builtins.release.llm_fixer import AI_KINDS, REVIEW_FINDING, LLMFixProvider

    class Telling(LLMFixProvider):
        def draft(self, diagnosis, pull):
            said = titles.get(pull.number, "")
            if diagnosis.kind == REVIEW_FINDING:
                return self._left(pull, said or "RIVET's repair job reads it next")
            planned = self._mechanical.draft(diagnosis, pull)
            if planned.needs_human and said and diagnosis.kind in AI_KINDS:
                return Fix(summary=diagnosis.kind, needs_human=True, reason=f"fixer: {said}"[:300])
            return planned

    return Telling()


# -- learning -----------------------------------------------------------------
def judge(episode, now: dict) -> tuple[str, str] | None:
    """What became of a diagnosis: the result and a note, or None while it is open.

    ``now``: ``state`` (open, merged, closed), ``head``, ``checks``, ``failed_at``, and
    ``changed``: the pull request's own files changed since, or None when that is unclear."""
    c, right, wrong, unclear = episode.content, rivet_memory.CONFIRMED, rivet_memory.WRONG, rivet_memory.UNCLEAR
    cause, same = c["cause"], now["head"] == c["sha"]
    if now["state"] == "closed":
        return unclear, "The pull request was closed."
    if now["state"] != "merged" and now["checks"] != "passing":
        if now["checks"] != "failing":
            return None
        if same and c["action"] == RERAN and str(now["failed_at"]) > c["event_time"]:
            return wrong, "It failed again on the same commit."
        if not same and c["action"] == REPAIRED:
            return wrong, "It was still red after the repair."
        return None
    if same:
        if cause in {FLAKY, RUNNER, MAIN}:
            return right, "It passed on the same commit."
        return (wrong, "It passed on the same commit, with no change.") if cause == THIS else (unclear, "")
    changed = now["changed"]
    if changed is None:
        return unclear, "The branch was rewritten."
    files = ", ".join(changed[:5])
    if cause == THIS:
        return (right, f"Fixed by changing {files}.") if changed else (wrong, "It passed with no change of its own.")
    if cause == MAIN and not changed:
        return right, "It passed once main was taken in."
    return unclear, f"It passed after a change to {files}." if changed else ""


def learn(memory, client, repo: str, loaded: list) -> int:
    pulls = {pull.number: pull for pull in loaded}
    count = 0

    def read(args: list[str]) -> Any:
        got = client(args)
        return json.loads(got.stdout or "null") if got.returncode == 0 else None

    for episode in memory.episodes():
        c = episode.content
        if episode.result:
            continue
        pull = pulls.get(c["pr"])
        if pull is not None:
            now = {"state": "open", "head": pull.head_sha, "checks": pull.checks, "files": pull.files,
                   "failed_at": max((str(k.completed_at or "") for k in pull.failing_checks), default="")}
        else:
            row = read(["pr", "view", str(c["pr"]), "--repo", repo, "--json", "state,headRefOid,files"])
            if not row or row["state"] == "OPEN":
                continue
            now = {"state": row["state"].lower(), "head": row["headRefOid"], "checks": "", "failed_at": "",
                   "files": [f["path"] for f in row["files"]]}
        now["changed"] = None
        if now["head"] != c["sha"] and (now["state"] == "merged" or now["checks"] == "passing"):
            row = read(["api", f"repos/{repo}/compare/{c['sha']}...{now['head']}",
                        "--jq", "{status, files: [.files[].filename]}"])
            if row and row["status"] == "ahead":
                now["changed"] = [name for name in row["files"] if name in set(now["files"])]
        said = judge(episode, now)
        if said:
            memory.settle(episode, *said)
            count += 1
    return count


def _or_warn(what: str, do, default=None):
    """Remembering, learning and reporting help a repair. None of them may stop one."""
    try:
        return do()
    except Exception as exc:  # noqa: BLE001
        print(f"::warning::RIVET could not {what}: {type(exc).__name__}: {str(exc)[:200]}")
        return default


# -- the job --------------------------------------------------------------------
def repairing(memory, client, repo: str, main_red: frozenset[str], said: dict[int, tuple], ask=None):
    """The fixer, with a diagnosis in front of it. ``said`` receives what was found."""
    from axiom.extensions.builtins.release.fixes import Fix
    from axiom.extensions.builtins.release.llm_fixer import (
        AI_KINDS,
        LLMFixProvider,
        fix_branch_name,
    )

    class Repairing(LLMFixProvider):
        found = None

        def draft(self, diagnosis, pull):
            if diagnosis.kind not in AI_KINDS or not pull.failing_checks:
                return super().draft(diagnosis, pull)
            planned = self._mechanical.draft(diagnosis, pull)
            if not planned.needs_human or not self._settings.enabled:
                return planned
            if fix_branch_name(pull.number, pull.head_sha) in self._tries(pull.number):
                return super().draft(diagnosis, pull)
            # The whole logs: the end of one, which the lander attaches, is only the clean-up.
            read = self._log_reader(pull)
            logs = {c.name: read(c.name) for c in pull.failing_checks if c.conclusion.upper() != "CANCELLED"}
            sign = rivet_memory.signature(logs)
            control = bool(memory.same(sign)) and memory.is_control(sign, pull.head_sha)
            verdict = rivet_diagnose.diagnose(
                pull, logs, memory=memory, main_red=main_red, control=control,
                ask=ask or rivet_diagnose.ask_with(self._completer_or_default(), self._settings.routing_tier),
            )
            action, fix = TOLD, Fix(summary=diagnosis.kind, needs_human=True, reason=f"fixer: {verdict.why}")
            once = any(e.content["sha"] == pull.head_sha and e.content["action"] == RERAN for e in memory.episodes())
            if verdict.rerun and not once:
                action = RERAN if _rerun(client, repo, pull) else TOLD
            elif verdict.repair:
                self.found = verdict
                fix = super().draft(diagnosis, pull)
                action = TOLD if fix.needs_human else REPAIRED
            said[pull.number] = (verdict, action)
            if not verdict.model_error:
                _or_warn("remember a diagnosis", lambda: memory.remember(
                    sign=sign, pr=pull.number, sha=pull.head_sha, checks=tuple(logs), cause=verdict.cause,
                    fixable=verdict.fixable, why=verdict.why, source=verdict.source, action=action,
                    control=control, excerpt="\n".join(x for log in logs.values() for x in rivet_memory.telling_lines(log)),
                ))
            return fix

        def _repair(self, diagnosis, pull, **more):
            # The fixer's brief is built from the pull request, so the diagnosis travels in its title.
            if self.found is not None and not more.get("brief"):
                v = self.found
                notes = [f"Diagnosis: {v.why}", *([f"Suggested: {v.how}"] if v.how else []),
                         *(f"Earlier: {line}" for line in v.past)]
                pull = replace(pull, title="\n".join([pull.title, *notes]))
            return super()._repair(diagnosis, pull, **more)

    return Repairing()


def _rerun(client, repo: str, pull) -> bool:
    runs = {m.group(1) for c in pull.failing_checks if (m := re.search(r"/runs/(\d+)/", c.log_url or ""))}
    done = [client(["run", "rerun", run, "--failed", "--repo", repo]).returncode == 0 for run in sorted(runs)]
    return bool(done) and all(done)


def _title(verdict, action: str) -> str:
    then = {RERAN: "RIVET is re-running it once.", REPAIRED: "RIVET wrote a repair."}.get(action, "")
    if not then:
        then = {
            THIS: "RIVET's repair did not work, so its author fixes it." if verdict.repair else "Its author fixes it.",
            MAIN: "It waits for main.",
        }.get(verdict.cause, "")
    return f"{verdict.why} {then}".strip()


def report(client, repo: str, pull, verdict, action: str, reason: str) -> None:
    """The diagnosis, on the commit. It is also how the landing pass knows this one was looked at."""
    if verdict is None:
        title, lines = rivet_diagnose.plain(reason) or "RIVET looked and changed nothing.", []
    else:
        title = _title(verdict, action)
        source = {"rule": "the log or main's own checks", "memory": "RIVET's memory: this failure has happened before",
                  "model": f"a model, {verdict.confidence:.0%} sure"}[verdict.source]
        lines = [f"**Cause:** {verdict.cause.replace('_', ' ')}", f"**Known from:** {source}"]
        lines += [f"**Suggested:** {verdict.how}"] if verdict.how else []
        lines += ["", "**Failures like it**", *(f"- {rivet_diagnose.plain(p, 400)}" for p in verdict.past)] if verdict.past else []
    body = {"name": CHECK, "head_sha": pull.head_sha, "status": "completed", "conclusion": "neutral",
            "output": {"title": title[:250], "summary": "\n".join([title, "", *lines])}}
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8") as handle:
        json.dump(body, handle)
        handle.flush()
        got = client(["api", "-X", "POST", f"repos/{repo}/check-runs", "--input", handle.name])
    print(f"#{pull.number}: {title}")
    if got.returncode != 0:
        print(f"::warning::#{pull.number}: the diagnosis could not be posted: {got.stderr.strip()[:160]}")


def _git_api(client):
    def call(method: str, path: str, body: dict | None) -> dict | None:
        args = ["api", "-X", method, path]
        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8") as handle:
            if body is not None:
                json.dump(body, handle)
                handle.flush()
                args += ["--input", handle.name]
            got = client(args)
        if got.returncode == 0:
            return json.loads(got.stdout or "{}")
        if method == "GET" and "404" in got.stderr:
            return None
        raise RuntimeError(f"{method} {path}: {got.stderr.strip()[:160]}")

    return call


def run(client, repo: str, config_path: Path, owner: str) -> int:
    began = time.monotonic()
    why = rivet_room.room(os.environ)
    if why:
        print(f"RIVET repairs nothing here now. {why}")
        return 0
    loaded, lander, state_dir = rivet_remind._load_pulls(client, repo, config_path, None)
    memory = rivet_memory.RivetMemory(
        state_dir / "agents" / "rivet" / "memory", repo, owner,
        seed=bytes.fromhex(os.environ.get("RIVET_MEMORY_KEY", "")), call=_git_api(client),
        node=os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted",
    )
    learned = _or_warn("learn from earlier diagnoses", lambda: learn(memory, client, repo, loaded), 0)
    red = [p for p in loaded if rivet_remind.needs_repair(p) and not p.draft and not p.is_fork]
    seen = found(client, repo, red)
    todo = [p for p in sorted(red, key=lambda p: p.number) if due(p, seen.get(p.number))][:PER_RUN]
    print(f"RIVET memory: {len(memory.episodes())} failures ({memory.where}), {learned} newly settled; "
          f"{len(todo)} of {len(red)} red to look at")
    try:
        got = client(["api", f"repos/{repo}/commits/HEAD/check-runs?per_page=100", "--jq",
                      '[.check_runs[] | select(.conclusion == "failure") | .name]'])
        main_red = frozenset(json.loads(got.stdout or "[]")) if got.returncode == 0 else frozenset()
        said: dict[int, tuple] = {}
        for pull in todo:
            if time.monotonic() - began > BEGIN_WITHIN_S:
                print("The rest wait for the next run.")
                break
            acted = _or_warn(f"finish #{pull.number}", lambda pull=pull: rivet_remind._act(
                client, repo, [pull], lander, state_dir, guard=rivet_remind._NextPass(),
                provider=repairing(memory, client, repo, main_red, said)))
            if acted is None:
                continue  # no check is posted, so the next run takes it again
            if getattr(acted, "stopped", ""):
                print(f"RIVET stopped: {acted.stopped}")
                break
            reason = next((o.reason for o in acted.outcomes), "")
            _or_warn(f"report on #{pull.number}", lambda pull=pull, reason=reason: report(
                client, repo, pull, *said.get(pull.number, (None, "")), reason))
            memory.save()
    finally:
        memory.save()
        _or_warn("print the scorecard", lambda: _summary(memory))
    return 0


def _summary(memory) -> None:
    lines = rivet_memory.scorecard(memory.episodes())
    print("\n".join(lines))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
            out.write("\n".join(["### RIVET's memory", "", *lines, ""]))


def main() -> int:
    config = Path(os.environ.get("RIVET_CONFIG") or ".axiom/release-lander.toml")
    repo = os.environ["REPO"]
    owner = os.environ["OWNER"].split(",")[0].strip()
    return run(rivet_remind.GhClient(rivet_remind._run_gh, time.sleep), repo, config, owner)


if __name__ == "__main__":
    sys.exit(main())
