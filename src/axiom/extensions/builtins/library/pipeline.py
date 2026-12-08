# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The upload pipeline: received, stored, identified, extracted, conformed, indexed (ADR-213).

Every file a person gives the Library, by drag, by chat attachment, by the CLI
or by an agent, runs these six stages, and each stage's outcome is written to
the job before the next starts, so "what happened to this file" is always
answerable from the catalog, mid-run or after a crash.

**The file is never lost.** Once ``stored`` is done the bytes are in bronze and
the item is listed; everything after that can fail, and a failure is a status
on the job and the item with a remedy, never a missing document. Retry and
re-extract start from bronze.

**One extractor's failure is one extractor's.** Each runs isolated with its own
timeout (:mod:`.extract.runner`); the stage is ``partial`` when some failed and
the others' outputs still route.

**Re-extraction replaces in place** (ADR-206's rebuild): a new result for the
same (item, extractor, member) becomes current, older rows stay as history, and
every route is offered the new result again (routes are idempotent on that key).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from axiom.extensions.builtins.library import limits
from axiom.extensions.builtins.library.db_models import (
    LibraryEvent,
    LibraryExtraction,
    LibraryItem,
    LibraryJob,
    LibraryRoute,
)
from axiom.extensions.builtins.library.scope import Caller, bronze_root, corpus_for, site_root
from axiom.extensions.builtins.library.store import rag_store_status, session_scope

log = logging.getLogger(__name__)

STAGES = ("received", "stored", "identified", "extracted", "conformed", "indexed")
TERMINAL = ("done", "partial", "failed", "held", "cancelled")
#: A stage's status (spec-upload-pipeline §1): ``done`` only when it did its work.
#: ``partial`` (some of it failed), ``skipped`` (nothing to do; the detail says why),
#: ``pending`` (owed: retried when the cause clears), ``held`` (export-control hold),
#: ``blocked`` (the work ran; the index could not, and the detail says why and the fix).
STAGE_SETTLED = ("done", "partial", "skipped", "failed", "held", "blocked")
#: An item whose pipeline is done and whose index cannot run (no store, a read-only
#: role): not "pending", which a person reads as still being read.
BLOCKED = "blocked"
SOURCE_NAME = "library"
WORKERS_ENV = "AXIOM_LIBRARY_PIPELINE_WORKERS"
INLINE_ENV = "AXIOM_LIBRARY_PIPELINE_INLINE"
MAX_ROUTE_TABLE_ROWS = 50_000


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(v: datetime | None) -> str | None:
    if v is None:
        return None
    return (v if v.tzinfo else v.replace(tzinfo=UTC)).isoformat()


# ------------------------------------------------------------------------- jobs


def _fresh_stages() -> list[dict[str, Any]]:
    return [{"stage": s, "status": "pending", "started_at": None, "finished_at": None, "detail": ""} for s in STAGES]


def new_job(
    session: Any,
    caller: Caller,
    file_name: str,
    size: int,
    *,
    kind: str = "upload",
    item_id: str = "",
    upload_id: str = "",
    options: dict[str, Any] | None = None,
    bytes_received: int = 0,
) -> LibraryJob:
    job = LibraryJob(
        id=str(uuid.uuid4()), site=caller.site, owner=caller.principal, kind=kind, item_id=item_id,
        upload_id=upload_id, file_name=file_name, size=size, bytes_received=bytes_received, state="queued",
        stage="received", stages=_fresh_stages(), progress=0.0, error=None, options=dict(options or {}),
        created_at=_now(), updated_at=_now(),
    )
    if kind != "upload":
        # The bytes are already in bronze: received and stored are history.
        for s in job.stages[:2]:
            s.update(status="done", started_at=_iso(_now()), finished_at=_iso(_now()), detail="already in bronze")
        job.bytes_received = size
        job.stage = "identified"
    session.add(job)
    return job


def _progress(job: LibraryJob) -> float:
    if job.state in TERMINAL:
        return 1.0  # finished: the stages say how, the bar does not
    done = sum(1 for s in job.stages or [] if s["status"] in STAGE_SETTLED)
    received = (job.bytes_received / job.size) if job.size else 1.0
    return round(min(1.0, 0.5 * min(1.0, received) + 0.5 * done / len(STAGES)), 4)


def job_json(job: LibraryJob) -> dict[str, Any]:
    return {
        "id": job.id,
        "kind": job.kind,
        "item_id": job.item_id or None,
        "upload_id": job.upload_id or None,
        "file_name": job.file_name,
        "size": job.size,
        "bytes_received": job.bytes_received,
        "state": job.state,
        "stage": job.stage,
        "stages": list(job.stages or []),
        "progress": _progress(job),
        "error": job.error or None,
        "created_at": _iso(job.created_at),
        "updated_at": _iso(job.updated_at),
    }


def update_job(job_id: str, **changes: Any) -> dict[str, Any]:
    """Apply changes to a job in its own session (one commit per session; see service.py)."""
    stage = changes.pop("stage_update", None)
    with session_scope() as session:
        job = session.get(LibraryJob, job_id)
        if job is None:
            return {}
        if stage is not None:
            name, status, detail = stage
            stages = [dict(s) for s in job.stages or _fresh_stages()]
            for s in stages:
                if s["stage"] == name:
                    if status == "running" and not s.get("started_at"):
                        s["started_at"] = _iso(_now())
                    if status in STAGE_SETTLED or (status == "pending" and s.get("started_at")):
                        s["started_at"] = s.get("started_at") or _iso(_now())
                        s["finished_at"] = _iso(_now())
                    s["status"] = status
                    if detail is not None:
                        s["detail"] = detail
            job.stages = stages
            job.stage = name
        for k, v in changes.items():
            setattr(job, k, v)
        job.progress = _progress(job)
        job.updated_at = _now()
        session.commit()
        return job_json(job)


def _stage(job_id: str, name: str, status: str, detail: str | None = None, **changes: Any) -> None:
    update_job(job_id, stage_update=(name, status, detail), **changes)


def _fail(job_id: str, stage: str, message: str, remedy: str, *, state: str = "failed") -> None:
    _stage(job_id, stage, "failed", message, state=state, error={"stage": stage, "message": message, "remedy": remedy})


def get_job(caller: Caller, job_id: str) -> dict[str, Any] | None:
    with session_scope() as session:
        job = session.get(LibraryJob, job_id)
        if job is None or job.site != caller.site or job.owner != caller.principal:
            return None
        return job_json(job)


def list_jobs(caller: Caller, *, ids: list[str] | None = None, active: bool = False, limit: int = 50) -> list[dict[str, Any]]:
    with session_scope() as session:
        q = session.query(LibraryJob).filter(LibraryJob.site == caller.site, LibraryJob.owner == caller.principal)
        if ids:
            q = q.filter(LibraryJob.id.in_(ids[:200]))
        if active:
            q = q.filter(LibraryJob.state.notin_(TERMINAL))
        rows = q.order_by(LibraryJob.updated_at.desc()).limit(max(1, min(int(limit), 200))).all()
        return [job_json(j) for j in rows]


# ------------------------------------------------------------------- execution

_executor: ThreadPoolExecutor | None = None
_exec_lock = threading.Lock()


def _inline() -> bool:
    return (os.environ.get(INLINE_ENV) or "").strip() in ("1", "true", "yes")


def submit(fn: Any, *args: Any, **kwargs: Any) -> None:
    """Run a pipeline in the background, or now when ``AXIOM_LIBRARY_PIPELINE_INLINE=1`` (tests)."""
    global _executor
    if _inline():
        fn(*args, **kwargs)
        return
    with _exec_lock:
        if _executor is None:
            try:
                n = max(1, int(os.environ.get(WORKERS_ENV, "2")))
            except ValueError:
                n = 2
            _executor = ThreadPoolExecutor(max_workers=n, thread_name_prefix="library-pipeline")
    _executor.submit(_guarded, fn, *args, **kwargs)


def _guarded(fn: Any, *args: Any, **kwargs: Any) -> None:
    try:
        fn(*args, **kwargs)
    except Exception:  # noqa: BLE001 - a crashed pipeline is a failed job, not a dead worker
        log.exception("library pipeline crashed")
        job_id = kwargs.get("job_id") or (args[1] if len(args) > 1 else None)
        if isinstance(job_id, str):
            _fail(job_id, "extracted", "the pipeline stopped unexpectedly", "Retry; the file is safe if it was stored.")


# --------------------------------------------------------------------- storing


@dataclass
class Stored:
    item: dict[str, Any]
    duplicate: bool = False
    warnings: list[str] = field(default_factory=list)
    #: Identical bytes filed with other stated params: the existing item is extracted again under them.
    reextract: bool = False


def params_of_record(session: Any, item: Any, *, exclude_job: str = "") -> dict[str, Any]:
    """The extraction params an item was last filed with: its latest job that stated any, else none."""
    rows = (
        session.query(LibraryJob)
        .filter(LibraryJob.item_id == item.id, LibraryJob.id != exclude_job)
        .order_by(LibraryJob.created_at.desc())
        .all()
    )
    for job in rows:
        stated = dict((job.options or {}).get("extract_params") or {})
        if stated:
            return stated
    return {}


def _land(site: str, staged: Path, sha: str, fetched: Any, corpus: str) -> tuple[Path, Path]:
    """Move the staged bytes into bronze, content-addressed, and write the sidecar. No second copy in memory."""
    from axiom.extensions.builtins.data_platform.bronze import FilesystemBronzeSink
    from axiom.rag.ingest_router import Disposition, RouteDecision

    root = site_root(site)
    blob_dir = root / "_content" / sha[:2]
    blob_dir.mkdir(parents=True, exist_ok=True)
    blob = blob_dir / sha
    if blob.exists():
        staged.unlink(missing_ok=True)
    else:
        tmp = blob.with_suffix(".part")
        shutil.move(str(staged), tmp)
        tmp.replace(blob)
    sink = FilesystemBronzeSink(root=root)
    record = sink.write_record(
        item=fetched,
        decision=RouteDecision(disposition=Disposition.ALLOW, tier=corpus, matched=None, reason="library upload"),
        tier=corpus,
        content_hash=sha,
        fetched_at=_now(),
    )
    return blob, record


def _rel(path: Path) -> str:
    try:
        return str(Path(path).resolve().relative_to(bronze_root().resolve()))
    except ValueError:
        return str(path)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(4 * 1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def store(
    caller: Caller,
    staged: Path,
    raw_name: str,
    *,
    job_id: str,
    options: dict[str, Any] | None = None,
    declared_sha256: str = "",
) -> Stored | None:
    """Stage ``stored``: guards, checksum, duplicate check, bronze, catalog. ``None`` when refused (job says why)."""
    from axiom.extensions.builtins.data_platform.contracts import FetchedItem
    from axiom.extensions.builtins.library.defaults import active_taxonomy, chain_for
    from axiom.extensions.builtins.library.intake import intake
    from axiom.extensions.builtins.library.service import (
        MAX_COLLECTION_CHARS,
        MAX_TITLE_CHARS,
        _clean_tags,
        _clean_visibility,
        _event,
        to_dict,
    )

    opts = dict(options or {})
    _stage(job_id, "received", "done", None, state="running")
    _stage(job_id, "stored", "running", "verifying")
    try:
        name, kind, scanned = limits.validate_path(raw_name, staged)
        vis = _clean_visibility(opts.get("visibility"))
        tags = _clean_tags(opts.get("tags"))
    except (limits.UploadRefused, ValueError) as exc:
        staged.unlink(missing_ok=True)
        remedy = {
            413: "Split the file or ask the operator to raise the limit.",
            415: "Convert it to an accepted type, or install an extension that reads this type.",
        }.get(getattr(exc, "status", 422), "Check the file and upload it again.")
        _fail(job_id, "stored", str(exc), remedy)
        return None
    sha = _sha256_file(staged)
    if declared_sha256 and declared_sha256.lower() != sha:
        staged.unlink(missing_ok=True)
        _fail(job_id, "stored", "the file's checksum does not match what the client sent",
              "The bytes changed in transit. Upload it again.")
        return None
    size = staged.stat().st_size
    if opts.get("replace_item_id"):
        return _store_as_version(caller, staged, name, kind, scanned, sha, size, str(opts["replace_item_id"]), job_id)
    with staged.open("rb") as f:
        head = f.read(65536)

    with session_scope() as session:
        for existing in (
            session.query(LibraryItem)
            .filter(LibraryItem.site == caller.site, LibraryItem.sha256 == sha, LibraryItem.deleted_at.is_(None))
            .all()
        ):
            from axiom.extensions.builtins.library.scope import can_read

            if can_read(caller, existing) and existing.visibility == vis:
                _event(session, existing, caller, "duplicate", file_name=name)
                stated = dict(opts.get("extract_params") or {})
                restate = bool(stated) and stated != params_of_record(session, existing, exclude_job=job_id)
                session.commit()
                staged.unlink(missing_ok=True)
                out = to_dict(existing)
                if restate:
                    # The bytes are filed once; the filer's stated params are not dropped.
                    note = f"already in the library as {existing.title!r}; extracted again under the parameters you stated"
                    _stage(job_id, "stored", "done", note, item_id=existing.id)
                    return Stored(item=out, duplicate=True, reextract=True, warnings=[f"{name!r} {note}"])
                _stage(job_id, "stored", "done", f"already in the library as {existing.title!r}", item_id=existing.id)
                for s in STAGES[2:]:
                    _stage(job_id, s, "skipped", "not run again for identical bytes")
                update_job(job_id, state="done")
                return Stored(item=out, duplicate=True, warnings=[f"{name!r} is already in the library as {existing.title!r}; not filed twice"])

        taxonomy = active_taxonomy()
        placed = intake(name, chain=chain_for(taxonomy.name), taxonomy=taxonomy, mime_type=kind.mime, content=head)
        item_id = str(uuid.uuid4())
        corpus = corpus_for(caller, vis)
        title = opts.get("title")
        item = LibraryItem(
            id=item_id, site=caller.site, owner=caller.principal, visibility=vis, file_name=name,
            title=(" ".join((title or "").split()) or name)[:MAX_TITLE_CHARS], mime_type=kind.mime, size=size,
            sha256=sha, scan=scanned, taxonomy=taxonomy.name, document_type=placed.document_type,
            category=placed.category, label=placed.label, confidence=float(placed.confidence),
            classifier=placed.classifier, attributes=dict(placed.attributes), tags=tags,
            collection=" ".join((opts.get("collection") or "").split())[:MAX_COLLECTION_CHARS], corpus=corpus,
            source_path=f"{SOURCE_NAME}/{caller.site}/{item_id}/{name}", index_status="pending",
            folder="", placement={}, pipeline_state="running", job_id=job_id, ec={},
            created_at=_now(), updated_at=_now(),
        )
        if opts.get("folder"):
            item.placement = {"requested_folder": str(opts["folder"])[:255]}
        from axiom.extensions.builtins.library import labels

        labels.apply_upload_options(item, caller, opts)
        fetched = FetchedItem(
            source_name=SOURCE_NAME, item_id=item_id, display_name=name, content=b"", content_type=kind.mime,
            size=size, modified_at=_now(), etag=sha, source_path=item.source_path,
            extra={"site": caller.site, "owner": caller.principal, "visibility": vis, "sha256": sha, "mime_type": kind.mime},
        )
        blob, record = _land(caller.site, staged, sha, fetched, corpus)
        item.bronze_record = _rel(record)
        item.bronze_content = _rel(blob)
        session.add(item)
        _event(session, item, caller, "upload", file_name=name, size=size, sha256=sha, visibility=vis, scan=scanned,
               placed=placed.describe(), job_id=job_id, ec_label=labels.label_json(item),
               retention_class=labels.class_of(item).value, sample=bool(item.sample))
        session.commit()
        out = to_dict(item)
    _stage(job_id, "stored", "done", f"in bronze ({limits.format_bytes(size)}, sha256 {sha[:12]}…)", item_id=item_id)
    return Stored(item=out)


def _store_as_version(
    caller: Caller, staged: Path, name: str, kind: Any, scanned: Any, sha: str, size: int, item_id: str, job_id: str
) -> Stored | None:
    """The person chose Replace: the bytes become the existing item's next version, in this upload's job."""
    from axiom.extensions.builtins.data_platform.contracts import FetchedItem
    from axiom.extensions.builtins.library.db_models import LibraryVersion
    from axiom.extensions.builtins.library.operations import _ensure_first, _move_to
    from axiom.extensions.builtins.library.service import Forbidden, NotFound, _event, _visible, to_dict

    with session_scope() as session:
        try:
            item = _visible(session, caller, item_id, verb="library.version_add")
        except NotFound:
            staged.unlink(missing_ok=True)
            _fail(job_id, "stored", "the file it was to replace is gone", "Upload it again; it is filed as a new file.")
            return None
        except Forbidden:
            staged.unlink(missing_ok=True)
            _fail(job_id, "stored", "replacing a file needs edit access to it", "Upload it again and keep both.")
            return None
        if item.sha256 == sha:
            staged.unlink(missing_ok=True)
            _event(session, item, caller, "duplicate", file_name=name)
            session.commit()
            out = to_dict(item)
            _stage(job_id, "stored", "done", f"identical to the current version of {item.title!r}", item_id=item.id)
            for s in STAGES[2:]:
                _stage(job_id, s, "skipped", "not run again for identical bytes")
            update_job(job_id, state="done")
            return Stored(item=out, duplicate=True, warnings=[f"{name!r} is identical to the file it was to replace"])
        rows = _ensure_first(session, item)
        number = rows[-1].number + 1
        fetched = FetchedItem(
            source_name=SOURCE_NAME, item_id=item.id, display_name=name, content=b"", content_type=kind.mime,
            size=size, modified_at=_now(), etag=sha, source_path=item.source_path,
            extra={"site": item.site, "owner": item.owner, "visibility": item.visibility, "sha256": sha,
                   "mime_type": kind.mime, "version": number},
        )
        blob, record = _land(caller.site, staged, sha, fetched, item.corpus)
        v = LibraryVersion(
            id=str(uuid.uuid4()), site=item.site, item_id=item.id, number=number, file_name=name, mime_type=kind.mime,
            size=size, sha256=sha, scan=scanned, bronze_content=_rel(blob), bronze_record=_rel(record),
            source="version", created_by=caller.principal, created_at=_now(),
        )
        session.add(v)
        _move_to(session, caller, item, v, "version", job_id=job_id)
        _event(session, item, caller, "version", number=number, sha256=sha, size=size, job_id=job_id, on_upload="replace")
        session.commit()
        out, title = to_dict(item), item.title
    _stage(job_id, "stored", "done", f"version {number} of {title!r} ({limits.format_bytes(size)})", item_id=item_id)
    return Stored(item=out)


# ------------------------------------------------------------------ processing


def _content_path(item: LibraryItem) -> Path:
    root = bronze_root().resolve()
    path = (root / item.bronze_content).resolve()
    if root not in path.parents:
        raise FileNotFoundError(f"no stored content for {item.id!r}")
    return path


def derived_dir(item: LibraryItem | dict[str, Any]) -> Path:
    site = item["site"] if isinstance(item, dict) else item.site
    iid = item["id"] if isinstance(item, dict) else item.id
    d = site_root(site) / SOURCE_NAME / "_derived" / iid
    d.mkdir(parents=True, exist_ok=True)
    return d


def _member_key(member: str) -> str:
    return "" if not member else "~" + hashlib.sha256(member.encode()).hexdigest()[:12]


@dataclass
class _Done:
    manifest: Any
    member: str
    result: Any
    row_id: int


@dataclass
class _Recognised:
    """A stub extractor recognised the file's format and has no reader for it yet.

    It routes nothing and indexes nothing, but it is evidence: the Data Book
    files by it, and an ``ec = "payload"`` stub that names its ``code`` holds
    the file for that code (if unsure, hold).
    """

    manifest: Any
    member: str


def process(item_id: str, job_id: str, *, only: list[str] | None = None, stale_only: bool = False) -> None:
    """Stages identified through indexed, for an item already in bronze."""
    from axiom.extensions.builtins.library.extract.contract import ExtractionContext
    from axiom.extensions.builtins.library.extract.registry import plan

    with session_scope() as session:
        item = session.get(LibraryItem, item_id)
        if item is None:
            _fail(job_id, "identified", "the item is gone", "Upload it again.")
            return
        path = _content_path(item)
        snapshot = {"site": item.site, "id": item.id, "file_name": item.file_name, "mime": item.mime_type,
                    "size": item.size, "sha256": item.sha256}
        from axiom.extensions.builtins.library.extract.image_reading import routing_tier_for

        tier, tier_reason = routing_tier_for(item)
        params = {}
        job_row = session.get(LibraryJob, job_id)
        on_behalf_of = (job_row.owner if job_row is not None and job_row.owner else "") or item.owner
        if job_row is not None:
            params = dict((job_row.options or {}).get("extract_params") or {})
        if not params:
            params = params_of_record(session, item, exclude_job=job_id)
        current_versions = {
            (r.extractor, r.member): r.version
            for r in session.query(LibraryExtraction).filter(LibraryExtraction.item_id == item_id, LibraryExtraction.current.is_(True)).all()
        }

    _stage(job_id, "identified", "running", None, state="running", item_id=item_id)
    ctx = ExtractionContext(path=path, file_name=snapshot["file_name"], size=snapshot["size"], sha256=snapshot["sha256"],
                            mime=snapshot["mime"], site=snapshot["site"], item_id=item_id, params=params,
                            routing_tier=tier, routing_reason=tier_reason, principal=on_behalf_of)
    planned = plan(ctx, only=set(only) if only else None)
    if stale_only:
        planned = [p for p in planned if current_versions.get((p.name, "")) != p.entry.manifest.version]
    running = [p for p in planned if not p.skip]
    _stage(job_id, "identified", "done", (f"{len(running)} extractor(s): " + ", ".join(p.name for p in running)) if running else "no extractor takes this file; stored and listed")

    _stage(job_id, "extracted", "running", None)
    done: list[_Done] = []
    failures: list[str] = []
    recognised: list[_Recognised] = []
    _extract_all(item_id, job_id, ctx, planned, done, failures, depth=0, recognised=recognised)
    if only or stale_only:
        # Partial re-extraction: the extractors not re-run keep their current results.
        rerun = {(d.manifest.name, d.member) for d in done} | {(r.manifest.name, r.member) for r in recognised}
        done.extend(_current_results(item_id, exclude=rerun))
        recognised.extend(_current_recognised(item_id, exclude=rerun))
    detail = f"{len(done)} result(s)" + (f"; not extracted: {'; '.join(failures[:5])}" if failures else "")
    _stage(job_id, "extracted", "partial" if failures else "done", detail)

    _stage(job_id, "conformed", "running", None)
    route_failures = _route_all(item_id, job_id, done)
    _book(item_id, done, recognised)
    _stage(job_id, "conformed", "partial" if route_failures else "done",
           "routed" + (f"; did not complete: {'; '.join(route_failures[:3])}" if route_failures else ""))

    _stage(job_id, "indexed", "running", None)
    verdict, index_note = _index_stage(item_id, done, recognised)
    status, index_note = _index_stage_status(item_id, index_note)
    _stage(job_id, "indexed", status, index_note)

    state = "held" if verdict == "held" else ("partial" if (failures or route_failures) else "done")
    err = None
    if state == "partial":
        err = {"stage": "extracted" if failures else "conformed",
               "message": "; ".join((failures + route_failures)[:3]),
               "remedy": "The file is stored and listed. Re-extract after the cause is fixed; see the item's pipeline for each step."}
    elif state == "held":
        err = {"stage": "indexed", "message": index_note,
               "remedy": "An export-control reviewer releases held items; until then it is stored, listed and registered, not searchable."}
    update_job(job_id, state=state, error=err)
    with session_scope() as session:
        row = session.get(LibraryItem, item_id)
        if row is not None:
            row.pipeline_state = state
            row.job_id = job_id
            row.updated_at = _now()
            session.commit()
        indexed_now = row is not None and row.index_status == "indexed"
    if indexed_now and _owed_elsewhere(item_id):
        # The store works now: whatever it blocked before is indexed too (BLK-A4).
        submit(index_blocked)


def _extract_all(item_id: str, job_id: str, ctx: Any, planned: list[Any], done: list[_Done], failures: list[str], *, depth: int,
                 recognised: list[_Recognised] | None = None) -> None:
    from axiom.extensions.builtins.library.extract.contract import ExtractionContext
    from axiom.extensions.builtins.library.extract.registry import plan
    from axiom.extensions.builtins.library.extract.runner import Outcome, run

    for p in planned:
        m = p.entry.manifest
        if p.skip:
            if not p.skip.startswith("superseded") and "exclusive" not in p.skip:
                _record(item_id, job_id, m, ctx.member, Outcome("skipped" if "unavailable" not in p.skip else "unavailable", error=p.skip), ctx)
            continue
        outcome = run(p.entry, ctx)
        row_id = _record(item_id, job_id, m, ctx.member, outcome, ctx)
        if outcome.status == "done" and outcome.result is not None:
            ctx.prior[m.name] = outcome.result
            done.append(_Done(m, ctx.member, outcome.result, row_id))
            siblings = {Path(c.member).name: c.path for c in outcome.result.children}
            for child in outcome.result.children:
                try:
                    cctx = ExtractionContext.for_path(
                        child.path, file_name=Path(child.member).name, site=ctx.site, item_id=item_id,
                        member=f"{ctx.member}!/{child.member}" if ctx.member else child.member, depth=depth + 1,
                        siblings={n: p for n, p in siblings.items() if p != child.path}, params=dict(ctx.params),
                        routing_tier=ctx.routing_tier, routing_reason=ctx.routing_reason, principal=ctx.principal,
                    )
                    cctx.mime = _mime_for(cctx.file_name)
                    _extract_all(item_id, job_id, cctx, plan(cctx), done, failures, depth=depth + 1, recognised=recognised)
                except Exception as exc:  # noqa: BLE001 - one bad member is that member's
                    failures.append(f"{child.member}: {exc}")
            if outcome.result.children:
                unpacked = (outcome.result.metadata or {}).pop("unpacked_dir", "")
                if unpacked:
                    shutil.rmtree(unpacked, ignore_errors=True)
        elif outcome.status == "not-yet" and recognised is not None:
            # A stub recognised the format: no result, but evidence of what the file is.
            recognised.append(_Recognised(m, ctx.member))
        elif outcome.status in ("failed", "timeout"):
            failures.append(f"{m.name}{(' on ' + ctx.member) if ctx.member else ''}: {outcome.error}")


def _current_results(item_id: str, *, exclude: set[tuple[str, str]]) -> list[_Done]:
    """The item's current successful extractions, rebuilt from their bronze-derived records."""
    from types import SimpleNamespace

    from axiom.extensions.builtins.library.extract.contract import (
        ExtractionResult,
        Registration,
        Table,
        TextSection,
    )
    from axiom.extensions.builtins.library.extract.registry import get

    out: list[_Done] = []
    with session_scope() as session:
        rows = (
            session.query(LibraryExtraction)
            .filter(LibraryExtraction.item_id == item_id, LibraryExtraction.current.is_(True), LibraryExtraction.status == "done")
            .all()
        )
        rows = [(r.id, r.extractor, r.version, r.member, list(r.tags or []), r.derived_path) for r in rows]
    for row_id, name, version, member, tags, derived in rows:
        if (name, member) in exclude or not derived:
            continue
        try:
            data = json.loads((bronze_root() / derived).read_text())
        except (OSError, ValueError):
            continue
        reg = get(name)
        manifest = reg.manifest if reg is not None and reg.manifest.version == version else SimpleNamespace(
            name=name, version=version, tags=tuple(tags), ec=reg.manifest.ec if reg else "screen", ref=f"{name}@{version}",
        )
        result = ExtractionResult(
            metadata=data.get("metadata") or {}, features=data.get("features") or {},
            text=[TextSection(t["text"], t.get("title", "")) for t in data.get("text_sections") or []],
            tables=[Table(name=t["name"], columns=t["columns"], rows=t.get("rows") or [], row_count=t.get("row_count"),
                          types=t.get("types") or {}, units=t.get("units") or {}, labels=t.get("labels") or {},
                          schema_ref=t.get("schema_ref", ""))
                    for t in data.get("tables") or []],
            registrations=[Registration(r["target"], r.get("payload") or {}) for r in data.get("registrations") or []],
            preview=data.get("preview"), tags=list(data.get("tags") or []), code=data.get("code", ""),
            summary=data.get("summary", ""),
        )
        out.append(_Done(manifest, member, result, row_id))
    return out


def _current_recognised(item_id: str, *, exclude: set[tuple[str, str]]) -> list[_Recognised]:
    from axiom.extensions.builtins.library.extract.registry import get

    with session_scope() as session:
        rows = [
            (r.extractor, r.member)
            for r in session.query(LibraryExtraction)
            .filter(LibraryExtraction.item_id == item_id, LibraryExtraction.current.is_(True), LibraryExtraction.status == "not-yet")
            .all()
        ]
    out = []
    for name, member in rows:
        reg = get(name)
        if (name, member) in exclude or reg is None:
            continue
        out.append(_Recognised(reg.manifest, member))
    return out


def _mime_for(name: str) -> str:
    try:
        return limits.file_type_for(name).mime
    except limits.UploadRefused:
        return "application/octet-stream"


def _record(item_id: str, job_id: str, m: Any, member: str, outcome: Any, ctx: Any) -> int:
    """Persist one extraction: a derived record in bronze, a catalog row, the previous one made history."""
    result_json: dict[str, Any] = {}
    derived = ""
    out_sha = ""
    if outcome.result is not None:
        result_json = outcome.result.to_json()
        full = {**result_json, "text_sections": [{"title": t.title, "text": t.text} for t in outcome.result.text],
                "extractor": m.name, "version": m.version, "input_sha256": ctx.sha256, "member": member,
                "produced_at": _iso(_now())}
        body = json.dumps(full, sort_keys=True, default=str).encode()
        out_sha = hashlib.sha256(body).hexdigest()
        with session_scope() as session:
            item = session.get(LibraryItem, item_id)
            d = derived_dir(item)
        f = d / f"{m.name}@{m.version}{_member_key(member)}.json"
        f.write_bytes(body)
        derived = _rel(f)
        for art in outcome.result.artifacts:
            safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in art.name)[:120]
            (d / f"{m.name}{_member_key(member)}-{safe}").write_bytes(art.content)
    with session_scope() as session:
        for old in (
            session.query(LibraryExtraction)
            .filter(LibraryExtraction.item_id == item_id, LibraryExtraction.extractor == m.name,
                    LibraryExtraction.member == member, LibraryExtraction.current.is_(True))
            .all()
        ):
            old.current = False
        row = LibraryExtraction(
            item_id=item_id, job_id=job_id, extractor=m.name, version=m.version, scope=m.scope,
            contributed_by=m.contributed_by, member=member, status=outcome.status,
            summary=(outcome.result.summary if outcome.result is not None else "")[:2000], result=result_json,
            tags=sorted(set(m.tags) | set(outcome.result.tags if outcome.result is not None else [])),
            derived_path=derived, input_sha256=ctx.sha256, output_sha256=out_sha, duration_ms=outcome.duration_ms,
            error=outcome.error[:2000], remedy=outcome.remedy[:2000], current=True, started_at=_now(),
        )
        session.add(row)
        session.commit()
        return row.id


# ---------------------------------------------------------------------- routing


def _item_dict(item_id: str) -> dict[str, Any]:
    from axiom.extensions.builtins.library.service import to_dict

    with session_scope() as session:
        return to_dict(session.get(LibraryItem, item_id))


def _route_all(item_id: str, job_id: str, done: list[_Done]) -> list[str]:
    from axiom.extensions.builtins.library.extract.routes import (
        RouteContext,
        RouteOutcome,
        routes_for,
    )

    item = _item_dict(item_id)
    with session_scope() as session:
        row = session.get(LibraryItem, item_id)
        path = _content_path(row)
        ddir = derived_dir(row)
    with session_scope() as session:
        for old in session.query(LibraryRoute).filter(LibraryRoute.item_id == item_id, LibraryRoute.current.is_(True)).all():
            old.current = False
        session.commit()
    failures: list[str] = []
    for d in done:
        tags = sorted((set(d.manifest.tags) | set(d.result.tags)) - set(d.result.drop_tags))
        for tag in tags:
            if tag == "rag":
                continue  # the indexed stage
            regs = [r for r in d.result.registrations if r.target == tag]
            outcomes: list[tuple[str, RouteOutcome]] = []
            if tag in ("training-data", "reference-data"):
                outcomes.append(("core.route.mark", RouteOutcome("done", target=tag, detail=f"marked {tag} in the catalog")))
            if tag == "dataset" and d.result.tables:
                outcomes.append(("core.route.bronze_derived", _dataset_derived(ddir, d)))
                served = _filed_table(RouteContext(
                    tag=tag, item=item, path=path, extractor=d.manifest.name, extractor_version=d.manifest.version,
                    result=d.result, tables=list(d.result.tables), derived_dir=ddir, member=d.member))
                if served is not None:
                    outcomes.append(served)
            handlers = routes_for(tag)
            claimed = False
            for route in handlers:
                ctx = RouteContext(tag=tag, item=item, path=path, extractor=d.manifest.name,
                                   extractor_version=d.manifest.version, result=d.result,
                                   registration=regs[0] if regs else None, tables=list(d.result.tables),
                                   derived_dir=ddir, member=d.member)
                try:
                    out = route.resolve()(ctx)
                    if out is None:
                        continue  # not this route's
                    if not isinstance(out, RouteOutcome):
                        raise TypeError(f"returned {type(out).__name__}, not a RouteOutcome")
                except Exception as exc:  # noqa: BLE001 - a route failing is that route's
                    out = RouteOutcome("failed", target=route.name, detail=f"{type(exc).__name__}: {exc}"[:500],
                                       remedy="The output is kept in bronze; retry after the route is fixed.")
                claimed = True
                outcomes.append((route.name, out))
            if not claimed and tag in ("input-deck", "rom-artifact", "dataset") and not (tag == "dataset" and d.result.tables):
                outcomes.append(("", RouteOutcome(
                    "no-route", target=tag,
                    detail=f"no {tag} route is installed on this node; the output is kept and is routed when one is",
                    remedy="Install the extension that registers this kind of output, then re-extract.",
                )))
            with session_scope() as session:
                for name, out in outcomes:
                    session.add(LibraryRoute(
                        item_id=item_id, job_id=job_id, extractor=d.manifest.name, tag=tag, route=name,
                        status=out.status, target=out.target[:255], detail=out.detail[:2000], link=out.link,
                        remedy=out.remedy[:2000], current=True, at=_now(),
                    ))
                    if out.status == "failed":
                        failures.append(f"{name or tag}: {out.detail}")
                session.commit()
    return failures


def _filed_table(ctx: Any) -> tuple[str, Any] | None:
    """The filed-table route (``table_deposit.route``): a delimited file's table, deposited for the data path."""
    from axiom.extensions.builtins.library import table_deposit
    from axiom.extensions.builtins.library.extract.routes import RouteOutcome

    try:
        out = table_deposit.route(ctx)
    except Exception as exc:  # noqa: BLE001 - a route failing is that route's
        out = RouteOutcome("failed", target="gold", detail=f"{type(exc).__name__}: {exc}"[:500],
                           remedy="The file is kept in bronze; re-extract after the cause is fixed.")
    return None if out is None else (table_deposit.ROUTE_NAME, out)


def _dataset_derived(ddir: Path, d: _Done) -> Any:
    """Every table as bronze-derived JSON lines, the conform input a dataset route reads."""
    from axiom.extensions.builtins.library.extract.contract import jsonable
    from axiom.extensions.builtins.library.extract.routes import RouteOutcome

    written = []
    for t in d.result.tables:
        safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in t.name)[:80] or "table"
        f = ddir / f"{d.manifest.name}{_member_key(d.member)}-{safe}.table.jsonl"
        with f.open("w") as out:
            out.write(json.dumps({"columns": t.columns, "types": t.types, "units": t.units, "row_count": t.row_count,
                                  "schema_ref": t.schema_ref, "extractor": d.manifest.ref, "member": d.member}) + "\n")
            for r in (t.records or t.rows)[:MAX_ROUTE_TABLE_ROWS]:
                out.write(json.dumps(jsonable(r)) + "\n")
        written.append(f.name)
    return RouteOutcome(
        "done", target="bronze-derived",
        detail=f"{len(written)} table(s) kept as bronze-derived for conform",
        link={"kind": "dataset", "label": ", ".join(t.name for t in d.result.tables)[:120], "ref": written[0] if written else ""},
    )


