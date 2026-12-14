# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The change feed: conform records what it changed (ADR-20261207-1924 D1, D10).

The derive stage runs after conform, and it needs to know what moved: which
feed, over what span of time, from which deposits. Two cheaper answers are
both wrong. Scanning silver for "newer than last time" misses a late deposit,
which writes old timestamps. A callback is lost when its listener is down.
So conform appends a durable, ordered **change record** and a transform that
fails is behind, not lost.

One record per feed per conform run (D10), covering the span that run changed
and naming its deposits. A long run commits at checkpoints, so its record is
written at the first checkpoint that changed the feed and widened in place at
each later one: the record is always exactly what has been committed, because
it is written in the same transaction as the readings. Two spans further apart
than :data:`SPAN_GAP` are two records, so nothing between them is derived
again.

## Order

``seq`` orders the feed. A reader keeps the last ``seq`` it passed and asks
for what is after it (:func:`changes_since`). A record that is widened takes a
new ``seq``, so a reader that had passed it sees it again; deriving a span
twice is safe, because a transform's output replaces by span (D5).

A sequence value is taken when the row is written, not when it commits, so two
passes could otherwise commit out of ``seq`` order and a reader would step
over the later one. :meth:`ChangeFeed.persist` therefore takes a transaction
lock just before it writes, and the caller commits straight after: commit
order is ``seq`` order.

## The watermark (D3)

Each feed carries the instant up to which its data is known to be complete.
Only the source knows that, so only the source says it: a normalizer stamps
``_complete_through`` on a row it emits (a whole-day file stamps the end of
its day; a relay stamps the end of the contiguous run of batches it has
delivered). Conform keeps the furthest instant declared, per feed, in
:data:`WATERMARKS_TABLE`, in the same transaction as the readings. It never
moves back, and the newest timestamp seen is never used as one: a feed whose
source declares nothing has no watermark, and nothing is derived from it
until one is declared.

A declaration counts whether or not its row changed anything: the same
readings delivered again, this time as a whole day, complete the day.

## Off by default

Behind the ``derive_stage`` flag. With it off, conform creates nothing here
and does exactly what it did before.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

FLAG = "derive_stage"
FLAG_ENV = "AXIOM_FLAG_DERIVE_STAGE"

CHANGES_SCHEMA = "data_platform"
CHANGES_TABLE = f"{CHANGES_SCHEMA}.conform_changes"
CHANGES_SEQ = f"{CHANGES_SCHEMA}.conform_changes_seq"
#: Per feed, the instant it is complete through. (Conform's per-file read
#: positions, in ``watermarks.py``, are offsets and are to be renamed.)
WATERMARKS_TABLE = f"{CHANGES_SCHEMA}.feed_watermarks"

#: Two changed stretches of one feed further apart than this are two records.
SPAN_GAP = timedelta(hours=1)
#: Deposits a record names. Beyond it they are counted, not named: bronze
#: holds every deposit, and a record that lists ten thousand files is a table.
DEPOSITS_NAMED = 50
#: The transaction lock that makes commit order ``seq`` order.
_LOCK_KEY = 0x636F6E6663686773  # "confchgs"

_DDL = (
    f"CREATE SCHEMA IF NOT EXISTS {CHANGES_SCHEMA}",
    f"CREATE SEQUENCE IF NOT EXISTS {CHANGES_SEQ}",
    f"""CREATE TABLE IF NOT EXISTS {CHANGES_TABLE} (
        seq bigint NOT NULL DEFAULT nextval('{CHANGES_SEQ}'),
        run_id text NOT NULL,
        site text NOT NULL,
        feed text NOT NULL,
        source_class text NOT NULL,
        span_no integer NOT NULL,
        span_start timestamptz NOT NULL,
        span_end timestamptz NOT NULL,
        rows bigint NOT NULL,
        deposits text[] NOT NULL DEFAULT '{{}}',
        deposit_count integer NOT NULL DEFAULT 0,
        conform_versions text[] NOT NULL DEFAULT '{{}}',
        recorded_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (run_id, site, feed, source_class, span_no)
    )""",
    f"CREATE UNIQUE INDEX IF NOT EXISTS conform_changes_seq_idx ON {CHANGES_TABLE} (seq)",
    f"CREATE INDEX IF NOT EXISTS conform_changes_feed_idx ON {CHANGES_TABLE} (site, feed, seq)",
    f"""CREATE TABLE IF NOT EXISTS {WATERMARKS_TABLE} (
        site text NOT NULL,
        feed text NOT NULL,
        source_class text NOT NULL,
        complete_through timestamptz NOT NULL,
        run_id text NOT NULL,
        updated_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (site, feed, source_class)
    )""",
)

_ADVANCE = f"""INSERT INTO {WATERMARKS_TABLE} (site, feed, source_class, complete_through, run_id)
VALUES (%s, %s, %s, %s, %s)
ON CONFLICT (site, feed, source_class) DO UPDATE SET
    complete_through = EXCLUDED.complete_through, run_id = EXCLUDED.run_id, updated_at = now()
WHERE {WATERMARKS_TABLE}.complete_through < EXCLUDED.complete_through"""

