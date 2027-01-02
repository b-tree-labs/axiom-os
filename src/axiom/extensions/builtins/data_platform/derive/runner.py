# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The runner: the only thing that reads the change feed (ADR-20261207-1924 D4).

One pass, after conform. For each feed that has a watermark and each
registered transform whose roles the feed carries (and, where the transform
needs it, whose configuration the site has declared), the runner works out
which **chunks** of time to derive and derives them in time order:

- **what moved**: the chunks touched by change records after this transform's
  cursor. A late deposit, a corrected reading, a rebuilt day.
- **what is new**: the chunks from where the transform last stopped up to the
  watermark. Never past it.
- **what follows from a change**: after a chunk is derived, the state it hands
  forward is compared with the state saved at that boundary. If it differs,
  the next chunk is derived too, and so on until it stops differing.

Each chunk is its own transaction: the events it wrote, the events it
retired and the state it saved commit together. A transform that raises has
its chunk rolled back and the failure recorded against that chunk; the runner
moves on to the next transform and feed, and the chunk is tried again on the
next pass. It never blocks conform and never blocks another transform.

A feed with no watermark is not derived, and the report says so: nothing is
known to be complete.
"""

from __future__ import annotations

import heapq
import json
import logging
import math
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ..conformance import change_feed
from . import NotNow, Transform, TransformRegistry, store
from . import config as site_config
from .reader import Reader

log = logging.getLogger("axi.data_platform.derive")

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
#: One runner at a time: a session lock, tried and never waited for.
_LOCK_KEY = 0x6465726976657231  # "deriver1"
#: Deposits a derivation names.
_DEPOSITS_NAMED = 20


def discover(registry: TransformRegistry, *, allow: frozenset[str] | None = None) -> list[str]:
    """Register the transforms installed distributions supply, under conform's portfolio gate."""
    from ..conformance.discovery import register_discovered
    from . import TRANSFORM_GROUP

    return register_discovered(registry, allow=allow, group=TRANSFORM_GROUP)


def transforms_for(registry: Any, site: str) -> list[Transform]:
    """The transforms that may run at ``site``.

    A registry that holds per-site transforms (a kit's code, ADR-20261207-1637) is asked
    for the site, so one site's code never runs over another's feeds.
    """
    per_site = getattr(registry, "transforms_for", None)
    return list(per_site(site)) if callable(per_site) else registry.all()


def _index(at: datetime, chunk: timedelta) -> int:
    return math.floor((at - _EPOCH) / chunk)


def _start(index: int, chunk: timedelta) -> datetime:
    return _EPOCH + index * chunk


def _json(state: Any) -> Any:
    """The state as it will read back: what is saved is what is compared."""
    return json.loads(json.dumps(state, default=str, sort_keys=True))


def _feeds(cur) -> tuple[list[tuple[str, str, str, datetime]], list[dict[str, str]]]:
    """Feeds with a watermark, and feeds that changed and have none."""
    cur.execute(
        f"SELECT site, feed, source_class, complete_through FROM {change_feed.WATERMARKS_TABLE} "
        "ORDER BY site, feed, source_class"
    )
    marked = [tuple(r) for r in cur.fetchall()]
    cur.execute(
        f"""SELECT DISTINCT c.site, c.feed, c.source_class FROM {change_feed.CHANGES_TABLE} c
             WHERE NOT EXISTS (SELECT 1 FROM {change_feed.WATERMARKS_TABLE} w
                                WHERE (w.site, w.feed, w.source_class) = (c.site, c.feed, c.source_class))
             ORDER BY 1, 2, 3"""
    )
    waiting = [{"site": s, "feed": f, "source_class": c} for s, f, c in cur.fetchall()]
    return marked, waiting


def _cursor(cur, key: tuple[str, ...]) -> tuple[int, datetime | None]:
    cur.execute(
        f"SELECT last_seq, derived_through FROM {store.CURSORS_TABLE} WHERE transform = %s "
        "AND transform_version = %s AND site = %s AND feed = %s AND source_class = %s",
        key,
    )
    row = cur.fetchone()
    return (int(row[0]), row[1]) if row else (0, None)


