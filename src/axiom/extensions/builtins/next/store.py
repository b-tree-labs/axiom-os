# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Where the chat home's state lives.

- ``gold.reader_home_context``: one row per reader (account, principal), written only by the
  projection (:func:`.home.project`) and read by serving. It is a gold object, in the gold schema
  (``normalize_extension_name("gold")``: suffixed per test so parallel tests never share one).
- ``next.card_events``: card telemetry (shown, picked, edited then sent, sent unchanged,
  dismissed), the next extension's own table through ``session_for("next")`` (ADR-052). Only the
  projection reads it.

Both are created with idempotent DDL on first use (the ``state_pg`` precedent for small tables).
The in-memory pair is what tests bind; :func:`set_stores` binds any pair.
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from datetime import datetime
from typing import Any

from .home import Activity, CardEvent, Reader, ReaderContext, _aware

GOLD_TABLE = "reader_home_context"
EVENTS_TABLE = "card_events"

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}")


def _ident(name: str) -> str:
    if not _IDENT.fullmatch(name or ""):
        raise ValueError(f"refusing unsafe SQL identifier {name!r}")
    return '"' + name + '"'


class MemoryHomeGold:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], ReaderContext] = {}

    def read(self, reader: Reader) -> ReaderContext | None:
        return self.rows.get((reader.account, reader.principal))

    def write(self, row: ReaderContext) -> None:
        self.rows[(row.account, row.principal)] = row


class MemoryCardEvents:
    def __init__(self) -> None:
        self.events: list[CardEvent] = []

    def append(self, event: CardEvent) -> None:
        self.events.append(event)

    def for_reader(self, reader: Reader) -> list[CardEvent]:
        return [e for e in self.events if (e.account, e.principal) == (reader.account, reader.principal)]

    def active_readers(self, since: datetime) -> list[Reader]:
        seen: dict[tuple[str, str], None] = {}
        for e in self.events:
            if e.at >= since:
                seen[(e.account, e.principal)] = None
        return [Reader(account=a, principal=p) for a, p in seen]


# -- Postgres ---------------------------------------------------------------------------------


def _row_to_json(row: ReaderContext) -> str:
    return json.dumps({
        "activity": [a.to_dict() for a in row.activity],
        "withheld": {k: v.isoformat() for k, v in row.withheld.items()},
        "dismissed": {k: v.isoformat() for k, v in row.dismissed.items()},
        "onboarding_done": sorted(row.onboarding_done),
    }, sort_keys=True)


def _row_from(r: Any) -> ReaderContext:
    ctx = r.context if isinstance(r.context, dict) else json.loads(r.context or "{}")
    return ReaderContext(
        account=r.account, principal=r.principal, computed_at=_aware(r.computed_at),
        last_visit_at=_aware(r.last_visit_at) if r.last_visit_at else None,
        onboarding_retired=bool(r.onboarding_retired),
        activity=tuple(Activity.from_dict(a) for a in ctx.get("activity") or ()),
        withheld={k: _aware(v) for k, v in (ctx.get("withheld") or {}).items()},
        dismissed={k: _aware(v) for k, v in (ctx.get("dismissed") or {}).items()},
        onboarding_done=frozenset(ctx.get("onboarding_done") or ()),
    )


class PgHomeGold:
    """``gold.reader_home_context``: keyed by (account, principal); never read across readers."""

    _ensured: set[str] = set()
    _lock = threading.Lock()

    def _qualified(self) -> str:
        from axiom.infra.db import normalize_extension_name

        return f"{_ident(normalize_extension_name('gold'))}.{_ident(GOLD_TABLE)}"

    def _session(self):
        from axiom.infra.db import session_for

        return session_for("next")

    def _ensure(self, s: Any) -> None:
        from sqlalchemy import text

        from axiom.infra.db import normalize_extension_name

        q = self._qualified()
        if q in self._ensured:
            return
        with self._lock:
            # nosemgrep: avoid-sqlalchemy-text -- DDL: the schema and table passed _ident(); nothing else is interpolated
            s.execute(text(f"CREATE SCHEMA IF NOT EXISTS {_ident(normalize_extension_name('gold'))}"))
            # nosemgrep: avoid-sqlalchemy-text -- DDL: the qualified name passed _ident(); nothing else is interpolated
            s.execute(text(
                f"CREATE TABLE IF NOT EXISTS {q} ("
                " account text NOT NULL, principal text NOT NULL, computed_at timestamptz NOT NULL,"
                " last_visit_at timestamptz, onboarding_retired boolean NOT NULL DEFAULT false,"
                " context jsonb NOT NULL DEFAULT '{}'::jsonb, PRIMARY KEY (account, principal))"
            ))
            s.commit()
            self._ensured.add(q)

    def read(self, reader: Reader) -> ReaderContext | None:
        from sqlalchemy import text

        with self._session() as s:
            self._ensure(s)
            # nosemgrep: avoid-sqlalchemy-text -- the qualified name passed _ident(); values are bound
            r = s.execute(text(
                f"SELECT account, principal, computed_at, last_visit_at, onboarding_retired, context FROM {self._qualified()}"
                " WHERE account = :a AND principal = :p"
            ), {"a": reader.account, "p": reader.principal}).first()
            return _row_from(r) if r is not None else None

    def write(self, row: ReaderContext) -> None:
        from sqlalchemy import text

        with self._session() as s:
            self._ensure(s)
            # nosemgrep: avoid-sqlalchemy-text -- the qualified name passed _ident(); values are bound
            s.execute(text(
                f"INSERT INTO {self._qualified()} (account, principal, computed_at, last_visit_at, onboarding_retired, context)"
                " VALUES (:a, :p, :c, :v, :r, CAST(:x AS jsonb))"
                " ON CONFLICT (account, principal) DO UPDATE SET computed_at = EXCLUDED.computed_at,"
                " last_visit_at = EXCLUDED.last_visit_at, onboarding_retired = EXCLUDED.onboarding_retired,"
                " context = EXCLUDED.context"
            ), {"a": row.account, "p": row.principal, "c": row.computed_at, "v": row.last_visit_at,
                "r": row.onboarding_retired, "x": _row_to_json(row)})
            s.commit()