# ------------------------------------------------------------------- Data Book


def _signals(item: LibraryItem, done: list[_Done], recognised: list[_Recognised] | None = None) -> Any:
    from axiom.extensions.builtins.library.book.place import Signals

    metadata: dict[str, Any] = {}
    features: dict[str, Any] = {}
    tags: set[str] = set()
    text = ""
    for d in done:
        if d.member:
            continue  # an archive files as itself; its members inform it only through the archive's listing
        metadata.update({k: v for k, v in (d.result.metadata or {}).items() if isinstance(v, (str, int, float, bool))})
        features.update({k: v for k, v in (d.result.features or {}).items() if isinstance(v, (str, int, float, bool))})
        if d.result.code:
            features.setdefault("code", d.result.code)
        tags |= set(d.manifest.tags) | set(d.result.tags)
        if not text:
            text = "\n".join(t.text[:4000] for t in d.result.text)[:8000]
    known = [r for r in recognised or [] if not r.member]
    for r in known:
        tags |= set(r.manifest.tags)
        if getattr(r.manifest, "code", ""):
            features.setdefault("code", r.manifest.code)
    names = {d.manifest.name for d in done if not d.member} | {r.manifest.name for r in known}
    return Signals(
        name=item.file_name, mime=item.mime_type, extractors=sorted(names),
        tags=sorted(tags), metadata=metadata, features=features, text=text, title=item.title,
        document_type=item.document_type,
    )


