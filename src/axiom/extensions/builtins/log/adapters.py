# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The adapters Axiom ships for ``log_source`` (ADR-292): platform events and the audit chain.

Both are this node's own records on this node's clock. Neither can label its rows, so each is
shown to the site's operators unless the site names other roles. A source on another machine (the
host's journal, a cluster's pod logs) is a later adapter on the same seam: it names its clock on
every row and lives outside this module.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from .sources import Reader, Row, Window


def _at(raw: Any) -> datetime | None:
    from axiom.infra.time_utils import parse_iso

    try:
        when = parse_iso(str(raw))
    except (ValueError, TypeError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


class PlatformEvents:
    """The machine's own events (routing decisions and the like), read from where they are kept."""

    name = "platform_events"
    roles: tuple[str, ...] | None = None
    labels: Mapping[str, Any] | None = None

    def query(self, window: Window, filters: Mapping[str, Any], reader: Reader) -> Iterable[Row]:
        from .skills import platform

        path = platform.routing_events_path()
        if path is None:
            return []
        out: list[Row] = []
        for rec in platform.iter_jsonl(path):
            when = _at(rec.get("ts") or rec.get("timestamp") or rec.get("time"))
            if when is None or not (window.start <= when <= window.end):
                continue
            ref = {k: rec[k] for k in ("trace_id", "session_id") if rec.get(k)}
            out.append(Row(source=self.name, at=when, line=platform.format_record(rec), ref=ref or None))
        return out


class AuditChain:
    """The action audit chain: who ran which skill, and how it ended. Parameters are never shown."""

    name = "audit_chain"
    roles: tuple[str, ...] | None = None
    labels: Mapping[str, Any] | None = None

    def query(self, window: Window, filters: Mapping[str, Any], reader: Reader) -> Iterable[Row]:
        from axiom.infra import audit_trail

        if reader.state_dir is None:
            return []
        out: list[Row] = []
        for rec in audit_trail.read_chain(audit_trail.audit_path(reader.state_dir)):
            when = _at(rec.get("ts"))
            if when is None or not (window.start <= when <= window.end):
                continue
            ref = {k: rec[k] for k in ("trace_id", "chain_id") if rec.get(k)}
            out.append(Row(source=self.name, at=when, actor=rec.get("principal"),
                           line=f"{rec.get('skill')} {rec.get('outcome')}", site=rec.get("site"),
                           ref=ref or None))  # fmt: skip
        return out


__all__ = ["AuditChain", "PlatformEvents"]
