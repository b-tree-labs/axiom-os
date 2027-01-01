# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Skills for the loop's phase 3: ``release.guards`` and ``release.auto_revert``.

``guards`` runs the cheap guards for a pushed range and reports the change's tier. The
pre-push hook and ``loop-guards.yml`` both call it through ``axi release guards``.

``auto_revert`` judges one main commit and, only with ``act`` and the repository
variable ``AXIOM_AUTO_REVERT=1``, reverts it and asks its author. Without both it is a
dry run that says what it would do.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from axiom.infra.skills import SkillContext, SkillResult

ENABLE_VARIABLE = "AXIOM_AUTO_REVERT"
KILL_VARIABLE = "AXIOM_LANDER_KILL"


def _truthy(value: Any) -> bool:
    return value not in (None, False, "", "false", "0", 0)


def _toplevel() -> Path:
    try:
        done = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL
        )
        if done.returncode == 0 and done.stdout.strip():
            return Path(done.stdout.strip())
    except OSError:
        pass
    return Path.cwd()


def guards(params: dict[str, Any], ctx: SkillContext) -> SkillResult:  # noqa: ARG001
    """Run the cheap guards on ``base..head`` and report the tier. Fails when a guard fails."""
    from axiom.extensions.builtins.release.guards import run_guards

    root = Path(params["root"]) if params.get("root") else _toplevel()
    only = params.get("only")
    if isinstance(only, str):
        only = [part.strip() for part in only.split(",") if part.strip()]
    report = run_guards(
        root,
        base=str(params.get("base") or "").strip(),
        head=str(params.get("head") or "HEAD").strip() or "HEAD",
        only=only or None,
        runner=params.get("_runner"),
        stamp=bool(params.get("stamp")),
        fail_fast=bool(params.get("fail_fast")),
        incremental=bool(params.get("incremental")),
    )
    value = report.to_dict()
    if not params.get("quiet"):
        if (params.get("format") or "text") == "json":
            print(json.dumps(value, indent=2))
        else:
            print(report.render(), end="")
    failed = [r.id for r in report.results if not r.ok]
    return SkillResult(ok=report.ok, errors=[f"guard failed: {g}" for g in failed], value=value)


def _blame_selector(params: dict[str, Any]):
    """The repository's test selector for blaming failing tests (#2037): one handed in, else the
    testmon map when this checkout has one. None when neither exists; blame then rests on the
    other evidence (own file, imports, package, name)."""
    if params.get("_selector") is not None:
        return params["_selector"]
    from axiom.extensions.builtins.release.selectors import TestmonSelector

    database = Path(".testmondata")
    return TestmonSelector(database, context="pull_request") if database.is_file() else None


def auto_revert(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Judge one main commit; revert it and ask its author only when turned on."""
    from axiom.extensions.builtins.release import auto_revert as AR
    from axiom.extensions.builtins.release import main_restore as MR
    from axiom.extensions.builtins.release import release_lock
    from axiom.extensions.builtins.release.ci_health.client import GhClient
    from axiom.extensions.builtins.release.ci_health.config import load_ci_health
    from axiom.extensions.builtins.release.lander.loop_guard import LanderRefused

    try:
        config = params.get("_config") or load_ci_health(Path(params["config"]) if params.get("config") else None)
    except (LanderRefused, ValueError) as exc:
        return SkillResult(ok=False, errors=[str(exc)])
    repo = str(params.get("repo") or "").strip()
    if not repo:
        return SkillResult(ok=False, errors=["no repo: pass --repo owner/name"])
    client = params.get("_client") or GhClient()
    sha = str(params.get("sha") or "").strip()
    if not sha:
        try:
            sha = client.branch_head(repo, config.default_branch)
        except Exception as exc:  # noqa: BLE001 - reported, never guessed
            return SkillResult(ok=False, errors=[f"no sha given and the branch head could not be read: {exc}"])
    wanted = _truthy(params.get("act"))
    enabled = os.environ.get(ENABLE_VARIABLE, "") == "1"
    killed = os.environ.get(KILL_VARIABLE, "") == "1"
    act = wanted and enabled and not killed
    if act:
        dry = ""
    elif wanted and killed:
        dry = f"stopped: {KILL_VARIABLE} is 1"
    elif wanted:
        dry = f"dry run: {ENABLE_VARIABLE} is not 1, so --act was ignored"
    else:
        dry = "dry run: pass --act with the repository variable set to turn it on"
    state_dir = Path(params.get("state_dir") or ctx.state_dir)
    forge = params.get("_lock_forge") or release_lock.GhLockForge(repo)
    lock = release_lock.current(state_dir, repo, forge)
    findings = None
    if params.get("findings"):
        try:
            findings = MR.Findings.from_dict(json.loads(Path(params["findings"]).read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            # The job that runs the tests died. What it would have said is not known, and not assumed.
            print(f"the failing tests' results could not be read: {exc}")
            findings = MR.Findings(unsettled="the job that runs the failing tests gave no result")
    if act and findings is None and not params.get("plan_out"):
        # Nobody would run the tests (a repository whose workflow has no job for it): decide without.
        config = replace(config, restore=replace(config.restore, probe=False))
    decision = AR.decide(
        client, config, repo, sha, lock=lock, selector=_blame_selector(params), findings=findings,
        tags=params.get("_tags"),
    )
    if wanted and not enabled:
        decision.reasons.append(f"{ENABLE_VARIABLE} is not 1: nothing is reverted, re-run or asked")
    git = params.get("_git") or AR.GitRevert(_toplevel())
    from axiom.extensions.builtins.release.lander.decisions import JsonlDecisionLedger

    ledger = JsonlDecisionLedger(state_dir)
    AR.carry_out(client, config, decision, git=git, act=act, sender=params.get("_sender"), dry_reason=dry, ledger=ledger)
    if act and decision.action == AR.PROBE and params.get("plan_out"):
        Path(params["plan_out"]).write_text(json.dumps(decision.plan), encoding="utf-8")
    value = decision.to_dict()
    if not params.get("quiet"):
        if (params.get("format") or "text") == "json":
            print(json.dumps(value, indent=2, default=str))
        else:
            print(decision.render(), end="")
    return SkillResult(ok=not decision.errors, errors=list(decision.errors), value=value)


def probe_main(params: dict[str, Any], ctx: SkillContext) -> SkillResult:  # noqa: ARG001
    """Run the failing tests of an ``auto_revert`` plan on the candidate landings. Writes to no forge."""
    from axiom.extensions.builtins.release import main_restore as MR
    from axiom.extensions.builtins.release.probe import GitProber

    try:
        plan = MR.Plan(**json.loads(Path(str(params.get("plan") or "")).read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError) as exc:
        return SkillResult(ok=False, errors=[f"the plan could not be read: {exc}"])
    prober = params.get("_prober") or GitProber(_toplevel(), prepare=plan.prepare, minutes=plan.max_minutes)
    started = time.monotonic()
    findings = MR.investigate(plan, prober)
    findings.seconds = round(time.monotonic() - started, 1)
    value = findings.to_dict()
    if params.get("out"):
        Path(params["out"]).write_text(json.dumps(value), encoding="utf-8")
    if not params.get("quiet"):
        print(json.dumps(value, indent=2))
    return SkillResult(ok=True, value=value)
