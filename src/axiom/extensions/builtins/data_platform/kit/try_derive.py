# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A kit's transforms on its author's machine: a dry run over the samples.

``kit-try`` runs each transform in ``transforms/*.py`` the way a node's derive stage
calls it (ADR-20261207-1637): in the kit's sandbox, through a reader lent for one call
and held to one feed, chunk by chunk in time order, with the state one chunk returns
handed to the next. It reports the events the transform would make. Nothing is written:
events exist only on a node, where the derive stage keeps them, retires them and records
which run made them.

Two things differ from a node, and the report says neither is a failure. The samples are
taken whole, so there is no watermark to wait for: the walk goes from the feed's first
reading to its last. And a site's declared configuration is not here, so a transform
is given no parameters; a kit's transform carries its own thresholds.

A transform that raises stops the try, naming its file and the chunk: a node would
record the same failure against that chunk on every pass.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

from ..conformance import catalogue
from ..derive import NotNow, Transform, TransformError
from ..derive.reader import Reader
from ..derive.runner import _index, _json, _start
from . import node_code, sandboxed
from .medallion import connect
from .project import KitError, KitProject
from .runner import feed_spans

#: The most chunks one transform is walked over one feed. A sample that long is a
#: history, and a history is derived on a node.
MAX_CHUNKS = 2000
#: Events shown per transform and feed.
SAMPLE = 5


class _Found(list):
    """The kit's transforms, each remembering the file that registered it."""

    files: dict[str, str]


@contextmanager
def open_transforms(project: KitProject) -> Iterator[list[Transform]]:
    """The kit's transforms, live for the ``with`` block. Empty when it ships none.

    ``conform/`` is loaded into the same sandbox, as on a node, so a transform may
    import what the kit's normalizers share with it.
    """
    holder: dict[str, Any] = {}
    said: list[dict[str, Any]] = []
    found = _Found()
    found.files = {}
    folder = project.folder("transforms")
    if not folder.is_dir() or not any(p for p in folder.glob("*.py") if not p.name.startswith("_")):
        yield found
        return
    with sandboxed.open_code(
        project.folder("conform"),
        also=folder,
        label=project.role,
        offered=node_code.lends(holder),
        transforms=said,
        registered_in=found.files,
    ):
        for one in said:
            where = found.files.get(str(one.get("name")), "")
            try:
                found.append(node_code.as_transform(one, holder))
            except TransformError as exc:
                raise KitError(
                    f"transforms/{where}: the transform is not one a node can run: {exc}"
                ) from None
        yield found


def _shown(event: Any) -> dict[str, Any]:
    return {
        "start": event.start.isoformat(),
        "end": None if event.end is None else event.end.isoformat(),
        "kind": event.kind,
        "label": event.label,
    }


def walk(
    transform: Transform,
    reader: Any,
    first: datetime,
    last: datetime,
    *,
    file: str = "",
    max_chunks: int = MAX_CHUNKS,
) -> dict[str, Any]:
    """Run ``transform`` over the readings from ``first`` to ``last``. Writes nothing.

    An event is known by its start and kind, as in the node's store, so one a chunk
    leaves running and a later chunk ends is counted once.
    """
    chunk = transform.chunk
    out: dict[str, Any] = {
        "transform": transform.name, "version": transform.version, "family": transform.family,
        "feed": reader.feed, "source_class": reader.source_class, "chunks": 0,
    }  # fmt: skip
    events: dict[tuple[datetime, str], Any] = {}
    state: Any = None
    for i in range(_index(first, chunk), _index(last, chunk) + 1):
        if out["chunks"] >= max_chunks:
            out["stopped"] = (
                f"stopped after {max_chunks} chunks; a node derives the rest of a history"
            )
            break
        start = _start(i, chunk)
        end = min(start + chunk, reader.limit)
        try:
            made, state = transform.derive(reader, start, end, state, {})
            made = list(made)
            state = _json(state)
        except NotNow as wait:
            out["waiting"] = str(wait) or "the transform asked to run later"
            break
        except Exception as exc:  # noqa: BLE001 - reported under the kit's own file
            raise KitError(
                f"transforms/{file or '*.py'}: {transform.name} failed on the chunk starting "
                f"{start.isoformat()}: {type(exc).__name__}: {exc}"
            ) from None
        for event in made:
            events[(event.start, event.kind)] = event
        out["chunks"] += 1
    ordered = sorted(events.values(), key=lambda e: (e.start, e.kind))
    out["events"] = len(ordered)
    out["sample"] = [_shown(e) for e in ordered[:SAMPLE]]
    return out


def dry_run(
    found: Iterable[Transform],
    readers: Iterable[Any],
    *,
    extent: Callable[[Any], tuple[datetime, datetime] | None],
    max_chunks: int = MAX_CHUNKS,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """``(what each transform made on each feed, transforms no feed could run)``."""
    found = list(found)
    files = getattr(found, "files", {})
    readers = list(readers)
    ran: list[dict[str, Any]] = []
    idle: list[dict[str, str]] = []
    for transform in found:
        carried_by = [r for r in readers if all(role in r.roles() for role in transform.roles)]
        if not carried_by:
            have = {role for r in readers for role in r.roles()}
            missing = [role for role in transform.roles if role not in have] or list(
                transform.roles
            )
            idle.append(
                {
                    "transform": transform.name,
                    "why": "no feed in the samples has a channel with the role"
                    f"{'s' if len(missing) > 1 else ''} {', '.join(missing)}. "
                    "Give a channel that role in silver/roles.toml",
                }
            )
            continue
        for reader in carried_by:
            span = extent(reader)
            if span is None:
                continue
            ran.append(
                walk(
                    transform,
                    reader,
                    span[0],
                    span[1],
                    file=files.get(transform.name, ""),
                    max_chunks=max_chunks,
                )  # fmt: skip
            )
    return ran, idle


def try_transforms(project: KitProject, d: str) -> dict[str, Any] | None:
    """The kit's transforms over what ``kit-try`` just conformed. None when it ships none."""
    with open_transforms(project) as found:
        if not found:
            return None
        with connect(d) as conn, conn.cursor() as cur:
            # Roles reach a transform through the catalogue, as on a node; kit-try has
            # just set them on the sample rows, so the catalogue is rebuilt from those.
            catalogue.rebuild(cur, project.tenant)
            spans = feed_spans(cur, project.tenant)
            readers = [
                Reader(
                    cur,
                    site=project.tenant,
                    feed=feed,
                    source_class=cls,
                    limit=hi + timedelta(microseconds=1),
                )  # fmt: skip
                for (feed, cls), (_, hi) in spans.items()
            ]
            ran, idle = dry_run(
                found, readers, extent=lambda r: spans.get((r.feed, r.source_class))
            )
    return {
        "transforms": [t.name for t in found],
        "ran": ran,
        "idle": idle,
        "written": 0,
        "note": "a dry run: these are the events a node would derive; none was written",
    }


__all__ = ["MAX_CHUNKS", "SAMPLE", "dry_run", "open_transforms", "try_transforms", "walk"]