_COLUMNS = (
    "seq, run_id, site, feed, source_class, span_start, span_end, rows, "
    "deposits, deposit_count, conform_versions, recorded_at"
)

_UPSERT = f"""INSERT INTO {CHANGES_TABLE}
    (run_id, site, feed, source_class, span_no, span_start, span_end, rows,
     deposits, deposit_count, conform_versions)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (run_id, site, feed, source_class, span_no) DO UPDATE SET
    seq = nextval('{CHANGES_SEQ}'),
    span_start = EXCLUDED.span_start,
    span_end = EXCLUDED.span_end,
    rows = EXCLUDED.rows,
    deposits = EXCLUDED.deposits,
    deposit_count = EXCLUDED.deposit_count,
    conform_versions = EXCLUDED.conform_versions,
    recorded_at = now()"""

_DELETE = (
    f"DELETE FROM {CHANGES_TABLE} WHERE run_id = %s AND site = %s AND feed = %s "
    "AND source_class = %s AND span_no = %s"
)


def enabled() -> bool:
    """Whether conform writes the change feed (the ``derive_stage`` flag; off by default)."""
    try:
        from axiom.extensions.builtins.flags.service import FlagService, env_override

        pinned = env_override(FLAG)
        if pinned is not None:
            return pinned == "on"
        return bool(FlagService().is_enabled(FLAG))
    except Exception:  # noqa: BLE001 - an unreadable flag store leaves the stage off
        return False


def ensure_schema(cur) -> None:
    for stmt in _DDL:
        cur.execute(stmt)


def is_present(cur) -> bool:
    cur.execute(
        "SELECT to_regclass(%s) IS NOT NULL AND to_regclass(%s) IS NOT NULL",
        (CHANGES_TABLE, WATERMARKS_TABLE),
    )
    return bool(cur.fetchone()[0])


def watermark_of(cur, site: str, feed: str, source_class: str = "measured") -> datetime | None:
    """The instant this feed is complete through, or None when its source has declared none."""
    cur.execute(
        f"SELECT complete_through FROM {WATERMARKS_TABLE} "
        "WHERE site = %s AND feed = %s AND source_class = %s",
        (site, feed, source_class),
    )
    row = cur.fetchone()
    return row[0] if row else None


@dataclass(frozen=True)
class Change:
    """One change record: what one conform run changed in one feed."""

    seq: int
    run_id: str
    site: str
    feed: str
    source_class: str
    span_start: datetime
    span_end: datetime
    rows: int
    deposits: tuple[str, ...]
    deposit_count: int
    conform_versions: tuple[str, ...]
    recorded_at: datetime = field(compare=False)


def changes_since(
    cur, after: int = 0, *, limit: int = 1000, site: str | None = None, feed: str | None = None
) -> list[Change]:
    """The records after ``after``, in feed order, at most ``limit`` of them."""
    where, params = ["seq > %s"], [int(after)]
    if site is not None:
        where.append("site = %s")
        params.append(site)
    if feed is not None:
        where.append("feed = %s")
        params.append(feed)
    params.append(max(1, int(limit)))
    cur.execute(
        f"SELECT {_COLUMNS} FROM {CHANGES_TABLE} WHERE {' AND '.join(where)} ORDER BY seq LIMIT %s",
        params,
    )
    return [
        Change(
            r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], tuple(r[8]), r[9], tuple(r[10]), r[11]
        )
        for r in cur.fetchall()
    ]


class _Span:
    __slots__ = ("no", "start", "end", "rows", "deposits", "versions", "dirty")

    def __init__(self, no: int, at: datetime) -> None:
        self.no, self.start, self.end, self.rows = no, at, at, 0
        self.deposits: set[str] = set()
        self.versions: set[str] = set()
        self.dirty = True

    def near(self, at: datetime, gap: timedelta) -> bool:
        return self.start - gap <= at <= self.end + gap

    def absorb(self, other: _Span) -> None:
        self.start, self.end = min(self.start, other.start), max(self.end, other.end)
        self.rows += other.rows
        self.deposits |= other.deposits
        self.versions |= other.versions
        self.dirty = True


