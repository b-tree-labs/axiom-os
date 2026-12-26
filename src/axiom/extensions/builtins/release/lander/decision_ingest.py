# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Bring the decision records of workflow runs into the database store (#2390).

Every deciding workflow run uploads its records as an artifact named
``decisions.ARTIFACT_NAME``. ``ingest`` lists those artifacts for one repository, takes the
ones newer than the last it ingested, oldest first, and appends their records.

It can be repeated. A record already stored is not stored again, and a hold that only
repeats the pull request's record before it (same reason, same head) is left out, as it is
when the lander itself remembers: a workflow runner remembers nothing, so every run writes
every hold again. The comparison is against the newest stored record at or before the hold's
own time, so ingesting an old artifact a second time decides the same way.

A download that fails stops the ingest there; what was read before it is kept, and the next
ingest starts from the artifact that failed.

A landing a person makes by hand leaves no artifact, so ingest also reads the pull requests
merged in the last few days and records each one a person merged (not a bot, and not one
RIVET already recorded landing) as a ``land`` with reason ``by-person``, the merger as its
actor and its ready time from the lander's own records when it has one. Its id comes from the
merge itself, so reading the same merge again adds nothing.

``ingest_fleet`` runs that for many repositories: named ones, and every repository of the
named owners. The scheduled run reads which from this node's fleet file (``fleet_path``),
written by ``release ledger-arm``; with no file it does nothing, so the schedule is inert on a
node nobody armed.
"""

from __future__ import annotations

import hashlib
import io
import json
import tomllib
import zipfile
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from axiom.extensions.builtins.release.github_reads import ReadFailed
from axiom.extensions.builtins.release.lander.decision_db import record_key
from axiom.extensions.builtins.release.lander.decisions import (
    ARTIFACT_NAME,
    BY_PERSON,
    DecisionRecord,
    same_hold,
)

_PAGE = 100

#: How far back each ingest reads merged pull requests. Repeating a merge adds nothing.
MERGE_LOOKBACK_DAYS = 8

_MERGED_QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: MERGED, last: 100, orderBy: {field: UPDATED_AT, direction: ASC}) {
      nodes {
        number mergedAt createdAt isDraft headRefOid baseRefName
        author { login }
        mergedBy { __typename login }
        timelineItems(itemTypes: [READY_FOR_REVIEW_EVENT], last: 1) {
          nodes { ... on ReadyForReviewEvent { createdAt } }
        }
      }
    }
  }
}
"""


class ArtifactUnavailable(RuntimeError):
    """The forge could not list or hand over an artifact."""


class ArtifactSource(Protocol):
    def list_artifacts(self, repo: str, name: str, *, newer_than: int = 0) -> list[dict]: ...

    def download(self, repo: str, artifact_id: int) -> bytes: ...