def _save_cursor(cur, key: tuple[str, ...], last_seq: int, through: datetime | None) -> None:
    cur.execute(
        f"""INSERT INTO {store.CURSORS_TABLE}
                (transform, transform_version, site, feed, source_class, last_seq, derived_through)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (transform, transform_version, site, feed, source_class) DO UPDATE SET
                last_seq = EXCLUDED.last_seq, derived_through = EXCLUDED.derived_through,
                updated_at = now()""",
        (*key, last_seq, through),
    )


def _checkpoint(cur, key: tuple[str, ...], at: datetime) -> tuple[bool, Any]:
    cur.execute(
        f"SELECT state FROM {store.CHECKPOINTS_TABLE} WHERE transform = %s AND transform_version = %s "
        "AND site = %s AND feed = %s AND source_class = %s AND at = %s",
        (*key, at),
    )
    row = cur.fetchone()
    return (True, row[0]) if row else (False, None)


def _save_checkpoint(cur, key: tuple[str, ...], at: datetime, state: Any) -> None:
    cur.execute(
        f"""INSERT INTO {store.CHECKPOINTS_TABLE}
                (transform, transform_version, site, feed, source_class, at, state)
            VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (transform, transform_version, site, feed, source_class, at)
            DO UPDATE SET state = EXCLUDED.state""",
        (*key, at, json.dumps(state)),
    )


def _record_failure(cur, key: tuple[str, ...], chunk_start: datetime, error: str) -> None:
    cur.execute(
        f"""INSERT INTO {store.FAILURES_TABLE}
                (transform, transform_version, site, feed, source_class, chunk_start, error)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (transform, transform_version, site, feed, source_class, chunk_start)
            DO UPDATE SET error = EXCLUDED.error, failed_at = now(),
                          attempts = {store.FAILURES_TABLE}.attempts + 1""",
        (*key, chunk_start, error[:2000]),
    )


def _clear_failure(cur, key: tuple[str, ...], chunk_start: datetime) -> None:
    cur.execute(
        f"DELETE FROM {store.FAILURES_TABLE} WHERE transform = %s AND transform_version = %s "
        "AND site = %s AND feed = %s AND source_class = %s AND chunk_start = %s",
        (*key, chunk_start),
    )


def _extent_start(cur, site: str, feed: str) -> datetime | None:
    """Where the feed's data begins: readings conformed before the change feed
    existed have no record, so a transform's first pass starts at the data."""
    cur.execute(
        "SELECT min(first_ts) FROM gold.signal_catalogue WHERE site = %s AND feed = %s",
        (site, feed),
    )
    row = cur.fetchone()
    return row[0] if row else None


def _params(cfg: site_config.SiteConfig | None) -> dict[str, Any]:
    """What a transform is given: the site's parameters, and under ``_config``
    which configuration they are (so its events can say which found them)."""
    if cfg is None:
        return {}
    return {
        **cfg.params,
        "_config": {"id": cfg.id, "version": cfg.version, "approved": cfg.approved},
    }