class ChangeFeed:
    """What one conform run changed, gathered a row at a time and written at
    each checkpoint.

    :meth:`note` is called with every row the database actually changed (an
    insert, or a replacement that differs); a row written identically is not a
    change and never reaches it. :meth:`persist` writes the run's records as
    they now stand, in the caller's transaction, and must be the last write
    before the commit (see "Order" in the module).
    """

    def __init__(self, cur, *, run_id: str | None = None, gap: timedelta = SPAN_GAP) -> None:
        from .runner import _instant

        # Only when absent: even a no-op CREATE INDEX IF NOT EXISTS takes a lock,
        # and every pass would queue behind every other for nothing.
        if not is_present(cur):
            ensure_schema(cur)
        self._cur = cur
        self._instant = _instant
        self.run_id = run_id or uuid.uuid4().hex
        self.gap = gap
        self._spans: dict[tuple[str, str, str], list[_Span]] = {}
        self._next_no: dict[tuple[str, str, str], int] = {}
        self._gone: list[tuple[tuple[str, str, str], int]] = []
        self._written: set[tuple[tuple[str, str, str], int]] = set()
        self._last: dict[tuple[str, str, str], _Span] = {}
        self._complete: dict[tuple[str, str, str], datetime] = {}
        self._complete_dirty: set[tuple[str, str, str]] = set()
        self.unstamped = 0
        self.rows = 0

    def saw(self, row: dict[str, Any]) -> None:
        """Called with every row on its way in, changed or not: a row may
        declare that its feed is complete through an instant."""
        declared = row.get("_complete_through")
        if declared is None:
            return
        through = self._instant(declared)
        if not isinstance(through, datetime):
            return
        key = (
            str(row.get("site") or ""),
            str(row.get("feed") or ""),
            str(row.get("source_class") or "measured"),
        )
        held = self._complete.get(key)
        if held is None or through > held:
            self._complete[key] = through
            self._complete_dirty.add(key)

    def note(self, row: dict[str, Any]) -> None:
        at = self._instant(row.get("ts"))
        if not isinstance(at, datetime):
            # No instant anything could derive over. The database judged the
            # row; the feed only says where in time something changed.
            self.unstamped += 1
            return
        key = (
            str(row.get("site") or ""),
            str(row.get("feed") or ""),
            str(row.get("source_class") or "measured"),
        )
        span = self._last.get(key)
        if span is None or not span.near(at, self.gap):
            span = self._place(key, at)
        if at < span.start:
            span.start = at
            span = self._join(key, span)
        elif at > span.end:
            span.end = at
            span = self._join(key, span)
        span.rows += 1
        span.dirty = True
        self.rows += 1
        deposit = row.get("_deposit")
        if deposit:
            span.deposits.add(str(deposit))
        version = row.get("conform_version")
        if version:
            span.versions.add(str(version))

    def _place(self, key: tuple[str, str, str], at: datetime) -> _Span:
        spans = self._spans.setdefault(key, [])
        span = next((s for s in spans if s.near(at, self.gap)), None)
        if span is None:
            no = self._next_no.get(key, 0)
            self._next_no[key] = no + 1
            span = _Span(no, at)
            spans.append(span)
        self._last[key] = span
        return span

    def _join(self, key: tuple[str, str, str], span: _Span) -> _Span:
        """A span that grew may now reach a neighbour: they are one stretch.

        Returns the span that remains, which is the older of the two.
        """
        spans = self._spans[key]
        if len(spans) < 2:
            return span
        for other in [s for s in spans if s is not span]:
            if other.start - self.gap <= span.end and span.start <= other.end + self.gap:
                keep, drop = (span, other) if span.no < other.no else (other, span)
                keep.absorb(drop)
                spans.remove(drop)
                self._gone.append((key, drop.no))
                self._last[key] = keep
                span = keep
        return span

    def persist(self, cur=None) -> int:
        """Write the run's records as they now stand; returns how many were written."""
        cur = cur or self._cur
        dirty = [(k, s) for k, spans in self._spans.items() for s in spans if s.dirty]
        gone = [g for g in self._gone if g in self._written]
        self._gone = []
        complete = sorted(self._complete_dirty)
        self._complete_dirty = set()
        if not dirty and not gone and not complete:
            return 0
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEY,))
        for key, no in gone:
            cur.execute(_DELETE, (self.run_id, *key, no))
            self._written.discard((key, no))
        for key, span in sorted(dirty, key=lambda ks: (ks[0], ks[1].start)):
            cur.execute(
                _UPSERT,
                (
                    self.run_id,
                    *key,
                    span.no,
                    span.start,
                    span.end,
                    span.rows,
                    sorted(span.deposits)[:DEPOSITS_NAMED],
                    len(span.deposits),
                    sorted(span.versions),
                ),
            )
            span.dirty = False
            self._written.add((key, span.no))
        for key in complete:
            cur.execute(_ADVANCE, (*key, self._complete[key], self.run_id))
        return len(dirty)

    def stats(self) -> dict[str, int]:
        return {
            "records": sum(len(spans) for spans in self._spans.values()),
            "feeds": len(self._spans),
            "rows": self.rows,
        }


__all__ = [
    "CHANGES_TABLE",
    "DEPOSITS_NAMED",
    "FLAG",
    "FLAG_ENV",
    "SPAN_GAP",
    "WATERMARKS_TABLE",
    "Change",
    "ChangeFeed",
    "changes_since",
    "enabled",
    "ensure_schema",
    "is_present",
    "watermark_of",
]