def _book(item_id: str, done: list[_Done], recognised: list[_Recognised] | None = None) -> None:
    from axiom.extensions.builtins.library.book import service as book

    with session_scope() as session:
        item = session.get(LibraryItem, item_id)
        if item is None:
            return
        current = item.placement or {}
        if current.get("source") == "manual":
            return  # a person's move is never undone by a re-extraction
        signals = _signals(item, done, recognised)
        requested = current.get("requested_folder")
        if requested and book.folder_exists(session, item.site, requested) and (
            requested not in book._overrides(session, item.site)
            or book._overrides(session, item.site)[requested].kind != "user"
            or requested in book.fileable_paths(session, item.site, item.owner)
        ):
            placement = {
                "path": requested, "labels": book._user_labels(session, item.site, requested, book.active_scheme()),
                "confidence": 1.0, "source": "manual", "needs_look": False, "because": "it was uploaded into this folder",
                "signature": sorted(signals.signature()),
            }
            placement["explanation"] = f"Filed under {' / '.join(placement['labels'])} because it was uploaded into this folder."
        else:
            placed, _ = book.file_item(session, item.site, signals, owner=item.owner)
            placement = book.placement_json(placed, signals)
        item.folder = placement["path"]
        item.placement = placement
        session.commit()


# ------------------------------------------------------------------- indexing