def _derive_feed(
    conn,
    cur,
    transform: Transform,
    cfg: site_config.SiteConfig | None,
    reader: Reader,
    *,
    run_id: str,
    budget: list[int | None],
) -> dict[str, Any]:
    site, feed, source_class, mark = reader.site, reader.feed, reader.source_class, reader.limit
    key = (transform.name, transform.version, site, feed, source_class)
    chunk = transform.chunk
    last_seq, through = _cursor(cur, key)

    # -- what moved since this transform last read the feed --------------------
    dirty: set[int] = set()
    deposits: dict[int, set[str]] = {}
    seen_seq = last_seq
    first_change: datetime | None = None
    while True:
        page = change_feed.changes_since(cur, seen_seq, site=site, feed=feed, limit=1000)
        if not page:
            break
        seen_seq = page[-1].seq
        for change in page:
            if change.source_class != source_class:
                continue
            if first_change is None or change.span_start < first_change:
                first_change = change.span_start
            if change.span_start >= mark:
                continue  # beyond the watermark: derived when the watermark reaches it
            last = min(change.span_end, mark - timedelta(microseconds=1))
            for i in range(_index(change.span_start, chunk), _index(last, chunk) + 1):
                dirty.add(i)
                deposits.setdefault(i, set()).update(change.deposits)

    # -- what is new: from where it stopped, up to the watermark ---------------
    begin = through
    if begin is None:
        starts = [t for t in (_extent_start(cur, site, feed), first_change) if t is not None]
        begin = min(starts) if starts else None
    todo = set(dirty)
    if begin is not None and mark > begin:
        final = _index(mark - timedelta(microseconds=1), chunk)
        todo.update(range(_index(begin, chunk), final + 1))

    report: dict[str, Any] = {
        "transform": transform.name, "version": transform.version, "site": site, "feed": feed,
        "source_class": source_class, "chunks": 0, "written": 0, "retired": 0, "failed": None,
    }  # fmt: skip
    heap = sorted(todo)
    heapq.heapify(heap)
    queued = set(heap)
    stopped_at: int | None = None
    while heap:
        if budget[0] is not None and budget[0] <= 0:
            stopped_at = heap[0]
            report["stopped"] = "the pass's chunk budget was reached; the next pass goes on"
            break
        i = heapq.heappop(heap)
        start = _start(i, chunk)
        end = min(start + chunk, mark)
        full = start + chunk <= mark
        _, state_in = _checkpoint(cur, key, start)
        try:
            with conn.transaction():
                events, state_out = transform.derive(reader, start, end, state_in, _params(cfg))
                events = list(events)
                state_out = _json(state_out)
                counts = store.replace_chunk(
                    cur, site=site, subject=feed, source_class=source_class,
                    transform=transform.name, version=transform.version, family=transform.family,
                    start=start, end=end, events=events, still_running_is_open=end >= mark,
                    provisional=not (cfg.approved if cfg else True),
                    derivation={
                        "transform": transform.name, "version": transform.version,
                        "span": [start.isoformat(), end.isoformat()], "read_from": "silver",
                        "deposits": sorted(deposits.get(i, ()))[:_DEPOSITS_NAMED],
                        "config": {"id": cfg.id, "version": cfg.version, "approved": cfg.approved}
                        if cfg else None,
                    },
                    run_id=run_id,
                )  # fmt: skip
                if full:
                    held, saved = _checkpoint(cur, key, start + chunk)
                    _save_checkpoint(cur, key, start + chunk, state_out)
                    follows = i + 1
                    # An event this chunk leaves running is the next chunk's to end,
                    # even when what is handed forward did not change.
                    running = any(ev.end is None for ev in events)
                    if (not held or saved != state_out or running) and follows not in queued:
                        if _start(follows, chunk) < mark:
                            # What this chunk hands forward changed: the next one is derived too.
                            heapq.heappush(heap, follows)
                            queued.add(follows)
                _clear_failure(cur, key, start)
        except NotNow as wait:
            # Its chunk is left for the next pass. Waiting is not a failure.
            report["waiting"] = str(wait) or "the transform asked to run later"
            stopped_at = i
            break
        except Exception as exc:  # noqa: BLE001 - a transform's failure is recorded, never raised
            log.warning(
                "derive: %s on %s/%s chunk %s failed: %s", transform.name, site, feed, start, exc
            )
            _record_failure(cur, key, start, f"{type(exc).__name__}: {exc}")
            conn.commit()
            report["failed"] = {
                "chunk_start": start.isoformat(),
                "error": f"{type(exc).__name__}: {exc}",
            }
            stopped_at = i
            break
        conn.commit()
        report["chunks"] += 1
        report["written"] += counts["written"]
        report["retired"] += counts["retired"]
        if budget[0] is not None:
            budget[0] -= 1

    # -- the cursor ------------------------------------------------------------
    # Chunks are derived in time order, so everything before `stopped_at` is done.
    done_through = mark if stopped_at is None else _start(stopped_at, chunk)
    if not todo and through is None:
        done_through = None  # nothing to derive yet, and nothing derived before
    old_work_left = stopped_at is not None and through is not None and done_through < through
    new_through = through if old_work_left else done_through
    # The feed position moves only when every chunk a change touched is done;
    # otherwise the same changes are read again next pass.
    _save_cursor(cur, key, last_seq if old_work_left else seen_seq, new_through)
    conn.commit()
    report["derived_through"] = new_through.isoformat() if new_through else None
    return report