class GhArtifacts:
    """Run artifacts through ``gh api``: the new pages of the list, one download per artifact.

    ``runner`` takes ``gh api`` arguments; the ingest hands in ``GitHubReads``.
    """

    def __init__(self, runner: Callable[[list[str]], bytes]) -> None:
        self._runner = runner

    def _run(self, args: list[str]) -> bytes:
        try:
            return self._runner(args)
        except ReadFailed as exc:
            raise ArtifactUnavailable(str(exc)) from exc

    def list_artifacts(self, repo: str, name: str, *, newer_than: int = 0) -> list[dict]:
        """GitHub lists the newest first, so the pages stop at the first with nothing newer."""
        found: list[dict] = []
        page = 1
        while True:
            raw = self._run([f"repos/{repo}/actions/artifacts?name={name}&per_page={_PAGE}&page={page}"])
            try:
                rows = json.loads(raw.decode("utf-8", "replace"))["artifacts"]
            except (ValueError, KeyError, TypeError) as exc:
                raise ArtifactUnavailable(f"artifacts of {repo}: unreadable answer") from exc
            rows = [row for row in rows or () if isinstance(row, dict) and row.get("id")]
            for row in rows:
                run = row.get("workflow_run") if isinstance(row.get("workflow_run"), dict) else {}
                found.append(
                    {"id": int(row["id"]), "run_id": int(run.get("id") or 0), "expired": bool(row.get("expired"))}
                )
            if len(rows) < _PAGE or max(int(row["id"]) for row in rows) <= newer_than:
                return found
            page += 1

    def download(self, repo: str, artifact_id: int) -> bytes:
        return self._run([f"repos/{repo}/actions/artifacts/{int(artifact_id)}/zip"])

    def merged_pulls(self, repo: str) -> list[dict]:
        """The repository's most recently merged pull requests, with who merged each."""
        owner, _, name = repo.partition("/")
        raw = self._run(["graphql", "-f", f"query={_MERGED_QUERY}", "-F", f"owner={owner}", "-F", f"name={name}"])
        try:
            nodes = json.loads(raw.decode("utf-8", "replace"))["data"]["repository"]["pullRequests"]["nodes"]
        except (ValueError, KeyError, TypeError) as exc:
            raise ArtifactUnavailable(f"merged pull requests of {repo}: unreadable answer") from exc
        found = []
        for node in nodes or ():
            if not isinstance(node, dict) or not node.get("mergedAt"):
                continue
            merger = node.get("mergedBy") if isinstance(node.get("mergedBy"), dict) else {}
            ready = [item for item in ((node.get("timelineItems") or {}).get("nodes") or ()) if isinstance(item, dict)]
            found.append(
                {
                    "number": int(node.get("number") or 0),
                    "merged_at": node["mergedAt"],
                    "created_at": node.get("createdAt"),
                    "ready_at": ready[-1].get("createdAt") if ready else None,
                    "head_sha": node.get("headRefOid") or "",
                    "base_ref": node.get("baseRefName") or "",
                    "author": ((node.get("author") or {}).get("login") or ""),
                    "merged_by": merger.get("login") or "",
                    "merged_by_bot": merger.get("__typename") == "Bot",
                }
            )
        return found

    def repos_of(self, owner: str) -> list[str]:
        """``owner/name`` of every repository the token can see under ``owner``, archived ones left out."""
        # Several pages in one call, so not a kept answer; the fleet names its repositories instead.
        query = ["--paginate", "--jq", ".[] | select(.archived | not) | .full_name"]
        try:
            # An organization's own listing includes its private repositories; a user's does not exist there.
            raw = self._run([*query, f"orgs/{owner}/repos?per_page=100"])
        except ArtifactUnavailable:
            raw = self._run([*query, f"users/{owner}/repos?per_page=100"])
        return [line.strip() for line in raw.decode("utf-8", "replace").splitlines() if "/" in line]


def read_archive(blob: bytes, repo: str) -> tuple[list[DecisionRecord], int]:
    """The records for ``repo`` in one artifact archive, and how many lines were left out."""
    records: list[DecisionRecord] = []
    skipped = 0
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        for member in archive.namelist():
            if not member.endswith(".jsonl"):
                continue
            for line in archive.read(member).decode("utf-8", "replace").splitlines():
                if not line.strip():
                    continue
                try:
                    record = DecisionRecord.from_dict(json.loads(line))
                except (ValueError, TypeError):
                    skipped += 1
                    continue
                if record.repo != repo:
                    skipped += 1
                    continue
                records.append(record)
    return records, skipped


