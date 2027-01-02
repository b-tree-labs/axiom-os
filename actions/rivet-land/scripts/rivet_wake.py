#!/usr/bin/env python3
"""Skip a workflow_run wake-up that cannot land anything.

A consumer that lists many check workflows starts RIVET every time a short
lint job finishes. Until every counted check is green, a full evaluation
cannot land, and it still installs the package and walks every open pull
request. This script decides, before Python setup, whether that wake-up can
change a landing.

proceed=false only when every read succeeded and nothing landable is waiting
on this completion. Any doubt proceeds: the full path runs as before.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rivet_approval  # noqa: E402
import rivet_batch  # noqa: E402
import rivet_queue  # noqa: E402

_SUCCESS = {"success", "skipped", "neutral"}
_FAIL = {"failure", "cancelled", "timed_out", "startup_failure", "action_required", "stale"}


def _out(proceed: bool, reason: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT") or os.devnull
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(f"proceed={'true' if proceed else 'false'}\n")
        handle.write(f"reason={reason}\n")
    print(f"RIVET wake: {reason}; {'running the full path' if proceed else 'skipping the heavy path'}.")
    summary = os.environ.get("GITHUB_STEP_SUMMARY") or ""
    if summary and not proceed:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(f"RIVET lander: {reason}; skipped the heavy path.\n")


def _gh(args: list[str]) -> tuple[bool, str]:
    token = os.environ.get("IDLE_READ_TOKEN") or os.environ.get("GH_TOKEN") or ""
    env = os.environ.copy()
    if token:
        env["GH_TOKEN"] = token
    try:
        proc = subprocess.run(
            ["gh", *args], capture_output=True, text=True, check=False, env=env
        )
    except OSError as exc:
        return False, str(exc)
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout or "gh failed")
    return True, proc.stdout


def _json(args: list[str]) -> object:
    good, out = _gh(args)
    if not good:
        return None
    try:
        return json.loads(out or "null")
    except json.JSONDecodeError:
        return None


def _split(text: str) -> list[str]:
    return rivet_queue._split(text)


def _config_lists(path: str) -> tuple[list[str], list[str], list[str]]:
    land: list[str] = []
    ignore: list[str] = []
    holds: list[str] = []
    if not path or not Path(path).is_file():
        return land, ignore, holds
    try:
        import tomllib

        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return land, ignore, holds
    queue = data.get("queue") if isinstance(data, dict) else None
    if not isinstance(queue, dict):
        return land, ignore, holds
    for key, dest in (("land_checks", land), ("ignore_checks", ignore), ("hold_labels", holds)):
        value = queue.get(key)
        if isinstance(value, list):
            dest.extend(str(item) for item in value)
        elif isinstance(value, str):
            dest.extend(_split(value))
    return land, ignore, holds


def _tables(path: str) -> dict:
    """The config's [queue] and [dials], for what is not a list: whether the queue is on at all."""
    if not path or not Path(path).is_file():
        return {}
    import tomllib

    data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    return {name: data[name] for name in ("queue", "dials") if isinstance(data.get(name), dict)}


def _required(repo: str, branch: str) -> tuple[str, ...] | None:
    names: set[str] = set()
    protection = _json(["api", f"repos/{repo}/branches/{branch}/protection"])
    rules = _json(["api", f"repos/{repo}/rules/branches/{branch}"])
    if protection is None:  # that read needs an administrator's token; the branch itself does not
        seen = _json(["api", f"repos/{repo}/branches/{branch}"])
        seen = seen.get("protection") if isinstance(seen, dict) else None
        protection = seen if isinstance(seen, dict) and isinstance(seen.get("enabled"), bool) else None
    saw = False
    if isinstance(protection, list) and all(isinstance(item, str) for item in protection):
        return tuple(protection)
    if isinstance(rules, list) and rules and all(isinstance(item, str) for item in rules):
        return tuple(rules)
    if isinstance(protection, dict):
        saw = True
        checks = protection.get("required_status_checks")
        if isinstance(checks, dict):
            for context in checks.get("contexts") or []:
                if isinstance(context, str) and context:
                    names.add(context)
            for row in checks.get("checks") or []:
                if isinstance(row, dict) and row.get("context"):
                    names.add(str(row["context"]))
    if isinstance(rules, list):
        saw = True
        for rule in rules:
            if not isinstance(rule, dict) or str(rule.get("type") or "") != "required_status_checks":
                continue
            parameters = rule.get("parameters") if isinstance(rule.get("parameters"), dict) else {}
            for row in parameters.get("required_status_checks") or []:
                if isinstance(row, dict) and row.get("context"):
                    names.add(str(row["context"]))
    if names:
        return tuple(sorted(names))
    return () if saw else None


