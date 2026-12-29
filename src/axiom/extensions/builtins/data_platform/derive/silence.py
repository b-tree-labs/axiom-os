# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A feed gone silent (ADR-20261207-1924 D6, D7): the first library entry.

A source that stops sending looks, from inside its data, like nothing at all:
no new reading, no change record, no watermark moving. So silence is not
found by a transform run over chunks of readings; it is found by the clock.
A site declares, per feed, how long the feed may be quiet::

    site = "site-a"
    transform = "feed_silent"
    id = "site-a/expected-cadence"
    version = 1
    approved_by = "the site lead, 2026-12-01"

    [params.feeds]
    "loop.live" = 300        # seconds

and a feed whose newest reading is older than that is **silent**. The newest
reading is by its own timestamp, so a source whose clock stopped (it keeps
sending the same instant) is silent too.

Two things read this, from the one function :func:`silent_feeds`:

- the derive pass writes it as an **open event** (kind ``silent``, family
  ``data_quality``) that starts at the feed's last reading, and closes it when
  readings resume, so a chart shows the stretch the feed was dark;
- a safety check (:func:`check_feed_silent`) reports it on every heartbeat.
  It asks the database itself, so it still speaks when the conform lane that
  would have written the event is the thing that stopped.

The platform ships no cadence. A feed nobody has declared is never silent.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ..conformance import change_feed
from . import DerivedEvent, store
from . import config as site_config

log = logging.getLogger("axi.data_platform.derive")

TRANSFORM = "feed_silent"
VERSION = "1"
FAMILY = "data_quality"
KIND = "silent"
CHECK_NAME = "data_platform.feed_silent"


@dataclass(frozen=True)
class Quiet:
    """One declared feed and how it stands against its declaration."""

    site: str
    feed: str
    max_quiet: timedelta
    last_reading: datetime | None
    config: site_config.SiteConfig

    def silent(self, now: datetime) -> bool:
        return self.last_reading is not None and now - self.last_reading > self.max_quiet


def declared(
    configs: dict[tuple[str, str], site_config.SiteConfig],
) -> list[tuple[Any, str, float]]:
    """``(config, feed, seconds)`` for every feed a site has declared a cadence for."""
    out = []
    for (_site, name), cfg in sorted(configs.items()):
        if name != TRANSFORM:
            continue
        feeds = cfg.params.get("feeds") or {}
        for feed, seconds in sorted(feeds.items()) if isinstance(feeds, dict) else []:
            try:
                seconds = float(seconds)
            except (TypeError, ValueError):
                continue
            if seconds > 0:
                out.append((cfg, str(feed), seconds))
    return out


def silent_feeds(cur, configs: dict[tuple[str, str], site_config.SiteConfig]) -> list[Quiet]:
    """Every declared feed with its newest reading, from the catalogue conform keeps."""
    out: list[Quiet] = []
    for cfg, feed, seconds in declared(configs):
        cur.execute(
            "SELECT max(last_ts) FROM gold.signal_catalogue WHERE site = %s AND feed = %s",
            (cfg.site, feed),
        )
        row = cur.fetchone()
        out.append(Quiet(cfg.site, feed, timedelta(seconds=seconds), row[0] if row else None, cfg))
    return out


def _resumed_at(cur, site: str, feed: str, after: datetime, fallback: datetime) -> datetime:
    """When readings came back: the first change after the silence began."""
    if change_feed.is_present(cur):
        cur.execute(
            f"SELECT min(span_start) FROM {change_feed.CHANGES_TABLE} "
            "WHERE site = %s AND feed = %s AND span_start > %s",
            (site, feed, after),
        )
        row = cur.fetchone()
        if row and row[0] is not None:
            return row[0]
    return fallback


