# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``release`` skills — invocable through the platform SkillRegistry.

The release surface consolidates the pre-2026-05-30 ``axi rivet``
(verbose control surface — status / check / patterns / plan / watch /
…) and ``axi release`` (the simple positional bump). Per ADR-056 each
CLI verb maps 1:1 to a registered skill function.

Legacy implementations stay in ``_legacy_rivet_cli`` (most verbs) and
``_legacy_release_cli`` (the bump operation, renamed ``cut``); skill
modules here are thin ``(params, ctx) → SkillResult`` adapters.
"""

from __future__ import annotations

import argparse
from typing import Any

from axiom.infra.skill_declarations import NextStep
from axiom.infra.skills import SkillContext, SkillRegistry, SkillResult, SkillSpec, default_registry

from .. import _legacy_release_cli as _release_legacy
from .. import _legacy_rivet_cli as _rivet_legacy
from axiom.infra.paths import get_user_state_dir

_NAMESPACE = "release"


class _Tee:
    """Standard output that also keeps what was printed."""

    def __init__(self, out) -> None:
        self._out, self.kept = out, []

    def write(self, text: str) -> int:
        self.kept.append(text)
        return self._out.write(text)

    def __getattr__(self, name: str):
        return getattr(self._out, name)


def _wrap_int_handler(legacy_fn, *, keep: bool = False):
    """Wrap an int-returning legacy `_cmd_X(args)` as a SkillResult skill.

    ``keep`` returns what it printed as ``value["text"]`` too: over MCP nobody sees standard
    output, so a tool that only prints answers with nothing.
    """

    def run(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
        import contextlib
        import sys

        args = argparse.Namespace(**params)
        tee = _Tee(sys.stdout)
        try:
            with contextlib.redirect_stdout(tee) if keep else contextlib.nullcontext():
                rc = legacy_fn(args)
        except SystemExit as e:
            rc = int(e.code) if e.code is not None else 0
        except Exception as exc:
            return SkillResult(ok=False, errors=[f"{type(exc).__name__}: {exc}"])
        text = "".join(tee.kept).strip()
        return SkillResult(ok=(rc == 0), value={"text": text} if text else None)

    run.__name__ = f"run_{getattr(legacy_fn, '__name__', 'unknown').removeprefix('_cmd_')}"
    return run


def cut(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """``axi release cut <part>`` — bump version + tag + push."""
    # The legacy release main() does its own argparse; we hand it
    # reconstructed argv. Simpler than threading params through.
    part = params.get("part")
    argv: list[str] = []
    if part:
        argv.append(part)
    for flag in ("dry_run", "status", "changelog", "tag_only", "no_push", "skip_tests", "yes"):
        if params.get(flag):
            argv.append("--" + flag.replace("_", "-"))
    try:
        rc = _release_legacy.main(argv)
    except SystemExit as e:
        rc = int(e.code) if e.code is not None else 0
    except Exception as exc:
        return SkillResult(ok=False, errors=[f"{type(exc).__name__}: {exc}"])
    return SkillResult(ok=(rc == 0))


# Rivet's verb-to-handler map lives in _legacy_rivet_cli.main. We'd
# rather invoke its handlers directly. Lookups must match what
# _legacy_rivet_cli.main() dispatches.
def _rivet_handler(name):
    return getattr(_rivet_legacy, f"_cmd_{name}", None)


# Imperative-leaf verbs from rivet (1:1).
_status_legacy = _wrap_int_handler(_rivet_handler("status"), keep=True)


def status(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """``axi release status``: the legacy build status, plus this machine's release lock."""
    result = _status_legacy(params, ctx)
    try:
        from pathlib import Path

        from .. import release_lock as _rl

        state_dir = Path(params.get("state_dir") or ctx.state_dir)
        lock = _rl.load(state_dir)
        # Returned, never printed: this skill is on the MCP surface, where
        # stdout is the protocol channel. The CLI prints the line.
        line = f"Release lock: {_rl.render(lock, repo=lock.repo) if lock else 'none held here'}"
        value = dict(result.value) if isinstance(result.value, dict) else {}
        value["release_lock"] = line
        result.value = value
    except Exception:  # noqa: BLE001 - the lock line never fails the status
        pass
    return result


status.__name__ = "run_status"
mode = _wrap_int_handler(_rivet_handler("mode"))
check = _wrap_int_handler(_rivet_handler("check"), keep=True)
plan = _wrap_int_handler(_rivet_handler("plan"), keep=True)
sync = _wrap_int_handler(_rivet_handler("sync"))
watch = _wrap_int_handler(_rivet_handler("watch"))
unwatch = _wrap_int_handler(_rivet_handler("unwatch"))
pause = _wrap_int_handler(_rivet_handler("pause"))
resume = _wrap_int_handler(_rivet_handler("resume"))
# `heartbeat` is the load-bearing dispatcher target. Per the 2026-06-01
# autopsy: launchd / systemd fire `axi release heartbeat` every
# heartbeat_interval seconds. The previous omission of this skill
# bricked RIVET's heartbeat.jsonl writer for 28 hours. NEVER drop it
# from this dispatch chain again — KEEL's heartbeat_liveness_audit
# (added in this PR) catches recurrence by watching ``~/.axi/agents/
# <agent>/heartbeat.jsonl`` staleness.
heartbeat = _wrap_int_handler(_rivet_handler("heartbeat"))


# Grammar-restructured (rivet → release):
#   patterns        → list patterns
#   watched         → list watched
#   paused          → list paused
#   close-stale     → close stale

_LIST_RESOURCES = {
    "patterns": _rivet_handler("patterns"),
    "watched": _rivet_handler("watched"),
    "paused": _rivet_handler("paused"),
}