def _index_stage(item_id: str, done: list[_Done], recognised: list[_Recognised] | None = None) -> tuple[str, str]:
    """EC hook, review, then the label gate, then the embed: returns (verdict, what happened)."""
    from axiom.extensions.builtins.library import ec_review, labels
    from axiom.extensions.builtins.library.extract import ec

    texts: list[tuple[str, str, str]] = []  # (heading, text, member)
    codes: list[str] = []
    #: code -> (kind of file, extractor, its summary): what the hold tells a reviewer.
    payload: dict[str, tuple[str, str, str]] = {}
    code_like = False

    def _note(code: str, manifest: Any, features: dict[str, Any]) -> None:
        kind = str((features or {}).get("kind") or "")
        tags = set(getattr(manifest, "tags", ()) or ())
        if kind not in ("input", "output"):
            kind = "input" if "input-deck" in tags else ("output" if tags & {"dataset", "rom-artifact"} else "")
        payload.setdefault(code.lower(), (kind, manifest.name, str(getattr(manifest, "summary", "") or "")))

    with session_scope() as session:
        row = session.get(LibraryItem, item_id)
        correction = dict((row.attributes or {}).get("caption") or {}) if row is not None else {}
        file_name = row.file_name if row is not None else ""
    for d in done:
        reading = (d.result.metadata or {}).get("reading") if not d.member else None
        if isinstance(reading, dict):
            from axiom.extensions.builtins.library.extract import image_reading

            if correction:
                # The filer's description wins over every machine reading, this one included.
                d.result.text = image_reading.sections(
                    image_reading.with_correction(reading, correction, file_name), correction)
                if d.result.text and "rag" in d.result.drop_tags:
                    d.result.drop_tags = [t for t in d.result.drop_tags if t != "rag"]
        if d.manifest.ec == "payload" and (d.result.code or getattr(d.manifest, "code", "")):
            code = d.result.code or d.manifest.code
            codes.append(code)
            _note(code, d.manifest, d.result.features)
        if (d.result.features or {}).get("code_like"):
            code_like = True
        if "rag" in (set(d.manifest.tags) | set(d.result.tags)) - set(d.result.drop_tags):
            from_gold = None
            if d.manifest.name == "core.extract.delimited" and not d.member:
                # A filed table's retrieval text is a projection of its gold rows (ADR-079). Where
                # this node's gold has no such table (no medallion here, or the item was not
                # promoted) the extractor's text of the same file stands.
                from axiom.extensions.builtins.library.extract.core.tabular import gold_retrieval_text

                from_gold = gold_retrieval_text(item_id)
            for n, t in enumerate(d.result.text):
                body = from_gold if (from_gold and n == 0) else t.text
                if body.strip():
                    heading = t.title or (d.member and f"{d.member}") or ""
                    texts.append((heading, body, d.member))
    for r in recognised or []:
        if r.manifest.ec == "payload" and getattr(r.manifest, "code", ""):
            codes.append(r.manifest.code)
            _note(r.manifest.code, r.manifest, {})
    with session_scope() as session:
        item = session.get(LibraryItem, item_id)
        unread = _unread_pictures(item, done)
        # Every item is findable by what it is called and where it is filed (IDX-A1),
        # whether or not its body has text: the card is the first section of its document.
        texts.insert(0, (CARD_HEADING, _card(item, done), ""))
        verdict = ec.assess(item.file_name, texts=[t for _, t, _ in texts], payload_codes=codes, code_like=code_like,
                            payload_kinds={c: k for c, (k, _, _) in payload.items()})
        found = verdict.to_json()
        if verdict.code and verdict.code in payload:
            kind, extractor, summary = payload[verdict.code]
            found.update({"kind": kind, "extractor": extractor, "file_kind": summary})
        reviewed = ec_review.on_verdict(session, item, found)
        item.ec = reviewed
        holds = reviewed.get("verdict") == "held"
        # Kept beside the bytes in bronze either way: a release indexes it without re-extracting.
        (derived_dir(item) / "rag.md").write_text(_rag_document(texts))
        # The label is proposed from the detector's own verdict (MVP-16); a person confirms it.
        labels.propose(item, verdict.verdict)
        refusal = labels.index_refusal(item)
        if holds:
            item.index_status, item.index_reason, item.chunk_count = "held", "; ".join(reviewed.get("reasons") or [])[:2000], 0
        elif refusal is not None:
            # MVP-16-A2: no confirmed label, no ingest. The retrieval document is
            # still written, so confirming the label indexes it without re-extracting.
            item.index_status, item.index_reason, item.chunk_count = refusal[0], refusal[1], 0
        elif item.index_status in ("unsupported", "held"):
            # An earlier run's verdict no longer holds (a re-extract found text, a
            # release cleared the hold): this run decides, so it is indexed now.
            item.index_status, item.index_reason = "pending", ""
        session.commit()
        status = item.index_status
        effective = "held" if holds else reviewed.get("verdict", "clear")
    if status in (labels.AWAITING_LABEL, labels.SAMPLE):
        # The retrieval document is already kept beside the bytes, so confirming
        # the label indexes it without re-extracting.
        with session_scope() as session:
            reason = session.get(LibraryItem, item_id).index_reason
        return effective, reason
    if status in ("unsupported", "held"):
        with session_scope() as session:
            item = session.get(LibraryItem, item_id)
            reason = item.index_reason
        return effective, ("held: " + reason) if status == "held" else reason
    return effective, _embed_noting(item_id, unread)