class PgCardEvents:
    """``next.card_events``: append-only card telemetry, keyed by account and principal."""

    _ensured = False
    _lock = threading.Lock()

    def _session(self):
        from axiom.infra.db import session_for

        return session_for("next")

    def _ensure(self, s: Any) -> None:
        from sqlalchemy import text

        if PgCardEvents._ensured:
            return
        with self._lock:
            # nosemgrep: avoid-sqlalchemy-text -- DDL with a constant table name
            s.execute(text(
                f"CREATE TABLE IF NOT EXISTS {_ident(EVENTS_TABLE)} ("
                " id text PRIMARY KEY, account text NOT NULL, principal text NOT NULL, card_id text NOT NULL,"
                " source text NOT NULL, event text NOT NULL, at timestamptz NOT NULL)"
            ))
            # nosemgrep: avoid-sqlalchemy-text -- DDL with constant names
            s.execute(text(
                f"CREATE INDEX IF NOT EXISTS card_events_reader ON {_ident(EVENTS_TABLE)} (account, principal, at)"
            ))
            s.commit()
            PgCardEvents._ensured = True

    def append(self, event: CardEvent) -> None:
        from sqlalchemy import text

        with self._session() as s:
            self._ensure(s)
            # nosemgrep: avoid-sqlalchemy-text -- constant table name; values are bound
            s.execute(text(
                f"INSERT INTO {_ident(EVENTS_TABLE)} (id, account, principal, card_id, source, event, at)"
                " VALUES (:i, :a, :p, :c, :s, :e, :t)"
            ), {"i": str(uuid.uuid4()), "a": event.account, "p": event.principal, "c": event.card_id,
                "s": event.source, "e": event.event, "t": event.at})
            s.commit()

    def for_reader(self, reader: Reader) -> list[CardEvent]:
        from sqlalchemy import text

        with self._session() as s:
            self._ensure(s)
            # nosemgrep: avoid-sqlalchemy-text -- constant table name; values are bound
            rows = s.execute(text(
                f"SELECT account, principal, card_id, source, event, at FROM {_ident(EVENTS_TABLE)}"
                " WHERE account = :a AND principal = :p ORDER BY at"
            ), {"a": reader.account, "p": reader.principal}).all()
        return [CardEvent(account=r.account, principal=r.principal, card_id=r.card_id, source=r.source,
                          event=r.event, at=_aware(r.at)) for r in rows]

    def active_readers(self, since: datetime) -> list[Reader]:
        from sqlalchemy import text

        with self._session() as s:
            self._ensure(s)
            # nosemgrep: avoid-sqlalchemy-text -- constant table name; values are bound
            rows = s.execute(text(
                f"SELECT DISTINCT account, principal FROM {_ident(EVENTS_TABLE)} WHERE at >= :t"
            ), {"t": since}).all()
        return [Reader(account=r.account, principal=r.principal) for r in rows]


_bound: tuple[Any, Any] | None = None


def set_stores(gold: Any | None, events: Any | None = None) -> None:
    """Bind a store pair (tests); ``None`` restores the Postgres default."""
    global _bound
    _bound = None if gold is None else (gold, events)


def resolve_stores() -> tuple[Any, Any]:
    return _bound or (PgHomeGold(), PgCardEvents())


__all__ = ["MemoryCardEvents", "MemoryHomeGold", "PgCardEvents", "PgHomeGold", "resolve_stores", "set_stores"]
