# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Skills: ``release.ci_health`` (read), ``release.ci_sweep`` (scheduled),
``release.ci_lint`` (read), ``release.ci_digest`` (weekly) and
``release.ci_main_watch`` (the forge-side schedule).

``ci_health`` and ``ci_lint`` only read, so they are on the MCP and chat
surfaces. ``ci_sweep`` cancels superseded runs and sends alerts; it runs from
the schedule and the CLI. ``ci_main_watch`` keeps one incident and writes only
with ``act``.

A read that saw nothing fails. It does not return an empty clean result.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from axiom.extensions.builtins.release.ci_health import incidents, main_watch, stale_incidents
from axiom.extensions.builtins.release.ci_health.client import CIClient, CIClientError, GhClient
from axiom.extensions.builtins.release.ci_health.config import CIHealthConfig, load_ci_health
from axiom.extensions.builtins.release.ci_health.lint import lint_dir, lint_protection
from axiom.extensions.builtins.release.ci_health.report import (
    gather,
    render_digest,
    render_text,
    sweep,
    to_json,
)
from axiom.extensions.builtins.release.lander.loop_guard import LanderRefused
from axiom.extensions.builtins.release.watch_integrity import BLIND, GREEN, RED
from axiom.infra.skills import SkillContext, SkillResult


def _config(params: dict[str, Any]) -> CIHealthConfig:
    path = Path(params["config"]) if params.get("config") else None
    return load_ci_health(path)


def _repos(params: dict[str, Any], config: CIHealthConfig, state_dir: Path) -> tuple[str, ...]:
    raw = params.get("repo") or params.get("repos")
    if isinstance(raw, str) and raw.strip():
        return tuple(part.strip() for part in raw.split(",") if part.strip())
    if isinstance(raw, (list, tuple)) and raw:
        return tuple(str(part) for part in raw)
    if config.repos:
        return config.repos
    from axiom.extensions.builtins.release.actions_spend import watched_repos

    return watched_repos(state_dir)


def _client(params: dict[str, Any]) -> CIClient:
    client = params.get("_client")
    return client if client is not None else GhClient()


def _emit(report, params: dict[str, Any]) -> None:
    fmt = params.get("format") or params.get("fmt") or "text"
    print(to_json(report) if fmt == "json" else render_text(report), end="")


