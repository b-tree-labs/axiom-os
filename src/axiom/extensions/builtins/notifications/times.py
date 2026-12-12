# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Times as HERALD keeps them and as a person reads them.

Every instant is UTC: stored, compared, keyed and logged as a timezone-aware UTC
``datetime``; a naive ``datetime`` is refused, because it is not an instant. A site or a
person may *configure* a wall-clock time in a zone ("Tue 09:30", America/Chicago); it is
turned into the UTC instant where it is used, and the zone is kept only to schedule and to
show.

Anything a person reads (the digest footer, a notice's times, ``notifications check``)
goes through :func:`say_instant`: local time with the zone's abbreviation first, then the
UTC time in parentheses, with the UTC day when it differs; a reader whose zone is UTC sees
it once.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo


def as_utc(at: datetime, what: str = "time") -> datetime:
    """*at* as a UTC instant; ``ValueError`` for a naive datetime."""
    if at.tzinfo is None or at.tzinfo.utcoffset(at) is None:
        raise ValueError(f"{what} {at.isoformat()} has no zone; instants are UTC")
    return at.astimezone(UTC)


def _is_utc(zone: ZoneInfo) -> bool:
    return zone.key in ("UTC", "Etc/UTC", "Etc/Universal", "Universal", "Zulu", "Etc/Zulu")


def say_instant(at: datetime, zone: str | ZoneInfo = "UTC") -> str:
    """``Tue Dec 15, 9:30 AM CST (15:30 UTC)``; ``Mon Dec 14, 8:00 PM CST (Tue 02:00 UTC)``
    when the UTC day differs; ``Tue Dec 15, 09:30 UTC`` for a reader in UTC."""
    utc = as_utc(at)
    tz = zone if isinstance(zone, ZoneInfo) else ZoneInfo(zone)
    if _is_utc(tz):
        return f"{utc:%a %b} {utc.day}, {utc:%H:%M} UTC"
    local = utc.astimezone(tz)
    hour = local.strftime("%I").lstrip("0")
    said = f"{local:%a %b} {local.day}, {hour}:{local:%M %p} {local.tzname()}"
    utc_day = "" if utc.date() == local.date() else f"{utc:%a} "
    return f"{said} ({utc_day}{utc:%H:%M} UTC)"


def say_duration(d: timedelta) -> str:
    """``5d``, ``120h`` or ``30m``: the site file's own form."""
    hours = d.total_seconds() / 3600
    if hours >= 24 and hours % 24 == 0:
        return f"{int(hours // 24)}d"
    if hours >= 1 and hours == int(hours):
        return f"{int(hours)}h"
    return f"{int(d.total_seconds() // 60)}m"


__all__ = ["as_utc", "say_duration", "say_instant"]