def _embed_noting(item_id: str, unread: list[tuple[str, str]]) -> str:
    """Embed, and when it is indexed say which pictures in it no parser read (IDX-A2)."""
    note = embed(item_id)
    words = _unread_words(unread)
    if words:
        with session_scope() as session:
            item = session.get(LibraryItem, item_id)
            if item is not None and item.index_status == "indexed":
                item.index_reason = words[:2000]
                session.commit()
                note = f"{note}; {words}"
    return note


def reindex(item_id: str) -> str:
    """Embed the item's kept retrieval document again, noting its unread pictures; no re-extract."""
    with session_scope() as session:
        item = session.get(LibraryItem, item_id)
    unread = _unread_pictures(item, _current_results(item_id, exclude=set())) if item is not None else []
    return _embed_noting(item_id, unread)


#: Reasons an earlier release left on an item whose index was owed to a missing store.
_OWED = ("pending", BLOCKED)
_retry_lock = threading.Lock()


def index_blocked(*, limit: int = 500) -> dict[str, Any]:
    """Index every item whose pipeline finished and whose index is still owed (BLK-A4).

    Runs after every upload and re-extraction, and on the library's schedule, so an
    item blocked by a missing or read-only store is indexed once the store works,
    with no restart and nobody re-uploading. Held and unlabelled items stay as the
    gates left them (``embed`` applies both).
    """
    found = rag_store_status()
    with session_scope() as session:
        ids = [
            r.id for r in session.query(LibraryItem)
            .filter(LibraryItem.deleted_at.is_(None), LibraryItem.index_status.in_(_OWED),
                    LibraryItem.pipeline_state.in_(("done", "partial")))
            .order_by(LibraryItem.updated_at)
            .limit(limit)
            .all()
        ]
    if found.store is None:
        return {"indexed": 0, "owed": len(ids), "blocked": found.blocked_reason()}
    if not _retry_lock.acquire(blocking=False):
        return {"indexed": 0, "owed": len(ids), "blocked": "", "skipped": "another pass is running"}
    indexed = 0
    try:
        for item_id in ids:
            try:
                reindex(item_id)
            except Exception:  # noqa: BLE001 - one item's failure is that item's
                log.exception("library: re-indexing %s failed", item_id)
                continue
            with session_scope() as session:
                item = session.get(LibraryItem, item_id)
                indexed += int(item is not None and item.index_status == "indexed")
    finally:
        _retry_lock.release()
    return {"indexed": indexed, "owed": len(ids) - indexed, "blocked": ""}


