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
"""

from __future__ import annotations

import io
import json
import subprocess
import zipfile
from collections.abc import Callable
from typing import Any, Protocol

from axiom.extensions.builtins.release.lander.decision_db import record_key
from axiom.extensions.builtins.release.lander.decisions import (
    ARTIFACT_NAME,
    DecisionRecord,
    same_hold,
)


class ArtifactUnavailable(RuntimeError):
    """The forge could not list or hand over an artifact."""


class ArtifactSource(Protocol):
    def list_artifacts(self, repo: str, name: str) -> list[dict]: ...

    def download(self, repo: str, artifact_id: int) -> bytes: ...


def _gh_api(args: list[str]) -> bytes:
    try:
        done = subprocess.run(  # noqa: S603 - a fixed program, arguments built here
            ["gh", "api", *args],
            capture_output=True,
            timeout=120,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ArtifactUnavailable(f"gh api {args[-1] if args else ''}: {exc}") from exc
    if done.returncode != 0:
        detail = (done.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        raise ArtifactUnavailable(f"gh api {args[-1] if args else ''}: {detail[-1] if detail else done.returncode}")
    return done.stdout


class GhArtifacts:
    """Run artifacts through ``gh api``: one paged list, one download per artifact."""

    def __init__(self, runner: Callable[[list[str]], bytes] | None = None) -> None:
        self._run = runner or _gh_api

    def list_artifacts(self, repo: str, name: str) -> list[dict]:
        raw = self._run(
            [
                "--paginate",
                "--jq",
                ".artifacts[] | {id, expired, created_at, workflow_run}",
                f"repos/{repo}/actions/artifacts?name={name}&per_page=100",
            ]
        )
        found = []
        for line in raw.decode("utf-8", "replace").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or not row.get("id"):
                continue
            run = row.get("workflow_run") if isinstance(row.get("workflow_run"), dict) else {}
            found.append(
                {"id": int(row["id"]), "run_id": int(run.get("id") or 0), "expired": bool(row.get("expired"))}
            )
        return found

    def download(self, repo: str, artifact_id: int) -> bytes:
        return self._run([f"repos/{repo}/actions/artifacts/{int(artifact_id)}/zip"])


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
        "skipped": 0,
        "errors": [],
        "last_artifact_id": last_artifact,
        "last_run_id": last_run,
    }
    try:
        listed = source.list_artifacts(repo, ARTIFACT_NAME)
    except ArtifactUnavailable as exc:
        result["errors"].append(str(exc))
        return result
    fresh = sorted((row for row in listed if int(row.get("id") or 0) > floor), key=lambda row: int(row["id"]))
    if not fresh:
        return result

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
    return result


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
    if extras:
        line += " (" + "; ".join(extras) + ")"
    lines = [line]
    lines.extend(f"  could not finish: {error}" for error in result["errors"])
    return "\n".join(lines)


__all__ = [
    "ArtifactSource",
    "ArtifactUnavailable",
    "GhArtifacts",
    "ingest",
    "read_archive",
    "render_ingest",
]
