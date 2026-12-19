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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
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


def _required(repo: str, branch: str) -> tuple[str, ...] | None:
    names: set[str] = set()
    protection = _json(["api", f"repos/{repo}/branches/{branch}/protection"])
    rules = _json(["api", f"repos/{repo}/rules/branches/{branch}"])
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


def _held(node: dict, cfg: rivet_queue.QueueConfig) -> bool:
    labels = [
        str(item.get("name") or "")
        for item in ((node.get("labels") or {}).get("nodes") or [])
        if isinstance(item, dict)
    ]
    return bool(rivet_queue.held_reason(labels, bool(node.get("isDraft")), cfg))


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
        pullRequests(states:OPEN,first:100){
          totalCount pageInfo{hasNextPage}
          nodes{
            number isDraft headRefOid
            labels(first:50){nodes{name}}
            commits(last:1){nodes{commit{statusCheckRollup{
              contexts(first:100){nodes{
                ... on CheckRun { name status conclusion startedAt }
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
    default = str(((repo_data.get("defaultBranchRef") or {}).get("name") or "")).strip()
    head_branch = (os.environ.get("WAKE_HEAD_BRANCH") or "").strip()
    trigger = (os.environ.get("WAKE_TRIGGER_EVENT") or "").strip()
    if default and (head_branch == default or trigger == "push"):
        return True, "main's own CI finished"
    pulls = repo_data.get("pullRequests") or {}
    nodes = pulls.get("nodes") if isinstance(pulls, dict) else None
    if not isinstance(nodes, list) or pulls.get("pageInfo", {}).get("hasNextPage"):
        return True, "open pull requests were unreadable or more than one page"
    land_env = os.environ.get("WAKE_LAND_CHECKS") or os.environ.get("RIVET_LAND_CHECKS") or ""
    ignore_env = os.environ.get("WAKE_IGNORE_CHECKS") or os.environ.get("RIVET_IGNORE_CHECKS") or ""
    hold_env = os.environ.get("WAKE_HOLD_LABELS") or os.environ.get("RIVET_HOLD_LABELS") or ""
    cfg_land, cfg_ignore, cfg_holds = _config_lists(os.environ.get("WAKE_CONFIG") or "")
    land = _split(land_env) or cfg_land
    ignore = _split(ignore_env) or cfg_ignore
    holds = _split(hold_env) or cfg_holds
    env = {
        "RIVET_LAND_CHECKS": "\n".join(land),
        "RIVET_IGNORE_CHECKS": "\n".join(ignore),
        "RIVET_HOLD_LABELS": "\n".join(holds),
    }
    cfg = rivet_queue.load_queue_config({}, env, flaky=())
    required = _required(repo, default or "main")
    if required is None and not cfg.land_checks:
        return True, "required checks unreadable and land-checks empty"
    required = required or ()
    landable = 0
    pending_only = 0
    for node in nodes:
        if not isinstance(node, dict):
            return True, "unreadable pull request"
        if _held(node, cfg):
            continue
        landable += 1
        rows = rivet_queue.check_rows(_contexts(node))
        found = rivet_queue.verdict(rows, required, cfg, lambda _: 1)
        if found.state == "green":
            return True, f"#{node.get('number')} has every counted check green"
        if found.state in {"red", "retry"}:
            return True, f"#{node.get('number')} has a counted check that is not green"
        if found.state == "pending":
            pending_only += 1
            continue
        return True, f"#{node.get('number')} check state is {found.state}"
    if landable == 0:
        return False, "every open pull request is a draft or held"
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
