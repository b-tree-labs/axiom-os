# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The reader a transform is given (ADR-20261207-1924 D2).

A transform asks for "the conformed readings of these channels over this
span" and for the channels that carry a role. It does not know where the
readings are kept. This reader answers from the silver table; a feed whose
raw samples stay in bronze gets a reader that answers through the feed's
normalizer, with the same two questions.

Every read is bounded by ``limit``, the feed's watermark: a transform cannot
read past the instant its feed is complete through, whatever span it asks
for. Readings a quality verdict withheld (``value`` NULL) are not returned.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from datetime import datetime
from typing import Any

from ..silver_names import bind as _silver_bind

#: Rows one fetch takes from the server.
PAGE = 20_000


class Reader:
    """Conformed readings of one feed at one site, never past ``limit``."""

    def __init__(self, cur, *, site: str, feed: str, source_class: str, limit: datetime) -> None:
        self._cur = cur
        self.site, self.feed, self.source_class, self.limit = site, feed, source_class, limit
        self._roles: dict[str, tuple[str, ...]] | None = None

    def roles(self) -> dict[str, tuple[str, ...]]:
        """The feed's channels by role, from the catalogue conform keeps."""
        if self._roles is None:
            self._cur.execute(
                "SELECT role, channel FROM gold.signal_catalogue "
                "WHERE site = %s AND feed = %s AND role IS NOT NULL ORDER BY role, channel",
                (self.site, self.feed),
            )
            found: dict[str, list[str]] = {}
            for role, channel in self._cur.fetchall():
                found.setdefault(role, []).append(channel)
            self._roles = {r: tuple(c) for r, c in found.items()}
        return self._roles

    def channels(self, role: str) -> tuple[str, ...]:
        return self.roles().get(role, ())

    def _bounded(self, end: datetime) -> datetime:
        return min(end, self.limit)

    def readings(
        self, channels: Sequence[str], start: datetime, end: datetime
    ) -> Iterator[tuple[datetime, str, float]]:
        """``(ts, channel, value)`` over ``[start, end)``, in time order."""
        end = self._bounded(end)
        if not channels or end <= start:
            return
        after: tuple[Any, Any] | None = None
        while True:
            more = "" if after is None else "AND (ts, channel) > (%s, %s) "
            params: list[Any] = [
                self.site,
                self.feed,
                self.source_class,
                list(channels),
                start,
                end,
            ]
            if after is not None:
                params += list(after)
            self._cur.execute(
                _silver_bind(
                    self._cur,
                    "SELECT ts, channel, value FROM silver.signals "
                    "WHERE site = %s AND feed = %s AND source_class = %s AND channel = ANY(%s) "
                    f"AND ts >= %s AND ts < %s AND value IS NOT NULL {more}"
                    f"ORDER BY ts, channel LIMIT {PAGE}",
                ),
                params,
            )
            rows = self._cur.fetchall()
            yield from rows
            if len(rows) < PAGE:
                return
            after = (rows[-1][0], rows[-1][1])

    def buckets(
        self, channel: str, start: datetime, end: datetime, *, seconds: float = 1.0
    ) -> list[tuple[datetime, int, float, float, float, float, float]]:
        """``(bucket_start, n, min, max, mean, first, last)`` per ``seconds`` over ``[start, end)``.

        The aggregate runs in the database, so a transform over a high-rate
        feed reads a row a second rather than every sample. Min and max keep a
        one-sample spike a mean would hide; first and last keep the direction.
        """
        end = self._bounded(end)
        if end <= start:
            return []
        self._cur.execute(
            _silver_bind(
                self._cur,
                "SELECT to_timestamp(floor(extract(epoch FROM ts) / %s) * %s) AS bucket, "
                "count(*), min(value), max(value), avg(value), "
                "(array_agg(value ORDER BY ts))[1], (array_agg(value ORDER BY ts DESC))[1] "
                "FROM silver.signals "
                "WHERE site = %s AND feed = %s AND source_class = %s AND channel = %s "
                "AND ts >= %s AND ts < %s AND value IS NOT NULL GROUP BY 1 ORDER BY 1",
            ),
            (seconds, seconds, self.site, self.feed, self.source_class, channel, start, end),
        )
        return list(self._cur.fetchall())

    def units(self) -> dict[str, str | None]:
        """The feed's channels and the unit each is declared in."""
        self._cur.execute(
            "SELECT channel, unit FROM gold.signal_catalogue WHERE site = %s AND feed = %s",
            (self.site, self.feed),
        )
        return dict(self._cur.fetchall())


__all__ = ["PAGE", "Reader"]