def list_(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """``axi release list <patterns|watched|paused>``."""
    resource = params.get("resource")
    h = _LIST_RESOURCES.get(resource)
    if h is None:
        return SkillResult(
            ok=False,
            errors=[f"unknown list resource {resource!r}; supported: {sorted(_LIST_RESOURCES)}"],
        )
    return _wrap_int_handler(h, keep=True)(params, ctx)


def cross_repo_pr_watch(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """``axi release cross-repo-pr-watch`` — fan out trunk-CI watch
    across the configured repo list (``~/.axi/agents/rivet/watched-repos.toml``).

    Filled the gap behind the 2026-05-30 → 2026-06-01 silent domain-consumer
    red main. Skill returns a structured value so MCP/CLI consumers can render
    a per-repo summary.
    """
    from pathlib import Path

    from axiom.extensions.builtins.release.cross_repo_pr_watch import (
        cross_repo_pr_watch as _do,
    )
    from axiom.extensions.builtins.release.cross_repo_pr_watch import (
        default_config_path,
        load_watched_repos,
    )

    config_path = Path(params.get("config", default_config_path()))
    state_dir = Path(params.get("state_dir") or get_user_state_dir())
    targets = load_watched_repos(config_path)
    if not targets:
        return SkillResult(
            ok=True,
            value={
                "watched": 0,
                "findings": [],
                "config_path": str(config_path),
                "note": "no watched repos configured; edit the config to add some",
            },
        )
    findings, snapshots = _do(targets, state_dir=state_dir)
    return SkillResult(
        ok=True,
        value={
            "watched": len(targets),
            "polled": len(snapshots),
            "findings": [
                {
                    "repo": f.repo,
                    "ref": f.ref,
                    "severity": f.severity,
                    "detail": f.detail,
                    "url": f.run_url,
                }
                for f in findings
            ],
            "config_path": str(config_path),
        },
    )


def close(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """``axi release close stale`` — only one resource for now."""
    resource = params.get("resource")
    if resource != "stale":
        return SkillResult(
            ok=False,
            errors=[f"unknown close resource {resource!r}; supported: stale"],
        )
    return _wrap_int_handler(_rivet_handler("close_stale"))(params, ctx)


def changelog(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """``axi release changelog`` \u2014 the story between two refs, out of the box.

    Sources: curated CHANGELOG.md sections, else grouped commit subjects.
    ``--ai`` (default auto) polishes either through the platform LLM gateway:
    related changes grouped semantically, each item phrased
    "<what changed> \u2014 <benefit to a user type>" \u2014 falling back to
    the deterministic grouping whenever no tier resolves. ``--since`` accepts
    a ref or a YYYY-MM-DD date; ``--releases N`` scopes to the last N tagged
    releases; ``--user`` + ``--since-viewed``/``--mark-viewed`` give each
    logged-in principal a personal "what's new since I last looked" (state
    keyed by principal \u2014 web surfaces pass the gate identity).
    """
    from pathlib import Path

    from .. import changelog as _cl

    repo = Path(params.get("repo") or ".").expanduser()
    to_ref = params.get("to_ref") or "HEAD"
    from_ref = params.get("from_ref")
    state_file = params.get("state_file")
    principal = params.get("user")
    releases = params.get("releases")
    if releases:
        tags = _cl.recent_tags(repo, to_ref=to_ref)
        if not tags:
            return SkillResult(
                ok=False, errors=[f"--releases {releases}: no tags reachable from {to_ref}"]
            )
        if to_ref == "HEAD":
            to_ref = tags[0]  # curated sections match version headings, not HEAD
        n = int(releases)
        from_ref = tags[n] if len(tags) > n else None
    if not from_ref and not releases and principal and params.get("since_viewed"):
        from_ref = _cl.read_viewed(ctx.state_dir, principal)
    if not from_ref and not releases and state_file:
        from_ref = _cl.read_state(Path(state_file).expanduser())
    ai = params.get("ai") or "auto"
    try:
        log = _cl.build(
            repo,
            from_ref=from_ref,
            to_ref=to_ref,
            limit=int(params.get("limit") or 20),
            changelog_file=params.get("changelog_file", "auto"),
        )
        if ai != "off":
            log.polished = _cl.polish(log, gateway=params.get("_gateway"))
            if ai == "on" and log.polished is None and (log.commits or log.curated):
                return SkillResult(
                    ok=False,
                    errors=["--ai on: no LLM gateway available (or it returned garbage)"],
                )
        rendered = _cl.render(log, fmt=params.get("fmt") or "text")
    except Exception as exc:
        return SkillResult(ok=False, errors=[f"{type(exc).__name__}: {exc}"])
    print(rendered)
    if state_file and params.get("update_state"):
        _cl.write_state(Path(state_file).expanduser(), to_ref)
    if principal and params.get("mark_viewed"):
        _cl.write_viewed(ctx.state_dir, principal, to_ref)
    return SkillResult(
        ok=True,
        value={
            "since": log.from_ref,
            "from": log.from_ref,
            "to": log.to_ref,
            "count": log.count,
            "rendered": rendered,
            "polished": log.polished is not None,
            "sections": [{"title": t, "items": i} for t, i in (log.polished or log.sections())],
            "curated": bool(log.curated),
        },
    )


#: Facts ``release.ci_repair`` accepts beyond the log. Each is optional; with
#: none of them the plan is exactly what it was before facts existed.
_CI_REPAIR_FACTS = (
    "pr",
    "pr_files",
    "check_globs",
    "base_branch",
    "base_result",
    "base_result_at",
    "upstream_release_at",
    "workflow",
    "job",
    "branch_pushable",
    "in_flight",
    "diff_stats",
    "verify_result",
    "codeowners",
    "recent_authors",
    "actor",
)
_CI_REPAIR_LISTS = {"pr_files", "check_globs"}
_CI_REPAIR_JSON = {"in_flight", "recent_authors", "version_changes"}


def _ci_repair_facts(params: dict[str, Any]) -> dict[str, Any]:
    import json

    facts: dict[str, Any] = {}
    for key in (*_CI_REPAIR_FACTS, "version_changes"):
        value = params.get(key)
        if value is None or value == "":
            continue
        if key in _CI_REPAIR_LISTS and isinstance(value, str):
            value = [item.strip() for item in value.replace(",", "\n").splitlines() if item.strip()]
        elif key in _CI_REPAIR_JSON and isinstance(value, str):
            value = json.loads(value)
        facts[key] = value
    return facts


def ci_repair(params: dict[str, Any], ctx: SkillContext) -> SkillResult:  # noqa: ARG001
    """The repair for a CI failure, for any harness on the MCP.

    With facts (the pull request's files, the base branch's result, the
    workflow, and after a run the diff stats and verify result) the plan
    also says who caused it, pins CI's toolchain, and decides the push.
    """
    from ..ci_flow import plan_repair

    log = str(params.get("log") or "").strip()
    if not log:
        return SkillResult(ok=False, errors=["log is required"])
    try:
        attempts = int(params.get("attempts") or 0)
    except (TypeError, ValueError):
        return SkillResult(ok=False, errors=["attempts must be an integer"])
    try:
        facts = _ci_repair_facts(params)
    except ValueError as exc:
        return SkillResult(ok=False, errors=[f"a fact is not valid JSON: {exc}"])
    return SkillResult(
        ok=True,
        value=plan_repair(
            log, str(params.get("check") or ""), attempts=attempts, facts=facts or None
        ),
    )


def review(params: dict[str, Any], ctx: SkillContext) -> SkillResult:  # noqa: ARG001
    """Pick a review model that did not write the change."""
    from ..ci_flow import choose_reviewer

    raw = params.get("models") or []
    if isinstance(raw, str):
        models = [part.strip() for part in raw.split(",") if part.strip()]
    else:
        models = [str(part) for part in raw]
    picked = choose_reviewer(str(params.get("author_model") or ""), models)
    if not picked["ok"]:
        return SkillResult(ok=False, errors=[picked["reason"]])
    value = dict(picked)
    pull = str(params.get("pull") or "").strip()
    if pull:
        value["pull"] = pull
    return SkillResult(ok=True, value=value)


def land(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Report how open pull requests would batch. Propose writes local state only."""
    from axiom.extensions.builtins.release.lander import skill as lander

    if params.get("act") and not params.get("propose"):
        return SkillResult(
            ok=False, errors=["release.land only reports; merging is release.land_act"]
        )
    return lander.land(params, ctx)


def land_act(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Land an eligible green pull request. The write half of ``axi release land --act``."""
    from axiom.extensions.builtins.release.lander import skill as lander

    return lander.land({**params, "act": True}, ctx)


def ci_health(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Actions spend, projection, minutes by repo/workflow/event/job, and waste signals. Reads only."""
    from axiom.extensions.builtins.release.ci_health.skill import ci_health as _do

    return _do(params, ctx)


def ci_head(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """The CI verdict for one head: success, failure, pending or superseded. Reads only."""
    from axiom.extensions.builtins.release.ci_health.skill import ci_head as _do

    return _do(params, ctx)


# -- the release lock -------------------------------------------------------------


def _lock_repo(params: dict[str, Any]) -> str:
    repo = str(params.get("repo") or "").strip()
    if repo:
        return repo
    try:
        return _release_legacy.ReleaseManager().repo_slug() or "local"
    except Exception:  # noqa: BLE001 - outside a checkout there is no slug
        return "local"


def _lock_forge_for(params: dict[str, Any], repo: str):
    forge = params.get("_lock_forge")
    if forge is not None:
        return forge
    from ..release_lock import GhLockForge, NullLockForge

    return GhLockForge(repo) if "/" in repo else NullLockForge()


def _lock_recipients(params: dict[str, Any]) -> tuple[str, ...]:
    from pathlib import Path

    from ..ci_health.config import load_ci_health

    try:
        return load_ci_health(Path(params["config"]) if params.get("config") else None).notify_recipients
    except Exception:  # noqa: BLE001 - a bad config does not stop a lock
        return ()


def _emit_lock(value: dict, params: dict[str, Any]) -> None:
    import json

    if params.get("quiet"):
        return
    if (params.get("format") or params.get("fmt") or "text") == "json":
        print(json.dumps(value, indent=2, default=str))
    else:
        print(value.get("line") or value.get("why") or "")


def lock(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """``axi release lock``: take the release lock for a person's window."""
    from datetime import UTC, datetime
    from pathlib import Path

    from .. import release_lock as _rl

    repo = _lock_repo(params)
    state_dir = Path(params.get("state_dir") or ctx.state_dir)
    forge = _lock_forge_for(params, repo)
    now = datetime.now(UTC)
    try:
        minutes = int(params.get("minutes") or _rl.DEFAULT_MINUTES)
    except (TypeError, ValueError):
        return SkillResult(ok=False, errors=["minutes must be an integer"])
    try:
        _rl.take(
            state_dir,
            repo,
            reason=str(params.get("reason") or "manual release window"),
            held_by=_rl.default_holder(),
            forge=forge,
            now=now,
            minutes=minutes,
            sender=params.get("_sender"),
            recipients=_lock_recipients(params),
        )
    except _rl.LockHeld as exc:
        return SkillResult(ok=False, errors=[str(exc)])
    value = _rl.status(state_dir, repo, forge, now=now)
    _emit_lock(value, params)
    return SkillResult(ok=True, value=value)


def unlock(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """``axi release unlock``: lift the release lock now and re-arm what it disarmed."""
    from datetime import UTC, datetime
    from pathlib import Path

    from .. import release_lock as _rl

    repo = _lock_repo(params)
    state_dir = Path(params.get("state_dir") or ctx.state_dir)
    forge = _lock_forge_for(params, repo)
    result = _rl.lift(
        state_dir,
        repo,
        forge=forge,
        now=datetime.now(UTC),
        why="unlocked by a person",
        sender=params.get("_sender"),
        recipients=_lock_recipients(params),
    )
    value = result.to_dict()
    value["line"] = (
        f"release lock lifted on {repo}; re-armed {len(result.rearmed)} pull request(s)"
        + (f"; not re-armed: {', '.join(f'#{n}' for n, _ in result.not_rearmed)}" if result.not_rearmed else "")
        if result.lock
        else f"no release lock on {repo}"
    )
    _emit_lock(value, params)
    return SkillResult(ok=True, value=value)


def lock_status(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """``axi release lock-status``: whether a release lock is held, by whom, and until when."""
    from datetime import UTC, datetime
    from pathlib import Path

    from .. import release_lock as _rl

    repo = _lock_repo(params)
    state_dir = Path(params.get("state_dir") or ctx.state_dir)
    value = _rl.status(state_dir, repo, _lock_forge_for(params, repo), now=datetime.now(UTC))
    _emit_lock(value, params)
    return SkillResult(ok=True, value=value)


def ledger(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """``axi release ledger``: the numbers from the lander's decision records. Reads only.

    On the MCP surface, so it writes nothing to stdout: the lines a person reads are
    ``value["text"]`` and the CLI prints them.
    """
    import os
    from datetime import UTC, datetime, timedelta
    from pathlib import Path

    from ..lander import decisions as _d

    repo = _lock_repo(params)
    state_dir = Path(params.get("state_dir") or ctx.state_dir)
    days = params.get("days")
    since = datetime.now(UTC) - timedelta(days=float(days)) if days else None
    # The database when one is configured (a node that ingests run artifacts), else the file.
    rows, source, note = None, "file", ""
    if params.get("_store") is not None or os.environ.get("AXIOM_DB_URL"):
        try:
            if params.get("_store") is not None:
                rows = params["_store"].records(repo)
            else:
                from .. import gold

                # Serving reads gold: the view over the ledger table, never the table itself.
                rows = gold.records(repos=[repo])
            source = "database"
        except Exception as exc:  # noqa: BLE001 - a read falls back and says so
            note = f"The database could not be read ({type(exc).__name__}); reading the file instead.\n"
    if rows is None:
        rows = _d.JsonlDecisionLedger(state_dir).records(repo)
    value = {**_d.summarize(rows, repo=repo, since=since), "source": source}
    where = "the database" if source == "database" else str(_d.ledger_path(state_dir))
    value["text"] = note + _d.render_numbers(value, where=where)
    return SkillResult(ok=True, value=value)


def _names(value: Any) -> list[str]:
    """A list, or a comma-separated string, as a list of non-empty strings."""
    if value is None:
        return []
    items = value if isinstance(value, (list, tuple)) else str(value).split(",")
    return [str(item).strip() for item in items if str(item).strip()]


def ledger_ingest(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """``axi release ledger-ingest``: append the decision records of new run artifacts to the database.

    One repository (``repo``), several (``repos``), or every repository of some owners
    (``owners``). Scheduled (``scheduled``), it reads which from this node's fleet file and
    does nothing when there is none, so the schedule is inert on a node nobody armed.
    It prints nothing: the lines a person reads are ``value["text"]`` and the CLI prints them.
    """
    from pathlib import Path

    from ..github_reads import GitHubReads
    from ..lander import decision_ingest as _i
    from ..lander.decision_db import DbDecisionLedger

    owners, repos = _names(params.get("owners")), _names(params.get("repos"))
    if params.get("scheduled"):
        fleet = _i.read_fleet(Path(params.get("state_dir") or ctx.state_dir))
        if fleet is None:
            line = "ledger ingest is not armed on this node (no fleet file); nothing read"
            return SkillResult(ok=True, value={"armed": False, "text": line}, actions_taken=[line])
        owners, repos = fleet["owners"], fleet["repos"]
    source = params.get("_source") or _i.GhArtifacts(GitHubReads(Path(params.get("state_dir") or ctx.state_dir)))
    if owners or repos:
        names, errors = _i.expand(source, owners=owners, repos=repos)
        if not names:
            return SkillResult(ok=False, errors=errors or ["no repository to read artifacts from"])
        try:
            value = _i.ingest_fleet(names, source, params.get("_store") or DbDecisionLedger(), now=params.get("_now"))
        except Exception as exc:  # noqa: BLE001 - the database being away is reported, not raised
            return SkillResult(ok=False, errors=[f"the decision ledger could not be written: {type(exc).__name__}: {exc}"])
        value["errors"] = errors + value["errors"]
        value["text"] = _i.render_fleet(value) + "".join(f"\n  could not read: {e}" for e in errors)
        # One repository that could not be read does not fail the run; every one failing does.
        ok = len(value["errors"]) < len(names) or not value["errors"]
        return SkillResult(ok=ok, errors=list(value["errors"]) if not ok else [], value=value)
    repo = _lock_repo(params)
    if "/" not in repo:
        return SkillResult(ok=False, errors=["no repository to read artifacts from: pass --repo owner/name"])
    try:
        value = _i.ingest(repo, source, params.get("_store") or DbDecisionLedger())
    except Exception as exc:  # noqa: BLE001 - the database being away is reported, not raised
        return SkillResult(ok=False, errors=[f"the decision ledger could not be written: {type(exc).__name__}: {exc}"])
    value["text"] = _i.render_ingest(value)
    return SkillResult(ok=not value["errors"], errors=list(value["errors"]), value=value)


def _since(params: dict[str, Any]):
    """The window's start from ``since`` ("14d", "36h", "90m" or a bare number of days)."""
    import re
    from datetime import UTC, datetime, timedelta

    from ..lander.ledger_report import DEFAULT_DAYS

    raw = str(params.get("since") or "").strip().lower()
    if not raw:
        return datetime.now(UTC) - timedelta(days=DEFAULT_DAYS)
    found = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([dhm]?)", raw)
    if not found:
        raise ValueError(f"since must look like 14d, 36h or 90m, not {raw!r}")
    unit = {"d": "days", "h": "hours", "m": "minutes", "": "days"}[found.group(2)]
    return datetime.now(UTC) - timedelta(**{unit: float(found.group(1))})


def ledger_report(params: dict[str, Any], ctx: SkillContext) -> SkillResult:  # noqa: ARG001
    """``axi release ledger-report``: the four numbers, per repository and across the fleet. Reads only.

    Reads the gold view ``gold.rivet_decisions`` (``release.gold``); ``_records`` hands
    records in for a test. Writes nothing to stdout: the CLI prints ``value["text"]``.
    """
    from datetime import UTC, datetime

    from ..lander import ledger_report as _r

    try:
        since = _since(params)
        slow = float(params.get("slow_minutes") or _r.DEFAULT_SLOW_MINUTES)
        cap = float(params["cap_usd"]) if params.get("cap_usd") not in (None, "") else _r.DEFAULT_CAP_USD
    except (TypeError, ValueError) as exc:
        return SkillResult(ok=False, errors=[str(exc)])
    wanted = _names(params.get("repo")) + _names(params.get("repos"))
    if params.get("_records") is not None:
        rows, where = list(params["_records"]), "the records given"
    else:
        try:
            from .. import gold

            rows, where = gold.records(repos=wanted or None, since=since), f"gold.{gold.VIEW}"
        except Exception as exc:  # noqa: BLE001 - say why there is no report, never a traceback
            return SkillResult(
                ok=False,
                errors=[
                    f"the ledger could not be read from gold ({type(exc).__name__}). The report reads "
                    "gold.rivet_decisions on a node whose ingest runs (release ledger-ingest); "
                    "'release ledger' reads this machine's own records."
                ],
            )
    if wanted:
        rows = [row for row in rows if row.repo in set(wanted)]
    value = _r.build(rows, until=datetime.now(UTC), since=since, repos=wanted, slow_minutes=slow, cap_usd=cap)
    value["source"] = where
    value["text"] = _r.render(value, where=where)
    return SkillResult(ok=True, value=value)


def ledger_arm(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """``axi release ledger-arm``: say which repositories this node's scheduled ingest reads.

    Writes this node's fleet file and nothing else. The hourly schedule (``release_ledger_ingest``,
    hosted) is registered by the node that runs PULSE and stays inert until this file exists;
    ``off`` removes it again. Arming one node never arms another.
    """
    from pathlib import Path

    from ..lander import decision_ingest as _i

    state_dir = Path(params.get("state_dir") or ctx.state_dir)
    path = _i.fleet_path(state_dir)
    if params.get("off"):
        existed = path.exists()
        if existed and not params.get("dry_run"):
            path.unlink()
        line = f"ledger ingest {'disarmed' if existed else 'was not armed'} on this node ({path})"
        return SkillResult(ok=True, value={"armed": False, "path": str(path), "text": line}, actions_taken=[line])
    owners, repos = _names(params.get("owners")), _names(params.get("repos"))
    if not owners and not repos:
        return SkillResult(ok=False, errors=["name what to read: --owners owner[,owner] and/or --repos owner/name[,...]"])
    bad = [repo for repo in repos if "/" not in repo]
    if bad:
        return SkillResult(ok=False, errors=[f"a repository is owner/name: {', '.join(bad)}"])
    if not params.get("dry_run"):
        _i.write_fleet(state_dir, owners=owners, repos=repos)
    named = ", ".join([*(f"every repository of {o}" for o in owners), *repos])
    line = (
        f"{'would arm' if params.get('dry_run') else 'armed'} the hourly ledger ingest on this node for {named} "
        f"({path}). It fires where this node's background service runs PULSE."
    )
    value = {"armed": not params.get("dry_run"), "owners": owners, "repos": repos, "path": str(path), "text": line}
    return SkillResult(ok=True, value=value, actions_taken=[line])


def ci_sweep(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Scheduled: cancel superseded runs, record the budget state landing obeys, alert on crossings."""
    from axiom.extensions.builtins.release.ci_health.skill import ci_sweep as _do

    return _do(params, ctx)


def push_advice(params: dict[str, Any], ctx: SkillContext) -> SkillResult:  # noqa: ARG001
    """``axi release push-advice``: push now, or wait, and why. Reads only."""
    from .. import push_advice as _p

    repo, branch = str(params.get("repo") or "").strip(), str(params.get("branch") or "").strip()
    if repo.count("/") != 1 or not branch:
        return SkillResult(ok=False, errors=["say which: repo as owner/name, and branch"])
    return SkillResult(ok=True, value=_p.push_advice(repo, branch, run=params.get("_gh") or _p.gh))


def runners(params: dict[str, Any], ctx: SkillContext) -> SkillResult:  # noqa: ARG001
    """``axi release runners``: how a repository's own machines are doing. Reads only."""
    from .. import runners as _r

    repo = str(params.get("repo") or "").strip()
    try:
        hours = int(params.get("hours") or 24)
    except (TypeError, ValueError):
        hours = 0
    if repo.count("/") != 1 or not 1 <= hours <= 168:
        line = "say which: repo as owner/name, and hours from 1 to 168"
        return SkillResult(ok=False, errors=[line], value={"text": line})
    try:
        return SkillResult(ok=True, value=_r.runners(repo, hours=hours, run=params.get("_gh") or _r.gh))
    except Exception as exc:  # noqa: BLE001 - GitHub being away is reported, not raised
        line = f"the machines could not be read: {exc}"
        return SkillResult(ok=False, errors=[line], value={"text": line})


def spend(params: dict[str, Any], ctx: SkillContext) -> SkillResult:  # noqa: ARG001
    """``axi release spend``: what CI costs, job by job, and its flaky tests. Reads only."""
    from .. import spend as _s

    repo = str(params.get("repo") or "").strip()
    try:
        hours = int(params.get("hours") or 6)
    except (TypeError, ValueError):
        hours = 0
    if repo.count("/") != 1 or not 1 <= hours <= 24:
        line = "say which: repo as owner/name, and hours from 1 to 24"
        return SkillResult(ok=False, errors=[line], value={"text": line})
    try:
        return SkillResult(ok=True, value=_s.spend(repo, hours=hours, run=params.get("_gh") or _s.gh))
    except Exception as exc:  # noqa: BLE001 - GitHub being away is reported, not raised
        line = f"the jobs could not be read: {exc}"
        return SkillResult(ok=False, errors=[line], value={"text": line})


def _dials(params: dict[str, Any], *, act: bool) -> SkillResult:
    from .. import dials as _d

    repo = str(params.get("repo") or "").strip()
    want = {name: str(params[name]).strip().lower() for name in _d.NAMES if params.get(name)}
    wrong = [f"{name} is low, normal or high, not {level}" for name, level in want.items() if level not in _d.LEVELS]
    if repo.count("/") != 1:
        wrong.append("say which repo, as owner/name")
    if act and not want:
        wrong.append("say which dial to change: velocity, quality or cost")
    if wrong:
        return SkillResult(ok=False, errors=wrong, value={"text": "\n".join(wrong)})
    run = params.get("_gh") or _d.gh
    try:
        value = _d.dials(repo, want, run=run)
        if act and value.get("changed"):
            value["pull_request"] = _d.propose(value, run)
            value["text"] = f"Asked for in {value['pull_request']}. It works when that lands."
    except Exception as exc:  # noqa: BLE001 - GitHub being away is reported, not raised
        line = f"the dials could not be {'changed' if act else 'read'}: {exc}"
        return SkillResult(ok=False, errors=[line], value={"text": line})
    value.pop("new_text", None)
    return SkillResult(ok=True, value=value, actions_taken=[value["text"]] if value.get("pull_request") else [])


def dials(params: dict[str, Any], ctx: SkillContext) -> SkillResult:  # noqa: ARG001
    """``axi release dials``: velocity, quality and cost, and what they do. Reads only."""
    return _dials(params, act=False)


def dials_set(params: dict[str, Any], ctx: SkillContext) -> SkillResult:  # noqa: ARG001
    """``axi release dials --act``: ask for a change in a pull request."""
    return _dials(params, act=True)


def repo_align(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """``axi release repo-align``: new repositories, and agent instructions that fell behind.

    Reads only, unless ``act`` (or the schedule) lets it keep its issue and open the pull
    requests this node's settings file allows. Without that file it does nothing.
    """
    from pathlib import Path

    from .. import repo_align as _r

    state_dir = Path(params.get("state_dir") or ctx.state_dir)
    try:
        settings = _r.read_settings(state_dir)
    except (OSError, ValueError, TypeError) as exc:
        return SkillResult(ok=False, errors=[f"repo-align settings: {exc}"], value={"text": str(exc)})
    if settings is None:
        line = f"repo-align is not armed on this node (no {_r.settings_path(state_dir)}); nothing read"
        return SkillResult(ok=True, value={"armed": False, "text": line}, actions_taken=[line])
    write = bool(params.get("scheduled") or params.get("act"))
    try:
        value = _r.survey(settings, state_dir, run=params.get("_gh") or _r.gh, write=write)
    except Exception as exc:  # noqa: BLE001 - GitHub being away is reported, not raised
        line = f"the repositories could not be read: {type(exc).__name__}: {exc}"
        return SkillResult(ok=False, errors=[line], value={"text": line})
    done = [f"read {value['read']} repositories", *(f"proposed {url}" for url in value["proposed"].values())]
    done += [f"{name}: set {change}" for name, made in value["settings_changed"].items() for change in made]
    return SkillResult(ok=True, value=value, actions_taken=done)


def github_settings(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """``axi release github-settings``: the GitHub settings RIVET needs. Prints the plan without ``act``.

    Reads the repositories named, or every one where RIVET lands that this node's repo-align
    settings cover. Branch protection, rulesets and reviews are reported and never changed.
    """
    from pathlib import Path

    from .. import github_settings as _g
    from .. import repo_align as _r

    state_dir = Path(params.get("state_dir") or ctx.state_dir)
    run = params.get("_gh") or _r.gh
    names, keep = _names(params.get("repo")), ()
    if any(name.count("/") != 1 for name in names):
        return SkillResult(ok=False, errors=["say which repo, as owner/name"], value={"text": "say which repo, as owner/name"})
    try:
        if not names:
            settings = _r.read_settings(state_dir)
            if settings is None:
                line = f"say which: --repo owner/name (this node has no {_r.settings_path(state_dir)})"
                return SkillResult(ok=False, errors=[line], value={"text": line})
            names, keep = _r.landing(settings, run), settings.propose_skip
        value = _g.align(names, state_dir, run=run, act=bool(params.get("act")), keep=keep)
    except Exception as exc:  # noqa: BLE001 - GitHub being away is reported, not raised
        line = f"the repositories could not be read: {type(exc).__name__}: {exc}"
        return SkillResult(ok=False, errors=[line], value={"text": line})
    done = [f"{name}: set {c['setting']} from {c['old']} to {c['new']}"
            for name, repo in value["repos"].items() for c in repo["changed"]]
    return SkillResult(ok=not value["errors"], value=value, errors=value["errors"], actions_taken=done)


def ship(params: dict[str, Any], ctx: SkillContext) -> SkillResult:  # noqa: ARG001
    """``axi release ship``: start a release on its owner's word, or carry the one on its way (#2937)."""
    from pathlib import Path

    from .. import ship as _s

    repo = str(params.get("repo") or "")
    try:
        if repo.count("/") != 1:
            raise _s.Refused("say which repo, as owner/name")
        settings = _s.read_settings(Path(params.get("config") or ".axiom/release-lander.toml"))
        run = _s.Ship(repo, settings, act=bool(params.get("act")), run=params.get("_gh") or _s.gh)
        if params.get("comment"):
            value = _s.from_comment(run, int(params["comment"]))
        elif params.get("part"):
            notes = Path(params["notes"]).read_text(encoding="utf-8") if params.get("notes") else ""
            value = run.start(str(params["part"]), notes)
        else:
            value = run.carry()
    except Exception as exc:  # noqa: BLE001 - a refusal and GitHub being away are both reported
        line = str(exc) if isinstance(exc, _s.Refused) else f"{type(exc).__name__}: {exc}"
        return SkillResult(ok=False, errors=[line], value={"text": line})
    return SkillResult(ok=value["step"] != "stuck", value=value, actions_taken=[value["text"]] if value.get("did") else [])


def ci_lint(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Warn on workflow shapes that waste Actions minutes. Never blocks."""
    from axiom.extensions.builtins.release.ci_health.skill import ci_lint as _do

    return _do(params, ctx)


def ci_main_watch(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Forge-side watch: read the default branch and keep its one incident."""
    from axiom.extensions.builtins.release.ci_health.skill import ci_main_watch as _do

    return _do(params, ctx)


def ci_digest(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Weekly CI-health digest through HERALD."""
    from axiom.extensions.builtins.release.ci_health.skill import ci_digest as _do

    return _do(params, ctx)


def guards(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """The cheap guards for a pushed range, and its tier (LOOP-S2, LOOP-S3)."""
    from axiom.extensions.builtins.release.loop_skill import guards as _do

    return _do(params, ctx)


def auto_revert(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Judge one main commit; revert it and ask its author only when turned on (LOOP-S4)."""
    from axiom.extensions.builtins.release.loop_skill import auto_revert as _do

    return _do(params, ctx)


def probe_main(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Run the failing tests of an auto-revert plan on the candidate landings."""
    from axiom.extensions.builtins.release.loop_skill import probe_main as _do

    return _do(params, ctx)


def repo_lineage(params: dict[str, Any], ctx: SkillContext) -> SkillResult:  # noqa: ARG001
    """Classify repositories as origin, mirror, fork, archived or unverified, from evidence only.

    ``repos`` is a list of ``owner/name`` strings or forge objects the caller
    already read; ``declared`` the deployment's declared origin/mirror pairs
    (they always win). ``_history`` is an in-process ``(host, repo) -> [sha, ...]``
    reader for shared-commit evidence; over MCP there is none and the answer
    rests on metadata alone. Reads nothing itself.
    """
    from ..repo_lineage import classify

    repos = params.get("repos")
    if not isinstance(repos, list):
        return SkillResult(
            ok=False, errors=["repos must be a list of owner/name strings or repository objects"]
        )
    declared = params.get("declared") or []
    if not isinstance(declared, list):
        return SkillResult(ok=False, errors=["declared must be a list of {origin, mirror} pairs"])
    try:
        max_reads = int(params.get("max_history_reads") or 30)
    except (TypeError, ValueError):
        return SkillResult(ok=False, errors=["max_history_reads must be an integer"])
    history = params.get("_history")
    return SkillResult(
        ok=True,
        value=classify(
            repos,
            declared=declared,
            history=history if callable(history) else None,
            default_host=str(params.get("default_host") or "github.com"),
            max_history_reads=max_reads,
        ),
    )


_SKILLS = {
    "cut": cut,
    "changelog": changelog,
    "status": status,
    "mode": mode,
    "check": check,
    "plan": plan,
    "sync": sync,
    "watch": watch,
    "unwatch": unwatch,
    "pause": pause,
    "resume": resume,
    "heartbeat": heartbeat,
    "list": list_,
    "close": close,
    "cross_repo_pr_watch": cross_repo_pr_watch,
    "ci_repair": ci_repair,
    "review": review,
    "land": land,
    "land_act": land_act,
    "ci_health": ci_health,
    "ci_head": ci_head,
    "lock": lock,
    "unlock": unlock,
    "lock_status": lock_status,
    "ledger": ledger,
    "ledger_ingest": ledger_ingest,
    "ledger_report": ledger_report,
    "ledger_arm": ledger_arm,
    "repo_align": repo_align,
    "github_settings": github_settings,
    "ship": ship,
    "push_advice": push_advice,
    "runners": runners,
    "spend": spend,
    "dials": dials,
    "dials_set": dials_set,
    "ci_sweep": ci_sweep,
    "ci_lint": ci_lint,
    "ci_main_watch": ci_main_watch,
    "ci_digest": ci_digest,
    "guards": guards,
    "auto_revert": auto_revert,
    "probe_main": probe_main,
    "repo_lineage": repo_lineage,
}


# Read-only verbs safe to project onto agent + MCP (ADR-072 §4.9.4); the write
# verbs (cut/mode/sync/watch/pause/resume/close/...) stay CLI-only for now.
# ci_repair and review are reads: they name the repair and the reviewer.
# The harness runs the commands. They do not push.
# ci_health and ci_lint read the forge and the workflow files; they cancel
# nothing and send nothing. ci_sweep and ci_digest act, so they stay off.
_MCP_READS = frozenset(
    {
        "status",
        "check",
        "plan",
        "list",
        "ci_repair",
        "review",
        "land",
        "ci_health",
        "ci_head",
        "ci_lint",
        "push_advice",
        "runners",
        "spend",
        "dials",
        "lock_status",
        "ledger",
        "ledger_report",
    }
)


# The scheduled CI writes. A cancelled run can be re-run, an alert is a message
# and a merge can be reverted, so all are reversible. CLI and schedule only.
_CI_WRITES = {
    "land_act": (
        "Land a green, unprotected, non-draft pull request with no pending human "
        "review and no changes-requested review. A protected path is held. With "
        "drift_repair allowed, a check red from base drift is repaired once under "
        "CI's toolchain on the blocked branch; other blocked pull requests wait, "
        "then take the base and re-run."
    ),
    "ci_sweep": (
        "Hourly CI-health check: cancel superseded runs (never release, tag or "
        "the newest), record the budget state landing obeys, and alert on a crossing."
    ),
    "ci_digest": "Weekly CI-health digest through notifications.",
    # Append-only and repeatable: a record already stored is not stored again.
    "ledger_ingest": (
        "Append the decision records that lander and auto-revert workflow runs uploaded "
        "as artifacts to the decision ledger in the database: new artifacts only, a "
        "record already stored is never stored twice, a repeated hold is one record."
    ),
    # Writes one file on this node; ``off`` removes it.
    "ledger_arm": (
        "Name the repositories this node's hourly decision-ledger ingest reads (owners and/or "
        "owner/name). Writes this node's fleet file only; off removes it."
    ),
    # Only with act or the schedule, and only on a node with a settings file.
    "repo_align": (
        "Find new repositories and those whose AGENTS.md or RIVET setup fell behind. Reads only; "
        "with act it keeps one issue, opens the pull requests this node's settings allow, and sets "
        "the GitHub settings RIVET needs."
    ),
    # A pull request on the repository's own config. Nothing changes until that lands.
    "dials_set": (
        "Open a pull request that changes a repository's velocity, quality or cost dial. It "
        "changes those words in .axiom/release-lander.toml and nothing else, and works when it lands."
    ),
    # The repository's own merge settings, logged with the old value. Never protection or rulesets.
    "github_settings": (
        "Set a repository's GitHub merge settings to what RIVET needs, and report what a person has "
        "to decide. Prints the plan; with act it changes the safe settings and logs old and new. "
        "Never changes branch protection, rulesets, reviews or permissions."
    ),
    # Publishes to PyPI, but only on an approver's command and only an exact version change.
    "ship": (
        "Start a release, or carry the one on its way: land the version pull request, tag it, "
        "wait for PyPI, run what follows. Without act it only says what it would do."
    ),
    "ci_main_watch": (
        "Read the default branch from outside the local watch and keep its one "
        "incident. Writes only with act. Never merges, re-runs or cancels."
    ),
    # The loop, phase 3 (ADR-257 D6). A revert is an ordinary commit that a later
    # commit can undo, a re-run can be repeated and an ask is a message.
    "auto_revert": (
        "Judge one default-branch commit whose required check failed: re-run a known "
        "flake once, find the landing that broke it by running the failing tests, and "
        "revert it; past the time limit restore the last green state. Only with act and "
        "AXIOM_AUTO_REVERT=1; never a release or an applied migration, never during the "
        "release lock, at most main_restore.max_reverts times per incident."
    ),
    "probe_main": (
        "Run the failing tests of an auto_revert plan on the last green head, on the "
        "candidate landings and with the culprits reverted, in scratch worktrees. Runs "
        "the repository's tests; pushes nothing and writes to no forge."
    ),
    # The release lock (#1782). Both are reversible: a lock lifts, a lift can be
    # taken again, and auto-merge is re-armed at the head each pull request had.
    "lock": (
        "Take the release lock: landing pauses until unlock, the tag, or the "
        "timeout. Disarms auto-merge on armed pull requests with a comment, marks "
        "the repository, and tells the roster."
    ),
    "unlock": (
        "Lift the release lock now: re-arm the pull requests it disarmed, comment, "
        "clear the repository marker, and tell the roster."
    ),
}


#: RIVET hands to KEEL around a deploy (ADR-230): never deploy onto a node whose checks fail or
#: that has drifted from what it was tested as; afterwards, confirm what actually runs.
_KEEL_HANDOFFS = {
    "check": (
        "Pre-release checks for this repository: what a release would include and whether it is ready.",
        (
            NextStep(
                "node.doctor",
                "ok",
                "before the release lands on a node: never deploy onto a node whose checks fail",
            ),
            NextStep(
                "node.drift",
                "ok",
                "a drifted node receives the release differently from the one it was tested on",
            ),
        ),
    ),
    "status": (
        "Where the release stands: version, tags, what was published.",
        (
            NextStep(
                "node.inventory", "ok", "after a deploy, confirm what actually runs on the node"
            ),
        ),
    ),
}


#: Pure reads other agents compose over the registry (ADR-161): no CLI verb, no audit entry.
_COMPOSED_READS = {
    "repo_lineage": SkillSpec(
        name=f"{_NAMESPACE}.repo_lineage",
        fn=repo_lineage,
        description=(
            "Classify repositories as origin, mirror, fork, archived or unverified from "
            "forge metadata, declared pairs and shared-commit evidence. Never guesses."
        ),
        inputs={
            "repos": "list",
            "declared": "list",
            "default_host": "str",
            "max_history_reads": "int",
        },
        idempotent=True,
        side_effects=False,
        surfaces=("mcp", "agent_tool"),
        risk="read",
        requires=(),
    ),
}


def bind(registry: SkillRegistry) -> None:
    for verb, fn in _SKILLS.items():
        name = f"{_NAMESPACE}.{verb}"
        if registry.has(name):
            continue
        if verb in _COMPOSED_READS:
            registry.register_skill(_COMPOSED_READS[verb], mutating=False)
        elif verb in _MCP_READS:
            inputs = {
                "ci_repair": {
                    "log": "str",
                    "check": "str",
                    "attempts": "str",
                    **{fact: "str" for fact in _CI_REPAIR_FACTS},
                },
                "review": {"author_model": "str", "models": "str", "pull": "str"},
                "land": {
                    "repo": "str",
                    "window_hours": "str",
                    "config": "str",
                    "format": "str",
                    "suite_minutes": "str",
                    "propose": "str",
                },
                "ci_health": {"repo": "str", "config": "str", "format": "str"},
                "ci_head": {
                    "repo": "str",
                    "sha": "str",
                    "branch": "str",
                    "config": "str",
                    "format": "str",
                },
                "ci_lint": {"repo": "str", "path": "str", "config": "str", "format": "str"},
                "push_advice": {"repo": "str", "branch": "str"},
                "runners": {"repo": "str", "hours": "int"},
                "spend": {"repo": "str", "hours": "int"},
                "dials": {"repo": "str", "velocity": "str", "quality": "str", "cost": "str"},
                "list": {"resource": "str"},
                "lock_status": {"repo": "str", "config": "str", "format": "str"},
                "ledger": {"repo": "str", "days": "int", "format": "str"},
                "ledger_report": {
                    "repo": "str",
                    "repos": "str",
                    "since": "str",
                    "slow_minutes": "str",
                    "cap_usd": "str",
                    "format": "str",
                },
            }.get(verb, {})
            extra = {}
            if verb in {"ci_repair", "review", "land", "ci_health", "ci_head", "ci_lint", "push_advice", "runners", "spend", "dials", "lock_status", "ledger", "ledger_report"}:
                extra = {"risk": "read", "requires": ()}
            registry.register_skill(
                SkillSpec(
                    name=name,
                    fn=fn,
                    description={
                        "ci_repair": (
                            "Name the mechanical repair for a CI failure and how to "
                            "resubmit it. Does not push. A harness runs the commands. "
                            "Given facts (PR files, base result, workflow, diff stats, "
                            "verify result) it also says whether the PR or base drift "
                            "caused it, pins CI's toolchain, and decides push or escalate."
                        ),
                        "review": (
                            "Pick a model to review a change. It is never the model "
                            "that wrote the change."
                        ),
                        "land": (
                            "Report proposed batches, superseded pull requests, "
                            "what is ready to land, and what needs a person, "
                            "with estimated minutes saved. Propose does not merge."
                        ),
                        "ci_health": (
                            "CI spend and waste: month-to-date Actions minutes and cost, "
                            "run-rate projection, percent of budget, minutes by repo, "
                            "workflow, event and job, and waste signals (update-branch "
                            "re-runs, superseded runs, selection fallbacks, flakes, "
                            "chronic red, duplicate main runs). Reads only."
                        ),
                        "ci_head": (
                            "The CI verdict for one head of a branch, from that head's "
                            "own run and never from the last completed run: success, "
                            "failure (with the failing checks), pending, or superseded "
                            "(no run of its own; the newest completed head is named). "
                            "Default: the default branch's current head. Reads only."
                        ),
                        "ci_lint": (
                            "Warn on workflow shapes that waste CI minutes: no PR "
                            "concurrency cancel, long jobs with no fast stage, no "
                            "docs-only filter, daily matrices, strict protection "
                            "without a merge queue. Never blocks."
                        ),
                        "push_advice": (
                            "Call before every git push and before opening or updating a pull "
                            "request. Says push or wait, why, and what to run first, from what is "
                            "true now: this branch's pull request and checks, a batch being tested, "
                            "a broken default branch and the CI budget. repo is owner/name; branch "
                            "is the branch you would push. Reads only; it cannot stop a push."
                        ),
                        "runners": (
                            "How a repository's own CI machines (self-hosted runners) are doing: working "
                            "or down, jobs running and waiting, how long a job waits for a machine, "
                            "failures, jobs that lost their machine, and what they cost beside GitHub's. "
                            "Use it when CI is slow to start, or to report on the machines. repo is "
                            "owner/name; hours is how far back, 24 by default. Money is an estimate. "
                            "Reads only."
                        ),
                        "spend": (
                            "What a repository's CI costs, job by job: GitHub's charges by job name with "
                            "the pace per day and month, our own machines beside them, jobs that hold a "
                            "paid machine only to wait, and tests that failed and then passed alone. Use it "
                            "when the CI bill is high, or to find flaky tests. repo is owner/name; hours is "
                            "how far back, 6 by default, at most 24. List prices, not the bill. Reads only."
                        ),
                        "dials": (
                            "How a repository balances velocity, quality and cost: the level of each "
                            "dial (low, normal, high), what RIVET does because of them, and this "
                            "month's CI spend. With velocity, quality or cost given, what that change "
                            "would do. repo is owner/name. Reads only; the change itself is a "
                            "person's command."
                        ),
                        "status": (
                            "This machine's view of CI: RIVET's mode, the last build it saw on each "
                            "watched repository, and any release lock held here. For one branch or "
                            "commit use ci_head."
                        ),
                        "check": (
                            "Run the prevention checks RIVET learned from past CI failures, in the "
                            "server's working directory, and report which found something. For "
                            "whether to push, use push_advice."
                        ),
                        "list": (
                            "List what RIVET keeps on this machine. resource is one of patterns "
                            "(CI failures it has learned), watched or paused (repositories)."
                        ),
                        "plan": (
                            "List the planned release milestones: version, target date and status. "
                            "Not about pull requests; for those use land."
                        ),
                        "lock_status": (
                            "Whether a release lock is held on a repository, by whom, "
                            "why, until when, and which pull requests it disarmed. "
                            "Reads the local state file and the repo marker."
                        ),
                        "ledger": (
                            "The lander's decision records for a repository as numbers: "
                            "time from ready to main (median and p90), pull requests held "
                            "by reason, fixes, re-runs and the revert rate. Reads the "
                            "database when one is configured, else the local records, "
                            "and says which; changes nothing."
                        ),
                        "ledger_report": (
                            "RIVET's four numbers per repository and across the fleet, from the "
                            "gold decision ledger: time from ready to main (p50, p90; by RIVET and "
                            "by hand), holds by reason with time held and how many were green, "
                            "fixer success and spend against the cap, revert rate, landing stops, "
                            "and each slow landing with why it waited. 'No data' where a number has "
                            "none. Reads only."
                        ),
                    }.get(verb, ""),
                    inputs=inputs,
                    idempotent=True,
                    side_effects=False,
                    surfaces=("cli", "mcp", "agent_tool"),
                    **extra,
                )
            )
        elif verb in _CI_WRITES:
            registry.register_skill(
                SkillSpec(
                    name=name,
                    fn=fn,
                    description=_CI_WRITES[verb],
                    inputs={
                        "ci_main_watch": {
                            "repo": "str",
                            "config": "str",
                            "format": "str",
                            "act": "bool",
                            "stale_incidents": "str",
                        },
                        "land_act": {
                            "repo": "str",
                            "window_hours": "str",
                            "config": "str",
                            "format": "str",
                            "suite_minutes": "str",
                        },
                        "lock": {
                            "repo": "str",
                            "reason": "str",
                            "minutes": "int",
                            "config": "str",
                            "format": "str",
                        },
                        "unlock": {"repo": "str", "config": "str", "format": "str"},
                        "ledger_ingest": {
                            "repo": "str",
                            "repos": "str",
                            "owners": "str",
                            "scheduled": "bool",
                            "format": "str",
                        },
                        "repo_align": {"act": "bool", "format": "str"},
                        "dials_set": {"repo": "str", "velocity": "str", "quality": "str", "cost": "str", "format": "str"},
                        "github_settings": {"repo": "str", "act": "bool", "format": "str"},
                        "ship": {
                            "repo": "str",
                            "part": "str",
                            "notes": "str",
                            "comment": "int",
                            "config": "str",
                            "act": "bool",
                            "format": "str",
                        },
                        "ledger_arm": {
                            "owners": "str",
                            "repos": "str",
                            "off": "bool",
                            "dry_run": "bool",
                            "format": "str",
                        },
                        "auto_revert": {
                            "repo": "str",
                            "sha": "str",
                            "config": "str",
                            "format": "str",
                            "act": "bool",
                            "plan_out": "str",
                            "findings": "str",
                        },
                        "probe_main": {"plan": "str", "out": "str"},
                    }.get(
                        verb, {"repo": "str", "config": "str", "format": "str", "dry_run": "bool"}
                    ),
                    idempotent=False,
                    side_effects=True,
                    surfaces=("cli",),
                    risk="reversible-write",
                    requires=(),
                )
            )
        elif verb == "guards":
            registry.register_skill(
                SkillSpec(
                    name=name,
                    fn=fn,
                    description=(
                        "Run the cheap guards (root directories, public surface, naming, ADR "
                        "numbers, credentials in the pushed lines) on a pushed range and report "
                        "its tier from the tier map. The pre-push hook and the server run this."
                    ),
                    inputs={"base": "str", "head": "str", "root": "str", "only": "str", "format": "str"},
                    idempotent=True,
                    side_effects=False,
                    surfaces=("cli",),
                    risk="read",
                    requires=(),
                )
            )
        elif verb in _KEEL_HANDOFFS:
            registry.register_skill(
                SkillSpec(
                    name=name,
                    fn=fn,
                    description=_KEEL_HANDOFFS[verb][0],
                    surfaces=("cli",),
                    next_steps=_KEEL_HANDOFFS[verb][1],
                )
            )
        else:
            registry.register(name, fn)


def bind_default() -> SkillRegistry:
    reg = default_registry()
    bind(reg)
    return reg


def verbs() -> list[str]:
    return list(_SKILLS)


__all__ = ["bind", "bind_default", "verbs"]