def _contexts(node: dict) -> list[dict]:
    commits = ((node.get("commits") or {}).get("nodes") or [])
    if not commits:
        return []
    rollup = ((commits[0] or {}).get("commit") or {}).get("statusCheckRollup")
    if isinstance(rollup, list):
        return [item for item in rollup if isinstance(item, dict)]
    if not isinstance(rollup, dict):
        return []
    contexts = rollup.get("contexts") or {}
    nodes = contexts.get("nodes") if isinstance(contexts, dict) else None
    if isinstance(nodes, list):
        return [item for item in nodes if isinstance(item, dict)]
    return []


def _labels(node: dict) -> set[str]:
    rows = (node.get("labels") or {}).get("nodes") or []
    return {str(item.get("name") or "").lower() for item in rows if isinstance(item, dict)}


def _reminders(path: str) -> tuple[str, str]:
    """RIVET's waiting label and its own check's name, as rivet_remind reads them."""
    data: object = {}
    if path and Path(path).is_file():
        import tomllib

        data = tomllib.loads(Path(path).read_text(encoding="utf-8")).get("reminders")
    values = data if isinstance(data, dict) else {}
    return (
        str(values.get("waiting_label") or "rivet:waiting").lower(),
        str(values.get("check_name") or "Rivet"),
    )