def ci_health(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Read-only CI health: spend, projection, minutes by repo/workflow/event/job, waste signals."""
    state_dir = Path(params.get("state_dir") or ctx.state_dir)
    try:
        config = _config(params)
    except (LanderRefused, ValueError) as exc:
        return SkillResult(ok=False, errors=[str(exc)])
    repos = _repos(params, config, state_dir)
    if not repos:
        return SkillResult(ok=False, errors=["no repo: pass --repo owner/name or set ci_health.repos"])
    report = gather(_client(params), config, repos=repos, state_dir=state_dir)
    if not params.get("quiet"):
        _emit(report, params)
    if report.watch.state == BLIND:
        return SkillResult(ok=False, errors=list(report.watch.reasons), value=report.to_dict())
    return SkillResult(ok=True, value=report.to_dict())


def ci_head(params: dict[str, Any], ctx: SkillContext) -> SkillResult:  # noqa: ARG001
    """The CI verdict for one head: success, failure, pending or superseded.

    ``sha`` defaults to the branch's current head on the forge. The answer comes
    from that head's own runs, never from the last completed run (#1782). A forge
    that cannot be read fails the call, so a caller such as the pre-push hook can
    fall back rather than read ``unknown`` as green or red.
    """
    from axiom.extensions.builtins.release.ci_health.head import head_verdict

    try:
        config = _config(params)
    except (LanderRefused, ValueError) as exc:
        return SkillResult(ok=False, errors=[str(exc)])
    repo = str(params.get("repo") or "").strip()
    if not repo:
        return SkillResult(ok=False, errors=["no repo: pass --repo owner/name"])
    verdict = head_verdict(
        _client(params),
        config,
        repo,
        sha=str(params.get("sha") or "").strip(),
        branch=str(params.get("branch") or "").strip(),
        now=datetime.now(UTC),
    )
    value = verdict.to_dict()
    if not params.get("quiet"):
        if (params.get("format") or params.get("fmt") or "text") == "json":
            print(json.dumps(value, indent=2))
        else:
            print(verdict.line())
    if not verdict.readable:
        return SkillResult(ok=False, errors=list(verdict.reasons), value=value)
    return SkillResult(ok=True, value=value)


def ci_sweep(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """The scheduled check: cancel superseded runs, record budget state, alert on crossings.

    ``act`` defaults to true from the schedule. ``--dry-run`` proposes the
    cancels and sends nothing.
    """
    state_dir = Path(params.get("state_dir") or ctx.state_dir)
    try:
        config = _config(params)
    except (LanderRefused, ValueError) as exc:
        return SkillResult(ok=False, errors=[str(exc)])
    repos = _repos(params, config, state_dir)
    if not repos:
        return SkillResult(ok=False, errors=["no repo: pass --repo owner/name or set ci_health.repos"])
    dry = bool(params.get("dry_run"))
    act = not dry and params.get("act", True) not in (False, "false", "0", 0)
    notify = not dry and params.get("notify", True) not in (False, "false", "0", 0)
    report = sweep(
        _client(params),
        config,
        repos=repos,
        state_dir=state_dir,
        act=act,
        notify=notify,
        sender=params.get("_sender"),
    )
    if not params.get("quiet"):
        _emit(report, params)
    return SkillResult(ok=True, value=report.to_dict())


def _workflow_count(root: Path) -> int:
    return len([*root.glob("*.yml"), *root.glob("*.yaml")]) if root.is_dir() else 0


def _lint_forge(client: CIClient, repo: str, config: CIHealthConfig) -> tuple[list, int, str]:
    """Lint the workflows ``repo`` holds on its default branch, read from the forge."""
    files = client.workflow_files(repo, config.default_branch)
    with tempfile.TemporaryDirectory() as tmp:
        for name, text in files.items():
            (Path(tmp) / Path(name).name).write_text(text, encoding="utf-8")
        return lint_dir(Path(tmp), long_job_minutes=config.long_job_minutes), len(files), f"{repo}@{config.default_branch}"


def ci_lint(params: dict[str, Any], ctx: SkillContext) -> SkillResult:  # noqa: ARG001
    """Warn on workflow shapes that waste minutes. Never a blocker.

    A repo names what to lint, so it is read from the forge: the working
    directory may be any other repository, or none. No repo and no path means
    the working directory. Nothing to lint is a failure, never a clean result.
    """
    try:
        config = _config(params)
    except (LanderRefused, ValueError) as exc:
        return SkillResult(ok=False, errors=[str(exc)])
    repo = str(params.get("repo") or "").strip()
    if repo and not params.get("path"):
        try:
            findings, count, source = _lint_forge(_client(params), repo, config)
        except CIClientError as exc:
            return SkillResult(ok=False, errors=[f"{repo}: workflows not read: {exc}"], value={"findings": [], "path": ""})
        root = Path(source)
    else:
        root = Path(params.get("path") or (Path.cwd() / ".github" / "workflows"))
        count, source = _workflow_count(root), str(root)
        findings = lint_dir(root, long_job_minutes=config.long_job_minutes)
    if not count:
        error = f"no workflow files in {source}: pass --repo owner/name or --path"
        return SkillResult(ok=False, errors=[error], value={"findings": [], "path": str(root)})
    if repo and params.get("protection", True) not in (False, "false", "0"):
        client = _client(params)
        findings.extend(
            lint_protection(
                client.branch_protection(repo, config.default_branch),
                client.branch_rules(repo, config.default_branch),
                branch=f"{repo}@{config.default_branch}",
            )
        )
    rows = [f.to_dict() for f in findings]
    if not params.get("quiet"):
        if (params.get("format") or "text") == "json":
            print(json.dumps(rows, indent=2))
        else:
            for finding in findings:
                print(finding.line())
            print(f"ci lint: {len(findings)} warning(s) in {count} workflow(s) from {source}")
    return SkillResult(ok=True, value={"findings": rows, "path": str(root), "source": source, "workflows_checked": count})


def _start_restore(client: CIClient, config: CIHealthConfig, repo: str, reading, *, act: bool, now: datetime) -> str:
    """The time limit on a red main: start the auto-revert workflow on its head once the limit has passed.

    The workflow run events alone cannot keep time: an answer that said "wait" gets no later event, and
    the forge drops a queued judgement when a newer one arrives.
    """
    rules = config.restore
    if reading.state != RED or not reading.red_since:
        return "main is not red"
    since = datetime.strptime(reading.red_since, "%Y-%m-%d %H:%MZ").replace(tzinfo=UTC)
    if now - since < timedelta(minutes=rules.after_minutes):
        return f"red since {reading.red_since}, under the {rules.after_minutes} minute limit"
    if not rules.workflow or os.environ.get("AXIOM_AUTO_REVERT") != "1":
        return "past the limit; automatic revert is off"
    if os.environ.get("AXIOM_LANDER_KILL") == "1":
        return "past the limit; stopped by AXIOM_LANDER_KILL"
    if reading.verdict_sha != reading.head_sha:
        return "past the limit; main's head has no finished run yet, and that run decides"
    if incidents.judged(client, config, repo, reading.head_sha):
        return "past the limit; this head already has its answer"
    if not act:
        return "would start the auto-revert workflow"
    client.dispatch_workflow(repo, rules.workflow, config.default_branch, {"sha": reading.head_sha})
    return f"started {rules.workflow} for {reading.head_sha[:10]}"


def ci_main_watch(params: dict[str, Any], ctx: SkillContext) -> SkillResult:  # noqa: ARG001
    """Read the default branch and keep its one incident. Writes only with ``act``."""
    try:
        config = _config(params)
    except (LanderRefused, ValueError) as exc:
        return SkillResult(ok=False, errors=[str(exc)])
    repo = str(params.get("repo") or "").strip()
    if not repo:
        return SkillResult(ok=False, errors=["no repo: pass --repo owner/name"])
    act = params.get("act") not in (None, False, "false", "0", 0)
    stale = str(params.get("stale_incidents") or "")
    if stale == "list":
        # The dry run: judge every open CI incident, say what would close, write nothing.
        findings = stale_incidents.scan(_client(params), config, repo)
        value = {"stale_incidents": [f.to_dict() for f in findings], "closed": []}
        if not params.get("quiet"):
            if (params.get("format") or "text") == "json":
                print(json.dumps(value, indent=2))
            else:
                print(stale_incidents.render(findings, act=False), end="")
        return SkillResult(ok=True, value=value)
    outcome = main_watch.watch_main(_client(params), config, repo, now=datetime.now(UTC), act=act)
    value = outcome.to_dict()
    if outcome.ok and act and (stale == "close" or config.close_stale_incidents):
        client = _client(params)
        try:
            findings = stale_incidents.scan(client, config, repo)
            value["closed_incidents"] = stale_incidents.close(client, repo, findings)
            value["stale_incidents"] = [f.to_dict() for f in findings]
        except CIClientError as exc:
            outcome.error = f"stale incidents: {exc}"
            value["error"] = outcome.error
        if not params.get("quiet") and value.get("closed_incidents"):
            print("closed incidents whose cause is gone: " + ", ".join(f"#{n}" for n in value["closed_incidents"]))
    if outcome.ok:
        client = _client(params)
        try:
            if outcome.reading.state == GREEN:
                value["recovered"] = incidents.close_recovered(client, config, repo, now=datetime.now(UTC), act=act)
            value["restore"] = _start_restore(client, config, repo, outcome.reading, act=act, now=datetime.now(UTC))
        except CIClientError as exc:
            outcome.error = f"restore: {exc}"
            value["error"] = outcome.error
        if not params.get("quiet") and (params.get("format") or "text") != "json":
            if value.get("recovered"):
                print("green again; closed " + ", ".join(f"#{n}" for n in value["recovered"]))
            print(f"restore: {value.get('restore') or 'not read'}")
    if not params.get("quiet"):
        if (params.get("format") or "text") == "json":
            print(json.dumps(value, indent=2))
        else:
            print(main_watch.render_status(outcome.reading))
            print(f"incident: {outcome.action} #{outcome.number}" if outcome.number else f"incident: {outcome.action}")
            if outcome.error:
                print(f"error: {outcome.error}")
    return SkillResult(ok=outcome.ok, errors=[outcome.error] if outcome.error else [], value=value)


def ci_digest(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """The weekly digest, sent through HERALD to the configured recipients."""
    state_dir = Path(params.get("state_dir") or ctx.state_dir)
    try:
        config = _config(params)
    except (LanderRefused, ValueError) as exc:
        return SkillResult(ok=False, errors=[str(exc)])
    repos = _repos(params, config, state_dir)
    if not repos:
        return SkillResult(ok=False, errors=["no repo: pass --repo owner/name or set ci_health.repos"])
    report = gather(_client(params), config, repos=repos, state_dir=state_dir)
    text = render_digest(report)
    if not params.get("quiet"):
        print(text, end="")
    sent: list[dict] = []
    if not params.get("dry_run"):
        from axiom.extensions.builtins.release.ci_health.alerts import Alert, send_alerts

        digest = Alert(
            "digest",
            "normal",
            "RIVET weekly CI digest",
            "Read-only summary; no action taken.",
            "Pick the top waste signal to act on this week.",
            f"digest:{report.checked_at[:10]}",
            detail=text,
        )
        sent = send_alerts([digest], config.notify_recipients, already_sent=set(), sender=params.get("_sender"))
    return SkillResult(ok=True, value={"digest": text, "sent": sent})