def _owed_elsewhere(item_id: str) -> bool:
    with session_scope() as session:
        return session.query(LibraryItem.id).filter(
            LibraryItem.id != item_id, LibraryItem.deleted_at.is_(None), LibraryItem.index_status.in_(_OWED),
            LibraryItem.pipeline_state.in_(("done", "partial"))).first() is not None


CARD_HEADING = "About this file"
NO_VISUAL_PARSER = "no visual parser on this install reads pictures"


def _is_picture(name: str) -> bool:
    return _mime_for(PurePosixPath(name or "").name).startswith("image/")


def _unread_pictures(item: LibraryItem, done: list[_Done]) -> list[tuple[str, str]]:
    """The pictures in the item no extractor turned into text: ``(member, why)``.

    A picture is the item itself when it is an image, and every image member a
    container's extractor unpacked (a slide deck's media, a PDF's figures). It is
    read when some extractor gave it retrieval text; the reason a visual parser
    gives for not reading one (``metadata.reading.unread_reason``) is kept.
    """
    read: set[str] = set()
    why: dict[str, str] = {}
    members: list[str] = [""] if _is_picture(item.file_name) else []
    for d in done:
        if d.member and _is_picture(d.member) and d.member not in members:
            members.append(d.member)
        if "rag" in (set(d.manifest.tags) | set(d.result.tags)) - set(d.result.drop_tags) and any(
                t.text.strip() for t in d.result.text):
            read.add(d.member)
        reading = (d.result.metadata or {}).get("reading")
        if isinstance(reading, dict) and reading.get("unread_reason"):
            why.setdefault(d.member, str(reading["unread_reason"]))
    return [(m, why.get(m, NO_VISUAL_PARSER)) for m in members if m not in read]