def record(cur, configs, *, now: datetime, run_id: str) -> list[dict[str, Any]]:
    """Write each declared feed's silence as an open event, and close one that ended."""
    report: list[dict[str, Any]] = []
    for quiet in silent_feeds(cur, configs):
        base = dict(
            site=quiet.site, subject=quiet.feed, source_class="measured", transform=TRANSFORM,
            version=VERSION, family=FAMILY, provisional=not quiet.config.approved, run_id=run_id,
            derivation={
                "transform": TRANSFORM, "version": VERSION, "read_from": "catalogue",
                "config": {"id": quiet.config.id, "version": quiet.config.version,
                           "approved": quiet.config.approved},
            },
        )  # fmt: skip
        attributes = {"max_quiet_s": quiet.max_quiet.total_seconds()}
        cur.execute(
            f"SELECT start_at FROM {store.EVENTS_TABLE} WHERE site = %s AND subject = %s "
            "AND transform = %s AND open AND retired_at IS NULL ORDER BY start_at",
            (quiet.site, quiet.feed, TRANSFORM),
        )
        running = [r[0] for r in cur.fetchall()]
        if quiet.last_reading is None:
            report.append({"site": quiet.site, "feed": quiet.feed, "state": "no readings yet"})
            continue
        if quiet.silent(now):
            if quiet.last_reading not in running:
                store.replace_chunk(
                    cur, start=quiet.last_reading, end=quiet.last_reading,
                    events=[DerivedEvent(quiet.last_reading, None, KIND, attributes=attributes)],
                    still_running_is_open=True, **base,
                )  # fmt: skip
            report.append({
                "site": quiet.site, "feed": quiet.feed, "state": "silent",
                "since": quiet.last_reading.isoformat(),
                "quiet_s": (now - quiet.last_reading).total_seconds(),
            })  # fmt: skip
            running = [r for r in running if r != quiet.last_reading]
        else:
            report.append({"site": quiet.site, "feed": quiet.feed, "state": "sending"})
        # Whatever was running and is no longer the current silence has ended.
        for began in running:
            ended = _resumed_at(cur, quiet.site, quiet.feed, began, quiet.last_reading)
            store.replace_chunk(
                cur, start=began, end=began,
                events=[DerivedEvent(began, max(ended, began), KIND, attributes=attributes)],
                still_running_is_open=False, **base,
            )  # fmt: skip
    return report


def _connect():
    from axiom.infra.db import get_engine

    return get_engine().raw_connection()


def _words(span: timedelta) -> str:
    seconds = int(span.total_seconds())
    if seconds >= 2 * 86400:
        return f"{seconds // 86400} days"
    if seconds >= 2 * 3600:
        return f"{seconds // 3600} hours"
    if seconds >= 120:
        return f"{seconds // 60} minutes"
    return f"{seconds} seconds"


def check_feed_silent(
    *, state_dir: Path | str | None = None, now: datetime | None = None, connect: Any = None
) -> list[Any]:
    """A declared feed that has sent nothing for longer than its site allows."""
    from axiom.extensions.builtins.diagnostics.safety import SEVERITY_WARNING, Finding

    configs, _unreadable = site_config.load_declared(state_dir)
    if not declared(configs):
        return []
    now = now or datetime.now(UTC)
    try:
        conn = (connect or _connect)()
    except Exception as exc:  # noqa: BLE001 - a heartbeat must not raise
        log.debug("feed-silent check skipped: %s", exc)
        return []
    findings: list[Any] = []
    try:
        with conn.cursor() as cur:
            try:
                quiet = silent_feeds(cur, configs)
            except Exception as exc:  # noqa: BLE001 - no catalogue yet is not a finding
                log.debug("feed-silent check skipped: %s", exc)
                return []
            for q in quiet:
                if not q.silent(now):
                    continue
                findings.append(
                    Finding(
                        check_name=CHECK_NAME,
                        severity=SEVERITY_WARNING,
                        title=f"{q.feed} at {q.site} has been silent for {_words(now - q.last_reading)}",
                        detail=(
                            f"Its newest reading is {q.last_reading.isoformat()}. The site allows "
                            f"{_words(q.max_quiet)} of quiet ({q.config.id} version {q.config.version})."
                        ),
                        remediation=(
                            "Check the source and whatever carries it to this node. If the feed is "
                            f"meant to be off, raise or remove its entry in {q.config.source or 'the site configuration'}."
                        ),
                        metadata={"site": q.site, "feed": q.feed,
                                  "last_reading": q.last_reading.isoformat()},
                    )
                )  # fmt: skip
    finally:
        try:
            conn.rollback()
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    return findings


__all__ = [
    "CHECK_NAME",
    "FAMILY",
    "KIND",
    "TRANSFORM",
    "Quiet",
    "check_feed_silent",
    "record",
    "silent_feeds",
]