def _at(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _settled(
    node: dict,
    waiting_label: str,
    check_name: str,
    required: tuple[str, ...],
    cfg: rivet_queue.QueueConfig,
) -> bool:
    """RIVET judged this head, it waits on the owner, and nothing happened since.

    Every counted check must have finished before RIVET's own (every check, where none is
    named: the lander then waits for all of them), and the pull request (its comments,
    labels, reviews and pushes all move `updatedAt`) must not have changed after it. A missing
    time is doubt, and doubt is not settled.
    """
    labels = _labels(node)
    if waiting_label not in labels or rivet_approval.DEFAULT_LABEL in labels:
        return False
    if str(node.get("reviewDecision") or "").upper() == "APPROVED":
        return False
    judged: datetime | None = None
    others: list[datetime | None] = []
    rows = _contexts(node)
    names = {str(row.get("name") or row.get("context") or "") for row in rows}
    counted = {name for name in names if rivet_queue.counts(name, required, cfg)}
    counted = counted or {name for name in names if not rivet_queue._SELF.search(name)}
    for row in rows:
        if row.get("name") == check_name:
            if str(row.get("conclusion") or "").upper() != "NEUTRAL":
                return False
            at = _at(row.get("completedAt"))
            if at is None:
                return False
            judged = max(judged, at) if judged else at
        elif str(row.get("name") or row.get("context") or "") not in counted:
            continue
        elif row.get("context"):
            others.append(_at(row.get("startedAt")))
        elif str(row.get("status") or "").upper() == "COMPLETED":
            others.append(_at(row.get("completedAt")))
    updated = _at(node.get("updatedAt"))
    if judged is None or updated is None or any(at is None or at > judged for at in others):
        return False
    # RIVET's own label and comment land seconds after its check.
    return updated <= judged + timedelta(seconds=30)


def _main_busy(repo: str, sha: str, required: tuple[str, ...], cfg: rivet_queue.QueueConfig) -> bool:
    """Main's counted checks are running on this commit, so the queue lands nothing.

    The queue's own rule (`Queue._read_main`). Its end is a push run on main, which always
    starts a full pass. With the queue off nothing waits for main.
    """
    if not cfg.enabled or not sha:
        return False
    payload = _json(["api", f"repos/{repo}/commits/{sha}/check-runs?per_page=100"])
    runs = payload.get("check_runs") if isinstance(payload, dict) else None
    if not isinstance(runs, list) or payload.get("total_count") != len(runs):
        return False
    rows = [r for r in rivet_queue.check_rows(runs) if rivet_queue.counts(r.name, required, cfg)]
    return rivet_queue.verdict(rows, required, cfg, lambda _: 1).state == "pending"


def _names(node: dict) -> list[str]:
    return [str(x.get("name") or "") for x in ((node.get("labels") or {}).get("nodes") or []) if isinstance(x, dict)]


def _held(node: dict, cfg: rivet_queue.QueueConfig) -> bool:
    return bool(rivet_queue.held_reason(_names(node), bool(node.get("isDraft")), cfg))


def _urgent_waits(nodes: list, refs: list, required: tuple[str, ...], cfg: rivet_queue.QueueConfig) -> bool:
    """A green urgent one, and no urgent one in the batch being tested."""
    urgent = {n["number"]: n for n in nodes if isinstance(n, dict) and not _held(n, cfg) and not rivet_batch.blamed(_contexts(n))
              and rivet_queue.is_urgent(_names(n), cfg)}
    tested = {int(x) for ref in refs for x in str((ref or {}).get("name") or "").split("-")[:-1] if x.isdigit()}
    return not tested & urgent.keys() and any(
        rivet_queue.verdict(rivet_queue.check_rows(_contexts(n)), required, cfg, lambda _: 1).state == "green"
        for n in urgent.values())


def _may_land_beside(repo: str, node: dict, required: tuple[str, ...], cfg: rivet_queue.QueueConfig) -> bool:
    """Green, and the batch checks it owes passed on it: the queue may land it while a batch is tested."""
    if not (cfg.land_unrelated and cfg.batch_checks) or _held(node, cfg) or rivet_batch.blamed(_contexts(node)):
        return False
    rows = rivet_queue.check_rows(_contexts(node))
    if rivet_queue.verdict(rows, required, cfg, lambda _: 1).state != "green":
        return False
    files = rivet_batch.read_files(_json, repo, int(node["number"])) if cfg.land_unrelated == "files" else None
    passed = [row.name for row in rows if row.conclusion == "SUCCESS"]
    return all(any(p.search(name) for name in passed) for p in rivet_batch.owed(files, cfg))


def decide() -> tuple[bool, str]:
    event = os.environ.get("EVENT_NAME") or os.environ.get("GITHUB_EVENT_NAME") or ""
    if event != "workflow_run":
        return True, "not a workflow_run"
    if (os.environ.get("WAKE_KILL") or "") == "1":
        return False, "kill switch is on, so this wake-up cannot land"
    conclusion = (os.environ.get("WAKE_CONCLUSION") or "").strip().lower()
    if conclusion in _FAIL or conclusion not in _SUCCESS:
        if conclusion:
            return True, f"the triggering run concluded {conclusion}"
        return True, "the triggering conclusion is unknown"
    repo = (os.environ.get("REPO") or os.environ.get("GITHUB_REPOSITORY") or "").strip()
    token = os.environ.get("IDLE_READ_TOKEN") or os.environ.get("GH_TOKEN") or ""
    if not repo or not token:
        return True, "no repository or token"
    owner, _, name = repo.partition("/")
    query = """query($owner:String!,$name:String!){
      repository(owner:$owner,name:$name){
        defaultBranchRef{name target{oid}}
        refs(refPrefix:"refs/heads/rivet-queue/",first:5){nodes{name target{... on Commit{statusCheckRollup{state}}}}}
        pullRequests(states:OPEN,first:100){
          totalCount pageInfo{hasNextPage}
          nodes{
            number isDraft headRefOid updatedAt reviewDecision
            labels(first:50){nodes{name}}
            commits(last:1){nodes{commit{statusCheckRollup{
              contexts(first:100){nodes{
                ... on CheckRun { name status conclusion startedAt completedAt }
                ... on StatusContext { context state startedAt: createdAt }
              }}
            }}}}
          }
        }
      }
    }"""
    payload = _json(["api", "graphql", "-f", f"query={query}", "-F", f"owner={owner}", "-F", f"name={name}"])
    if not isinstance(payload, dict):
        return True, "could not read open pull requests"
    repo_data = ((payload.get("data") or {}).get("repository") or {})
    default = str((repo_data.get("defaultBranchRef") or {}).get("name") or "").strip()
    head_branch = (os.environ.get("WAKE_HEAD_BRANCH") or "").strip()
    trigger = (os.environ.get("WAKE_TRIGGER_EVENT") or "").strip()
    if default and (head_branch == default or trigger == "push"):
        return True, "main's own CI finished"
    pulls = repo_data.get("pullRequests") or {}
    nodes = pulls.get("nodes") if isinstance(pulls, dict) else None
    if not isinstance(nodes, list) or pulls.get("pageInfo", {}).get("hasNextPage"):
        return True, "open pull requests were unreadable or more than one page"
    testing = any(
        (((ref or {}).get("target") or {}).get("statusCheckRollup") or {}).get("state") in {"PENDING", "EXPECTED"}
        for ref in (repo_data.get("refs") or {}).get("nodes") or [])
    land_env = os.environ.get("WAKE_LAND_CHECKS") or os.environ.get("RIVET_LAND_CHECKS") or ""
    ignore_env = os.environ.get("WAKE_IGNORE_CHECKS") or os.environ.get("RIVET_IGNORE_CHECKS") or ""
    hold_env = os.environ.get("WAKE_HOLD_LABELS") or os.environ.get("RIVET_HOLD_LABELS") or ""
    config_path = os.environ.get("WAKE_CONFIG") or ""
    cfg_land, cfg_ignore, cfg_holds = _config_lists(config_path)
    land = _split(land_env) or cfg_land
    ignore = _split(ignore_env) or cfg_ignore
    holds = _split(hold_env) or cfg_holds
    env = {
        "RIVET_LAND_CHECKS": "\n".join(land),
        "RIVET_IGNORE_CHECKS": "\n".join(ignore),
        "RIVET_HOLD_LABELS": "\n".join(holds),
        "RIVET_BATCH_SIZE": os.environ.get("WAKE_BATCH_SIZE") or "",
        "RIVET_BATCH_TEST_CHECKS": os.environ.get("WAKE_BATCH_TEST_CHECKS") or "",
        "RIVET_BATCH_ALONE_PATHS": os.environ.get("WAKE_BATCH_ALONE_PATHS") or "",
    }
    cfg = rivet_queue.load_queue_config(_tables(config_path), env, flaky=())
    required = _required(repo, default or "main")
    main_sha = str(((repo_data.get("defaultBranchRef") or {}).get("target") or {}).get("oid") or "")
    if testing and _urgent_waits(nodes, (repo_data.get("refs") or {}).get("nodes") or [], required or (), cfg):
        return True, "an urgent pull request is green and goes ahead of the batch being tested"
    if testing:
        ready = next((n for n in nodes if isinstance(n, dict) and _may_land_beside(repo, n, required or (), cfg)), None)
        if ready is None or _main_busy(repo, main_sha, required or (), cfg):
            return False, "a batch is being tested with main, and its end wakes RIVET"
        return True, f"#{ready.get('number')} passed the batch checks itself and may land beside the batch"
    if required is None and not cfg.land_checks:
        return True, "required checks unreadable and land-checks empty"
    required = required or ()
    waiting_label, check_name = _reminders(os.environ.get("WAKE_CONFIG") or "")
    landable = 0
    pending_only = 0
    settled = 0
    queued = 0
    main_busy: bool | None = None
    for node in nodes:
        if not isinstance(node, dict):
            return True, "unreadable pull request"
        if _held(node, cfg):
            continue
        landable += 1
        if rivet_batch.blamed(_contexts(node)):
            settled += 1
            continue
        if _settled(node, waiting_label, check_name, required, cfg):
            settled += 1
            continue
        rows = rivet_queue.check_rows(_contexts(node))
        found = rivet_queue.verdict(rows, required, cfg, lambda _: 1)
        if found.state == "green":
            if main_busy is None:
                main_busy = _main_busy(repo, main_sha, required, cfg)
            if main_busy:
                queued += 1
                continue
            return True, f"#{node.get('number')} has every counted check green"
        if found.state in {"red", "retry"}:
            return True, f"#{node.get('number')} has a counted check that is not green"
        if found.state == "pending":
            pending_only += 1
            continue
        return True, f"#{node.get('number')} check state is {found.state}"
    if landable == 0:
        return False, "every open pull request is a draft or held"
    if queued > 1 and cfg.batch_checks and not (repo_data.get("refs") or {}).get("nodes"):
        return True, f"{queued} are green and can be tested together while main's checks run"
    if queued and queued + settled + pending_only == landable:
        return False, "main's checks are running, so nothing can land until they finish"
    if settled and settled + pending_only == landable:
        return False, "every pull request waits on the owner or on its checks, and nothing changed since"
    if pending_only == landable:
        return False, "counted checks are still pending, so nothing can land yet"
    return True, "a landing may be possible"


def main() -> int:
    try:
        proceed, reason = decide()
    except Exception as exc:  # noqa: BLE001 - fail open
        proceed, reason = True, f"wake check failed ({exc})"
    _out(proceed, reason)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