def _unread_words(unread: list[tuple[str, str]]) -> str:
    if not unread:
        return ""
    if len(unread) == 1 and not unread[0][0]:
        return f"indexed by its name only: {unread[0][1]}"
    reasons = sorted({w for _, w in unread})
    n = len(unread)
    return f"{n} picture{'' if n == 1 else 's'} in it not read: " + "; ".join(reasons)


def _card(item: LibraryItem, done: list[_Done]) -> str:
    """The item as words: title, file name, collection, folder, tags, description, kind."""
    attrs = dict(item.attributes or {})
    caption = attrs.get("caption")
    description = str(attrs.get("description") or "") or (
        str(caption.get("text") or "") if isinstance(caption, dict) else str(caption or ""))
    labels = [str(x) for x in (item.placement or {}).get("labels") or [] if x]
    kinds = [d.result.summary for d in done if not d.member and d.result.summary]
    lines = [
        ("Title", item.title or ""),
        ("File", item.file_name or ""),
        ("Collection", item.collection or ""),
        ("Folder", " / ".join(labels)),
        ("Tags", ", ".join(str(t) for t in item.tags or [] if t)),
        ("Description", description),
        ("Kind", "; ".join(dict.fromkeys(kinds))),
    ]
    return "\n".join(f"{k}: {' '.join(v.split())}" for k, v in lines if v and v.strip())


def _index_stage_status(item_id: str, note: str) -> tuple[str, str]:
    """The indexed stage's status from where the item ended (#1954): ``done`` only when it is searchable."""
    with session_scope() as session:
        item = session.get(LibraryItem, item_id)
        status = item.index_status if item is not None else ""
        reason = (item.index_reason if item is not None else "") or note or ""
    if status == "indexed":
        return "done", note
    if status == "held":
        return "held", note
    if status == BLOCKED:
        return BLOCKED, f"not searchable yet: {reason}" if reason else "not searchable yet"
    if status in ("pending", "awaiting-label"):  # owed: retrieval comes back, or a person confirms the label
        return "pending", f"not searchable yet: {reason}" if reason else "not searchable yet"
    return "skipped", f"not searchable: {reason or 'nothing to index'}"


def reindex_after_release(item_id: str) -> str:
    """A released item held before its retrieval document was kept: re-extract it, as the system."""
    with session_scope() as session:
        item = session.get(LibraryItem, item_id)
        caller = Caller(principal=item.owner, site=item.site, surface="ec-release")
        job = new_job(session, caller, item.file_name, item.size, kind="reextract", item_id=item.id,
                      options={"extractors": [], "stale_only": False, "reason": "ec-release"})
        session.commit()
        job_id = job.id
    submit(process, item_id, job_id)
    return "released; re-extracting to index it"


def refresh_index(item_id: str) -> str:
    """Rewrite and re-embed the retrieval document from the current results, without re-extracting.

    For a change made beside the extraction (a person's corrected description): the export-control
    hook and the label gate run again exactly as after an extraction.
    """
    done = _current_results(item_id, exclude=set())
    recognised = _current_recognised(item_id, exclude=set())
    _verdict, note = _index_stage(item_id, done, recognised)
    return note


IMAGE_EXTRACTOR = "core.extract.image"


def unread_images(caller: Caller, *, limit: int = 500) -> list[dict[str, Any]]:
    """The caller's filed pictures the installed image reader has not read (filed before it, or by an older one)."""
    from axiom.extensions.builtins.library.extract.registry import get

    reg = get(IMAGE_EXTRACTOR)
    if reg is None:
        return []
    have = reg.manifest.version
    extensions = tuple(reg.manifest.match.extensions)
    out: list[dict[str, Any]] = []
    with session_scope() as session:
        items = (
            session.query(LibraryItem)
            .filter(LibraryItem.site == caller.site, LibraryItem.owner == caller.principal, LibraryItem.deleted_at.is_(None))
            .order_by(LibraryItem.created_at)
            .all()
        )
        read_by = {
            r.item_id: r.version
            for r in session.query(LibraryExtraction).filter(
                LibraryExtraction.extractor == IMAGE_EXTRACTOR, LibraryExtraction.member == "",
                LibraryExtraction.current.is_(True),
            ).all()
        }
        for item in items:
            if not item.file_name.lower().endswith(extensions) or read_by.get(item.id) == have:
                continue
            out.append({"id": item.id, "file_name": item.file_name, "title": item.title,
                        "read_by": f"{IMAGE_EXTRACTOR}@{read_by[item.id]}" if item.id in read_by else None,
                        "will_read_with": f"{IMAGE_EXTRACTOR}@{have}"})
            if len(out) >= limit:
                break
    return out