def run_derive(
    *,
    dsn: str,
    state_dir: Path | str | None = None,
    registry: TransformRegistry | None = None,
    connect: Any | None = None,
    allow: frozenset[str] | None = None,
    max_chunks: int | None = None,
    run_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run one derive pass and return what it did.

    ``registry`` overrides entry-point discovery (a test supplies its own
    transforms). ``max_chunks`` bounds the pass: a replay of years of history
    is spread over passes rather than holding the lane.
    """
    if connect is None:
        import psycopg

        connect = psycopg.connect
    run_id = run_id or uuid.uuid4().hex
    report: dict[str, Any] = {"run_id": run_id, "ran": False, "feeds": []}
    if registry is None:
        registry = TransformRegistry()
        report["distributions_loaded"] = discover(registry, allow=allow)
    configs, unreadable = site_config.load_declared(state_dir)
    report["unreadable"] = unreadable
    conn = connect(dsn)
    try:
        with conn.cursor() as cur:
            if not change_feed.is_present(cur):
                conn.rollback()
                report["why"] = "there is no change feed: conform has not run with derive_stage on"
                return report
            cur.execute("SELECT pg_try_advisory_lock(%s)", (_LOCK_KEY,))
            if not cur.fetchone()[0]:
                conn.rollback()
                report["why"] = "another derive pass is running"
                return report
            try:
                if not store.is_present(cur):
                    store.ensure_schema(cur)
                conn.commit()
                # Silence is found by the clock, not in a chunk of readings: a
                # feed that sends nothing changes nothing and moves no watermark.
                from . import silence

                try:
                    with conn.transaction():
                        report["silence"] = silence.record(
                            cur, configs, now=now or datetime.now(UTC), run_id=run_id
                        )
                except Exception as exc:  # noqa: BLE001 - reported, and the transforms still run
                    log.warning("derive: the silence check failed: %s", exc)
                    report["silence"] = {"failed": f"{type(exc).__name__}: {exc}"}
                conn.commit()
                marked, waiting = _feeds(cur)
                report["waiting_for_watermark"] = waiting
                report["not_configured"] = []
                budget: list[int | None] = [max_chunks]
                # Behind the ``kit_code`` flag: each site's applied kit transforms, in a
                # sandbox of their own, run for that site's feeds only
                # (ADR-20261207-1637). Off, the registry is the one above.
                from ..kit import node_code

                with node_code.for_derive(
                    cur, registry, sites=frozenset(site for site, *_ in marked)
                ) as (held, kit_code):
                    for site, feed, source_class, mark in marked:
                        reader = Reader(
                            cur, site=site, feed=feed, source_class=source_class, limit=mark
                        )
                        carried = reader.roles()
                        for transform in transforms_for(held, site):
                            if not all(role in carried for role in transform.roles):
                                continue
                            cfg = configs.get((site, transform.name))
                            if cfg is None and transform.needs_config:
                                report["not_configured"].append(
                                    {"site": site, "feed": feed, "transform": transform.name}
                                )
                                continue
                            report["feeds"].append(
                                _derive_feed(
                                    conn, cur, transform, cfg, reader, run_id=run_id, budget=budget
                                )
                            )
                if kit_code is not None:
                    report["kit_code"] = kit_code
                report["ran"] = True
            finally:
                conn.rollback()
                cur.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_KEY,))
                conn.commit()
    finally:
        conn.close()
    return report


__all__ = ["discover", "run_derive"]