def ingest(
    repo: str,
    source: ArtifactSource,
    store: Any,
    *,
    since_artifact_id: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Append the records of the artifacts newer than the last one ingested for ``repo``.

    ``store`` is the database store (``append``, ``records``, ``cursor``, ``advance_cursor``).
    ``since_artifact_id`` reads again from an earlier artifact; nothing is added twice.
    """
    last_artifact, last_run = store.cursor(repo)
    floor = last_artifact if since_artifact_id is None else int(since_artifact_id)
    result: dict[str, Any] = {
        "repo": repo,
        "artifacts": 0,
        "expired": 0,
        "added": 0,
        "already_stored": 0,
        "unchanged_holds": 0,
        "by_person": 0,
        "skipped": 0,
        "errors": [],
        "last_artifact_id": last_artifact,
        "last_run_id": last_run,
    }
    try:
        listed = source.list_artifacts(repo, ARTIFACT_NAME, newer_than=floor)
    except ArtifactUnavailable as exc:
        result["errors"].append(str(exc))
        return result
    fresh = sorted((row for row in listed if int(row.get("id") or 0) > floor), key=lambda row: int(row["id"]))
    if fresh:
        _ingest_artifacts(repo, source, store, fresh, result)
    if callable(getattr(source, "merged_pulls", None)) and not result["errors"]:
        _record_hand_merges(repo, source, store, result, now=now or datetime.now(UTC))
    return result


def _ingest_artifacts(repo: str, source: ArtifactSource, store: Any, fresh: list[dict], result: dict[str, Any]) -> None:

    stored = store.records(repo)
    known = {record_key(record) for record in stored}
    history: dict[tuple[str, int], list[DecisionRecord]] = {}
    for record in stored:
        history.setdefault(record.key, []).append(record)

    for row in fresh:
        artifact_id, run_id = int(row["id"]), int(row.get("run_id") or 0)
        if row.get("expired"):
            result["expired"] += 1
        else:
            try:
                records, skipped = read_archive(source.download(repo, artifact_id), repo)
            except (ArtifactUnavailable, zipfile.BadZipFile, OSError) as exc:
                result["errors"].append(f"artifact {artifact_id}: {exc}")
                break
            result["skipped"] += skipped
            new: list[DecisionRecord] = []
            for record in sorted(records, key=lambda item: item.decided_at):
                key = record_key(record)
                if key in known:
                    result["already_stored"] += 1
                    continue
                earlier = [item for item in history.get(record.key, ()) if item.decided_at <= record.decided_at]
                before = max(earlier, key=lambda item: item.decided_at) if earlier else None
                if same_hold(before, record):
                    result["unchanged_holds"] += 1
                    continue
                known.add(key)
                history.setdefault(record.key, []).append(record)
                new.append(record)
            result["added"] += int(store.append(new) or 0)
        result["artifacts"] += 1
        store.advance_cursor(repo, artifact_id, run_id)
        if artifact_id > result["last_artifact_id"]:
            result["last_artifact_id"], result["last_run_id"] = artifact_id, run_id


def merge_record(repo: str, merged: dict, *, ready_at: str | None = None) -> DecisionRecord:
    """The ``land`` record of a merge a person made, keyed on the merge so it is written once."""
    said = f"{repo}#{merged['number']}@{merged['merged_at']}"
    opened = merged.get("created_at")
    ready = ready_at or merged.get("ready_at") or opened
    source = "the lander's records" if ready_at else ("its ready event" if merged.get("ready_at") else "its opening")
    return DecisionRecord(
        repo=repo,
        pr=int(merged["number"]),
        head_sha=str(merged.get("head_sha") or ""),
        decision="land",
        reason_code=BY_PERSON,
        decided_at=_iso(merged["merged_at"]),
        ready_at=_iso(ready) if ready else None,
        opened_at=_iso(opened) if opened else None,
        reason=f"merged by hand by {merged.get('merged_by') or 'a person'}; ready time from {source}",
        status="merged",
        base_ref=str(merged.get("base_ref") or ""),
        author=str(merged.get("author") or ""),
        land_method="person",
        actor=str(merged.get("merged_by") or "person"),
        id="m" + hashlib.sha1(said.encode("utf-8"), usedforsecurity=False).hexdigest()[:39],
    )


def _iso(value: str) -> str:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


def _record_hand_merges(repo: str, source: Any, store: Any, result: dict[str, Any], *, now: datetime) -> None:
    """Append a ``land`` for each recent merge a person made that the ledger has no landing for."""
    try:
        merged = source.merged_pulls(repo)
    except ArtifactUnavailable as exc:
        result["errors"].append(str(exc))
        return
    floor = now - timedelta(days=MERGE_LOOKBACK_DAYS)
    stored = store.records(repo)
    landed = {record.pr for record in stored if record.decision == "land"}
    ready_seen: dict[int, str] = {}
    for record in stored:
        if record.ready_at and record.pr:
            ready_seen[record.pr] = record.ready_at
    new = []
    for item in merged:
        try:
            when = datetime.fromisoformat(str(item["merged_at"]).replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        if when < floor or item.get("merged_by_bot") or int(item.get("number") or 0) in landed:
            continue
        new.append(merge_record(repo, item, ready_at=ready_seen.get(int(item["number"]))))
    result["by_person"] += int(store.append(new) or 0) if new else 0


def fleet_path(state_dir: Path) -> Path:
    """This node's fleet file: which repositories the scheduled ingest reads."""
    return Path(state_dir) / "agents" / "rivet" / "ledger-fleet.toml"


def read_fleet(state_dir: Path) -> dict[str, list[str]] | None:
    """``{"owners": [...], "repos": [...]}`` from the fleet file; None when this node has none."""
    try:
        data = tomllib.loads(fleet_path(state_dir).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    return {key: [str(item) for item in data.get(key) or () if str(item).strip()] for key in ("owners", "repos")}


def write_fleet(state_dir: Path, *, owners: Iterable[str] = (), repos: Iterable[str] = ()) -> Path:
    path = fleet_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Which repositories this node's scheduled ledger ingest reads (release ledger-arm)."]
    lines.append("owners = [" + ", ".join(json.dumps(o) for o in owners) + "]")
    lines.append("repos = [" + ", ".join(json.dumps(r) for r in repos) + "]")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def expand(source: Any, *, owners: Iterable[str] = (), repos: Iterable[str] = ()) -> tuple[list[str], list[str]]:
    """The repositories named, plus every repository of each owner. Returns (repos, errors)."""
    found: list[str] = [repo for repo in repos if "/" in repo]
    errors: list[str] = []
    for owner in owners:
        try:
            found.extend(source.repos_of(owner))
        except ArtifactUnavailable as exc:
            errors.append(f"repositories of {owner}: {exc}")
    return sorted(dict.fromkeys(found)), errors


def ingest_fleet(repos: Iterable[str], source: Any, store: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """``ingest`` for each repository; one failing does not stop the others."""
    results = [ingest(repo, source, store, now=now) for repo in repos]
    return {
        "repos": results,
        "added": sum(r["added"] for r in results),
        "by_person": sum(r["by_person"] for r in results),
        "artifacts": sum(r["artifacts"] for r in results),
        "errors": [f"{r['repo']}: {e}" for r in results for e in r["errors"]],
    }


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def render_ingest(result: dict[str, Any]) -> str:
    line = (
        f"{result['repo']}: {_count(result['added'], 'new record')} from "
        f"{_count(result['artifacts'], 'artifact')}"
    )
    extras = []
    if result["unchanged_holds"]:
        extras.append(f"{_count(result['unchanged_holds'], 'repeated hold')} left out")
    if result["already_stored"]:
        extras.append(f"{result['already_stored']} already stored")
    if result["expired"]:
        extras.append(f"{_count(result['expired'], 'expired artifact')} passed over")
    if result["skipped"]:
        extras.append(f"{_count(result['skipped'], 'line')} not read")
    if result.get("by_person"):
        extras.append(f"{_count(result['by_person'], 'hand merge')} recorded")
    if extras:
        line += " (" + "; ".join(extras) + ")"
    lines = [line]
    lines.extend(f"  could not finish: {error}" for error in result["errors"])
    return "\n".join(lines)


def render_fleet(result: dict[str, Any]) -> str:
    """One line per repository that had something, and a count of the quiet ones."""
    busy = [r for r in result["repos"] if r["artifacts"] or r["added"] or r["by_person"] or r["errors"]]
    quiet = len(result["repos"]) - len(busy)
    lines = [render_ingest(r) for r in busy]
    lines.append(
        f"{len(result['repos'])} repositories read: {result['added'] + result['by_person']} records added; "
        f"{quiet} had nothing new"
    )
    return "\n".join(lines)


__all__ = [
    "MERGE_LOOKBACK_DAYS",
    "ArtifactSource",
    "ArtifactUnavailable",
    "GhArtifacts",
    "expand",
    "fleet_path",
    "ingest",
    "ingest_fleet",
    "merge_record",
    "read_fleet",
    "render_fleet",
    "write_fleet",
    "read_archive",
    "render_ingest",
]