def read_images(caller: Caller, *, apply: bool = False, limit: int = 500) -> dict[str, Any]:
    """Read already-filed pictures with the installed image reader. Dry run unless ``apply``."""
    items = unread_images(caller, limit=limit)
    if not apply:
        return {"dry_run": True, "items": items, "started": [],
                "next": "run again with apply to read these" if items else "every picture you filed has been read"}
    started = []
    for it in items:
        job = start_reextract(caller, it["id"], extractors=[IMAGE_EXTRACTOR], kind="reextract")
        started.append({"id": it["id"], "file_name": it["file_name"], "job_id": job["id"]})
    return {"dry_run": False, "items": items, "started": started}


def _rag_document(texts: list[tuple[str, str, str]]) -> str:
    if len(texts) == 1 and not texts[0][0]:
        return texts[0][1]
    parts = []
    for heading, text, _member in texts:
        parts.append((f"## {heading}\n\n" if heading else "") + text.strip())
    return "\n\n".join(parts)


def embed(item_id: str) -> str:
    """Embed the item's retrieval document (bronze-derived ``rag.md``) into its corpus."""
    from axiom.extensions.builtins.data_platform.bronze import BronzeWriteResult
    from axiom.extensions.builtins.data_platform.contracts import FetchedItem
    from axiom.rag.ingest_router import Disposition

    with session_scope() as session:
        item = session.get(LibraryItem, item_id)
        doc = derived_dir(item) / "rag.md"
        if (item.ec or {}).get("verdict") == "held":
            return "held"
        from axiom.extensions.builtins.library import labels

        refusal = labels.index_refusal(item)
        if refusal is not None:
            item.index_status, item.index_reason, item.chunk_count = refusal[0], refusal[1], 0
            session.commit()
            return item.index_reason
        if not doc.exists():
            item.index_status, item.index_reason = "pending", "no retrieval document yet; re-extract"
            session.commit()
            return item.index_reason
        found = rag_store_status()
        store_ = found.store
        if store_ is None:
            # The pipeline is done; the index cannot run until the store does (BLK-A1, BLK-A2).
            item.index_status, item.index_reason, item.chunk_count = BLOCKED, found.blocked_reason()[:2000], 0
            session.commit()
            return item.index_reason
        text_sha = hashlib.sha256(doc.read_bytes()).hexdigest()
        fetched = FetchedItem(
            source_name=SOURCE_NAME, item_id=item.id, display_name=item.file_name + ".md", content=b"",
            content_type="text/markdown", size=doc.stat().st_size, modified_at=_now(), etag=text_sha,
            source_path=item.source_path,
            extra={"site": item.site, "owner": item.owner, "visibility": item.visibility, "sha256": item.sha256},
        )
        record = BronzeWriteResult(
            item_id=item.id, disposition=Disposition.ALLOW, tier=item.corpus, content_hash=text_sha,
            record_path=bronze_root() / item.bronze_record, content_path=doc, reason="library extraction",
            matched_rule=None, fetched_at=_now(),
        )
        from axiom.extensions.builtins.data_platform.rag_embed import embed_bronze_record

        try:
            try:
                store_.delete_document(item.source_path, corpus=item.corpus)
            except Exception:  # noqa: BLE001 - nothing to replace yet
                pass
            stats = embed_bronze_record(record, fetched, store_)
        except Exception as exc:  # noqa: BLE001 - an index failure is a status, not a lost upload
            log.warning("library: indexing %s failed: %s", item.id, exc)
            item.index_status, item.index_reason = "pending", f"indexing failed: {type(exc).__name__}"
            session.commit()
            return item.index_reason
        if stats.indexed:
            item.index_status, item.index_reason, item.chunk_count = "indexed", "", stats.chunks_created
            note = f"{stats.chunks_created} chunk(s) in {item.corpus}"
            labels.stamp(item, store_)
        elif stats.skipped_reason == "embed_failed":
            item.index_status, item.index_reason = "pending", "the embedding service did not answer; retried later"
            note = item.index_reason
        else:
            item.index_status, item.index_reason, item.chunk_count = "unsupported", stats.skipped_reason or "", 0
            note = item.index_reason
        session.commit()
        return note


# --------------------------------------------------------------------- entry points


def run_upload(caller: Caller, staged: Path, raw_name: str, job_id: str, options: dict[str, Any] | None = None,
               declared_sha256: str = "") -> Stored | None:
    stored = store(caller, staged, raw_name, job_id=job_id, options=options, declared_sha256=declared_sha256)
    if stored is None or (stored.duplicate and not stored.reextract):
        return stored
    process(stored.item["id"], job_id)
    from axiom.extensions.builtins.library.service import to_dict

    with session_scope() as session:
        stored.item = to_dict(session.get(LibraryItem, stored.item["id"]))
    return stored


def start_reextract(caller: Caller, item_id: str, *, extractors: list[str] | None = None, stale_only: bool = False,
                    kind: str = "reextract") -> dict[str, Any]:
    from axiom.extensions.builtins.library.service import NotFound, _visible

    with session_scope() as session:
        item = _visible(session, caller, item_id, verb="library.reextract")
        job = new_job(session, caller, item.file_name, item.size, kind=kind, item_id=item.id,
                      options={"extractors": extractors or [], "stale_only": stale_only})
        session.add(LibraryEvent(item_id=item.id, site=item.site, principal=caller.principal, action=kind,
                                 surface=caller.surface, detail={"job_id": job.id, "extractors": extractors or [],
                                                                 "stale_only": stale_only}, at=_now()))
        session.commit()
        out = job_json(job)
    if not item_id:
        raise NotFound(item_id)
    submit(process, item_id, out["id"], only=extractors or None, stale_only=stale_only)
    return out


def retry(caller: Caller, job_id: str) -> dict[str, Any]:
    """Re-run a job: from bronze when stored, else the person uploads again (the bytes never arrived)."""
    from axiom.extensions.builtins.library.service import NotFound

    found = get_job(caller, job_id)
    if found is None:
        raise NotFound(f"no job {job_id!r}")
    if not found["item_id"]:
        raise ValueError("this upload never reached bronze; upload the file again")
    return start_reextract(caller, found["item_id"], kind="retry")


def stale_items(caller: Caller) -> list[dict[str, Any]]:
    """Items whose current extraction is from an older extractor version than this node has."""
    from axiom.extensions.builtins.library.extract.registry import all_extractors

    versions = {n: r.manifest.version for n, r in all_extractors().items()}
    out: dict[str, dict[str, Any]] = {}
    with session_scope() as session:
        rows = (
            session.query(LibraryExtraction, LibraryItem)
            .join(LibraryItem, LibraryItem.id == LibraryExtraction.item_id)
            .filter(LibraryItem.site == caller.site, LibraryItem.deleted_at.is_(None), LibraryExtraction.current.is_(True))
            .all()
        )
        for ext, item in rows:
            have = versions.get(ext.extractor)
            if have and have != ext.version:
                e = out.setdefault(item.id, {"id": item.id, "file_name": item.file_name, "stale": []})
                e["stale"].append({"extractor": ext.extractor, "from": ext.version, "to": have})
    return list(out.values())


__all__ = [
    "STAGES",
    "Stored",
    "derived_dir",
    "embed",
    "get_job",
    "index_blocked",
    "job_json",
    "list_jobs",
    "new_job",
    "process",
    "read_images",
    "refresh_index",
    "reindex",
    "retry",
    "run_upload",
    "stale_items",
    "start_reextract",
    "unread_images",
    "store",
    "submit",
    "update_job",
]
