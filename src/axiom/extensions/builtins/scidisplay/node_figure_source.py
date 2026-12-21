# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A figure source whose readings come from a node's data door.

The Charts surface asks a figure lane for five things: the sites, a site's
channels, the days a set of channels has readings on, a revision to cache by,
and a figure of some channels over a window. This module answers all five from
a remote node, through ``POST /data/query`` with a bearer key, and draws the
figure with the platform's own renderer (:func:`chart_svg.render_svg`). What it
draws is therefore what the node would draw from the same rows.

It reads only the served gold skills (``data.aggregate`` over
``gold.signal_catalogue`` for the catalogue, ``data.series`` over
``gold.signals`` for readings). Silver never serves, and nothing here can ask
for it: the door holds each verb to gold and to the sites on the caller's key.

The key is resolved from a vault reference on every cold start and held in
memory only. It is never logged, printed or written.

Cost is bounded on this side as well as the node's (ADR-157):

* the bucket is chosen so a series is about ``target_points`` points;
* a wide window is read as at most ``max_chunks`` concurrent reads rather than
  one wide scan, paced under the door's interactive rate limit;
* a window that would scan more than ``row_budget`` catalogue rows is clamped
  to its most recent part, and the figure says so in ``notes``.
"""

from __future__ import annotations

import difflib
import json
import math
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from .chart_svg import Geometry, Series, axis_selection, render_svg

#: Bucket ladder, seconds. The chosen bucket is the first rung at or above the
#: span divided by the point target, so a day is two-minute means, a week
#: fifteen-minute means.
_LADDER = (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200,
           10800, 21600, 43200, 86400)

CATALOGUE_TABLE = "signal_catalogue"
SIGNALS_TABLE = "signals"
#: The bucket a day is read at to find when its channels were doing something.
ACTIVITY_PROBE_S = 60


class NodeReadError(RuntimeError):
    """The node did not answer a read, or answered it with an error."""


def _interval(seconds: int) -> str:
    if seconds % 86400 == 0:
        n, unit = seconds // 86400, "day"
    elif seconds % 3600 == 0:
        n, unit = seconds // 3600, "hour"
    elif seconds % 60 == 0:
        n, unit = seconds // 60, "minute"
    else:
        n, unit = seconds, "second"
    return f"{n} {unit}" + ("s" if n != 1 else "")


def choose_bucket(span_seconds: float, target_points: int = 900) -> int:
    """The bucket, in seconds, that draws ``span_seconds`` in about ``target_points``."""
    want = max(1.0, span_seconds / max(1, target_points))
    return next((b for b in _LADDER if b >= want), _LADDER[-1])


def _parse_ts(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        text = str(value).replace("Z", "+00:00").replace(" ", "T", 1)
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _quote(text: str) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def _rows_per_day(c: Channel) -> float:
    if not (c.first and c.last and c.rows):
        return 0.0
    days = max(1.0, (c.last - c.first).total_seconds() / 86400)
    return c.rows / days


def _span_words(span: timedelta) -> str:
    hours = span.total_seconds() / 3600
    if hours < 48:
        return f"{hours:.0f} hours"
    return f"{hours / 24:.0f} days"


def key_from_vault(
    ref: str, *, openbao_url: str = "", token_file: str = "", mount: str = "kv",
) -> str:
    """The bearer key a vault reference names.

    The platform resolver is tried first (it honours the vault settings file and
    environment). When that has no OpenBao token configured, an explicit
    ``openbao_url`` and ``token_file`` are used instead. The token file holds
    the vault token, never the key.
    """
    from axiom.extensions.builtins.secrets import SecretRef, resolve

    parsed = SecretRef.parse(ref if "://" in ref else f"openbao://{ref}")
    value: Any = None
    try:
        value = resolve(parsed).value
    except Exception:  # noqa: BLE001 — fall through to the explicit vault below
        if not (openbao_url and token_file):
            raise
    if value is None:
        from axiom.extensions.builtins.secrets.providers.openbao import (
            OpenBaoSecretStoreProvider,
        )

        token = Path(token_file).expanduser().read_text(encoding="utf-8").strip()
        store = OpenBaoSecretStoreProvider(
            {"url": openbao_url, "token": token, "mount": mount, "uid": "figure-source"}
        ).open()
        # A bare name lives under the kv/v2 mount. Spelled out in full, so a
        # provider that takes paths as given reads the same secret.
        path = parsed.path.strip("/")
        if not path.startswith(f"{mount}/"):
            parsed = SecretRef.parse(f"{parsed.scheme}://{mount}/data/{path}")
        value = store.get(parsed).value
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    key = str(value or "").strip()
    if not key:
        raise NodeReadError(f"the vault reference {ref!r} holds no key")
    return key


class _Pace:
    """A token bucket: at most ``rate`` reads a second, ``burst`` at once.

    The door holds interactive callers to a rate; a client that knows the rate
    waits its turn instead of being refused.
    """

    def __init__(self, rate: float, burst: int) -> None:
        self.rate, self.burst = rate, float(burst)
        self._tokens, self._at = float(burst), time.monotonic()
        self._lock = threading.Lock()

    def wait(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                self._tokens = min(self.burst, self._tokens + (now - self._at) * self.rate)
                self._at = now
                if self._tokens >= 1:
                    self._tokens -= 1
                    return
                need = (1 - self._tokens) / self.rate
            time.sleep(need)


@dataclass
class DataDoor:
    """``POST {node}/data/query`` with a bearer key. Reads only."""

    node_url: str
    key: Callable[[], str]
    timeout: float = 30.0
    #: Reads a second and burst, kept under the door's own interactive limit.
    rate: float = 4.0
    burst: int = 12
    retries: int = 3
    _cached_key: str = field(default="", repr=False)
    _pace: _Pace | None = field(default=None, repr=False)

    def _bearer(self) -> str:
        if not self._cached_key:
            self._cached_key = self.key()
        return self._cached_key

    def query(self, verb: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if self._pace is None:
            self._pace = _Pace(self.rate, self.burst)
        for attempt in range(self.retries + 1):
            self._pace.wait()
            try:
                return self._query_once(verb, params)
            except NodeReadError as exc:
                if "rate limit" not in str(exc) or attempt == self.retries:
                    raise
                time.sleep(0.5 * (attempt + 1))
        raise NodeReadError(f"{verb}: not answered")  # pragma: no cover — loop always returns or raises

    def _query_once(self, verb: str, params: Mapping[str, Any]) -> dict[str, Any]:
        body = json.dumps({"verb": verb, "params": dict(params)}).encode("utf-8")
        request = urllib.request.Request(
            f"{self.node_url.rstrip('/')}/data/query",
            data=body,
            headers={
                "content-type": "application/json",
                "authorization": f"Bearer {self._bearer()}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                err = json.loads(exc.read().decode("utf-8"))
                detail = str((err.get("error") or {}).get("message") or err.get("detail") or "")
            except Exception:  # noqa: BLE001 — a body that is not JSON keeps the code
                pass
            raise NodeReadError(
                f"{verb}: the node answered HTTP {exc.code}" + (f": {detail}" if detail else "")
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise NodeReadError(f"{verb}: the node could not be reached ({reason})") from None
        if not isinstance(payload, dict):
            raise NodeReadError(f"{verb}: the node returned no result")
        errors = [str(e) for e in payload.get("errors") or []]
        if errors or payload.get("ok") is False:
            raise NodeReadError(f"{verb}: " + "; ".join(errors or ["refused"]))
        value = payload.get("value")
        return value if isinstance(value, dict) else {}


@dataclass(frozen=True)
class Channel:
    site: str
    feed: str
    channel: str
    unit: str
    rows: int
    first: datetime | None
    last: datetime | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "feed": self.feed,
            "channel": self.channel,
            "unit": self.unit,
            "rows": self.rows,
            "first": _iso(self.first) if self.first else None,
            "last": _iso(self.last) if self.last else None,
        }


class FigureNote(ValueError):
    """What was asked for is not there. The surface shows it as a note, not a fault."""


#: How far past its right edge a held sweep is drawn, as a share of the window.
SWEEP_AHEAD = 0.1


class FigureRefused(ValueError):
    """A figure asked for in a way the lane will not draw: the caller's to fix (422)."""


class SiteRefused(PermissionError):
    """The caller's key may not read this site. Refused, never answered as empty.

    A key bound to one site (a tenant) reads that site only. Its catalogue
    holds no other site, so a read naming another one used to come back as
    "no readings", which reads as "that site has no data". The node refuses
    such a read by name; this carries that refusal to the surface.

    The refusal does not depend on whether the other site exists: the node
    refuses any site but the key's own, so it confirms nothing about who else
    is hosted.
    """

    status = 403


#: How the node words a tenant-scope refusal (``gold_query.scope_clause`` and
#: ``site_authority``). Matched, because the data door returns it as text.
_REFUSAL_MARKERS = (
    "credential is bound to site",
    "holds a credential bound to site",
    "is not authorised to read site",
    "may read site",
)


def _missing_words(missing: list[dict[str, Any]]) -> list[str]:
    """``model.state:power (closest: model.state:est_power, ...)`` for each channel not found."""
    out = []
    for m in missing:
        near = m.get("closest") or []
        out.append(f"{m['ref']}" + (f" (closest: {', '.join(near)})" if near else ""))
    return out


def _is_site_refusal(exc: BaseException) -> bool:
    if getattr(exc, "status", None) == 403:
        return True
    text = str(exc)
    return any(m in text for m in _REFUSAL_MARKERS)


@dataclass
class NodeFigureSource:
    """The five answers a Charts surface needs, from a node's gold."""

    door: DataDoor
    labels: Mapping[str, str] = field(default_factory=dict)
    catalogue_ttl: float = 600.0
    #: Seconds a channel's day calendar is fresh. Older is served, then re-read.
    dates_ttl: float = 6 * 3600.0
    #: Where day calendars persist across restarts. Empty keeps them in memory only.
    dates_cache_path: str = ""
    target_points: int = 900
    #: The smallest read a wide window is split into.
    chunk: timedelta = timedelta(days=1)
    #: At most this many reads for one figure.
    max_chunks: int = 8
    #: Catalogue rows one figure may scan, across its channels. A window that
    #: would scan more is clamped to its most recent part, and says so.
    row_budget: int = 400_000
    #: Catalogue rows one read of the day calendar may scan.
    dates_chunk_rows: int = 400_000
    #: Never clamp a figure below this, however dense the channels.
    min_window: timedelta = timedelta(days=1)
    workers: int = 4
    _catalogue: tuple[float, dict[str, list[Channel]]] | None = field(default=None, repr=False)
    _dates: dict[str, tuple[float, dict[str, int]]] = field(default_factory=dict, repr=False)
    _inflight: dict[str, Any] = field(default_factory=dict, repr=False)
    #: Whole-record value ranges, keyed by channel and the site revision they were read at.
    _record: dict[tuple[str, str, str, str], tuple[float, float] | None] = field(
        default_factory=dict, repr=False)
    _background: ThreadPoolExecutor | None = field(default=None, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    # --- the catalogue --------------------------------------------------------
    def catalogue(self, *, refresh: bool = False) -> dict[str, list[Channel]]:
        with self._lock:
            cached = self._catalogue
        if cached and not refresh and time.monotonic() - cached[0] < self.catalogue_ttl:
            return cached[1]
        group = ["site", "feed", "channel", "unit"]
        asks = {"rows": "sum", "first_ts": "min", "last_ts": "max"}

        def one(column: str, fn: str) -> list[dict[str, Any]]:
            value = self.door.query("data.aggregate", {
                "table": CATALOGUE_TABLE, "column": column, "fn": fn,
                "group_by": group, "allow_mixed_units": True,
            })
            return list((value.get("data") or {}).get("groups") or [])

        with ThreadPoolExecutor(max_workers=3) as pool:
            answers = dict(zip(asks, pool.map(lambda kv: one(*kv), asks.items())))
        merged: dict[tuple[str, str, str], dict[str, Any]] = {}
        for column, groups in answers.items():
            for g in groups:
                k = (str(g.get("site") or ""), str(g.get("feed") or ""), str(g.get("channel") or ""))
                slot = merged.setdefault(k, {"unit": g.get("unit") or ""})
                slot["unit"] = slot["unit"] or (g.get("unit") or "")
                slot[column] = g.get("value")
        out: dict[str, list[Channel]] = {}
        for (site, feed, channel), v in sorted(merged.items()):
            if not site or not channel:
                continue
            try:
                rows = int(float(v.get("rows") or 0))
            except (TypeError, ValueError):
                rows = 0
            out.setdefault(site, []).append(Channel(
                site=site, feed=feed, channel=channel, unit=str(v.get("unit") or ""),
                rows=rows, first=_parse_ts(v.get("first_ts")), last=_parse_ts(v.get("last_ts")),
            ))
        with self._lock:
            self._catalogue = (time.monotonic(), out)
        return out

    def sites(self) -> list[dict[str, Any]]:
        cat = self.catalogue()
        return [
            {"id": site, "label": self.labels.get(site, site), "rows": sum(c.rows for c in chans)}
            for site, chans in sorted(cat.items())
        ]

    def readable(self, site: str) -> list[Channel]:
        """The site's catalogue, or a refusal when the caller's key may not read it.

        A site in the caller's catalogue is readable. One that is not is asked
        about once, by name: a key bound to another site is refused by the node
        (:class:`SiteRefused`), and for a key that reads every site the site
        simply is not on this node (:class:`FigureNote`). Either way the answer
        is said, never an empty list that looks like a site with no data.
        """
        chans = self.catalogue().get(site)
        if chans:
            return chans
        try:
            value = self.door.query("data.aggregate", {
                "table": CATALOGUE_TABLE, "column": "rows", "fn": "sum",
                "filter": f"site = {_quote(site)}", "group_by": ["site"],
                "allow_mixed_units": True,
            })
        except Exception as exc:  # noqa: BLE001 - only a scope refusal is re-typed
            if _is_site_refusal(exc):
                raise SiteRefused(str(exc)) from None
            raise
        if (value.get("data") or {}).get("groups"):
            # Readings arrived since the catalogue was read.
            chans = self.catalogue(refresh=True).get(site)
            if chans:
                return chans
        raise FigureNote(f"no site {site!r} on this node")

    def channels(self, site: str) -> list[dict[str, Any]]:
        return [c.as_dict() for c in self.readable(site)]

    def revision(self, site: str) -> str:
        """Changes when the site's newest reading does, so a cache keyed by it stays honest."""
        last = max((c.last for c in self.readable(site) if c.last), default=None)
        return str(int(last.timestamp())) if last else ""

    def resolve(self, site: str, tokens: Iterable[str], feed: str = "") -> list[Channel]:
        """Requested channels to catalogue entries. See :meth:`resolve_report`."""
        return self.resolve_report(site, tokens, feed)[0]

    def resolve_report(
        self, site: str, tokens: Iterable[str], feed: str = "",
    ) -> tuple[list[Channel], list[dict[str, Any]]]:
        """``(found, missing)``: requested channels to catalogue entries, and what was not there.

        A token is ``channel``, ``feed:channel`` or ``feed|channel``. A channel
        name may itself hold colons (EPICS process variables do), so a prefix
        counts as a feed only when the site has that feed.

        A token that NAMES a feed is held to that feed. It used to fall through
        to any feed with a channel of that name, so ``model.state:power`` (which
        does not exist) was drawn as ``console.panel:power``, a different
        quantity, under the name that was asked for. A bare channel still
        resolves in the default feed first and then in any feed.

        Each missing token comes back with the closest names the site has, so a
        surface can say what was not found and offer what probably was meant.
        """
        chans = self.readable(site)
        feeds = {c.feed for c in chans}
        by_key = {(c.feed, c.channel): c for c in chans}
        found: list[Channel] = []
        missing: list[dict[str, Any]] = []
        for raw in tokens:
            t = raw.strip()
            if not t:
                continue
            f, ch, named = "", t, False
            for sep in ("|", ":"):
                head, _, tail = t.partition(sep)
                if tail and head in feeds:
                    f, ch, named = head, tail, True
                    break
            hit = by_key.get((f, ch)) if named else None
            if not named:
                f = feed
                hit = by_key.get((f, ch)) if f else None
                if hit is None:
                    hit = next((c for c in chans if c.channel == ch), None)
            if hit is None:
                missing.append({"ref": t, "closest": self._closest(chans, f, ch)})
            elif hit not in found:
                found.append(hit)
        return found, missing

    @staticmethod
    def _closest(chans: list[Channel], feed: str, channel: str, n: int = 3) -> list[str]:
        """The site's nearest ``feed:channel`` names to one that was not found, same feed first."""
        def ranked(pool: list[Channel]) -> list[str]:
            names = {c.channel.lower(): f"{c.feed}:{c.channel}" for c in pool}
            return [names[m] for m in difflib.get_close_matches(channel.lower(), list(names), n=n, cutoff=0.4)]

        # The same name in another feed is the likeliest meaning of all.
        exact = [f"{c.feed}:{c.channel}" for c in chans if c.channel.lower() == channel.lower()]
        near = ranked([c for c in chans if c.feed == feed]) if feed else []
        rest = ranked(chans)
        out: list[str] = []
        for r in exact + near + rest:
            if r not in out:
                out.append(r)
        return out[:n]

    # --- reads ----------------------------------------------------------------
    def _filter(self, site: str, chans: list[Channel]) -> str:
        feeds = sorted({c.feed for c in chans})
        names = sorted({c.channel for c in chans})
        parts = [f"site = {_quote(site)}"]
        parts.append(f"feed = {_quote(feeds[0])}" if len(feeds) == 1
                     else "feed IN (" + ", ".join(map(_quote, feeds)) + ")")
        parts.append(f"channel = {_quote(names[0])}" if len(names) == 1
                     else "channel IN (" + ", ".join(map(_quote, names)) + ")")
        return " AND ".join(parts)

    def _series_params(self, site: str, chans: list[Channel], start: datetime, end: datetime,
                       bucket: int, fn: str) -> dict[str, Any]:
        """What one bucketed read of gold asks the door for."""
        return {
            "table": SIGNALS_TABLE, "column": "value", "time_column": "ts",
            "bucket": _interval(bucket), "fn": fn,
            "window": {"column": "ts", "start": _iso(start), "end": _iso(end)},
            "filter": self._filter(site, chans),
            "group_by": ["feed", "channel"],
            # One channel is one quantity. A gold row that left its unit
            # unstated is still that channel's reading, not a second quantity.
            "allow_mixed_units": True,
        }

    def counted(self, site: str, chan: Channel, start: datetime, end: datetime,
                bucket: int) -> dict[str, Any]:
        """How many readings gold holds of one channel in each ``bucket`` of a stretch, and the
        derivation label they carry: ``{bucket_s, per_bucket, derivation?}``, or ``{}``.

        One counted read through the door (every reading, whatever its verdict), split by the
        derivation label where gold carries one and asked again without it where it does not.
        What ``figure_facts.reading_facts`` takes of a channel to say what a stored reading is.
        """
        params = {**self._series_params(site, [chan], start, end, bucket, "count"),
                  "allow_mixed": True, "include_bad": True}
        try:
            data = self.door.query("data.series", {**params, "group_by": ["derivation"]}).get("data") or {}
        except Exception:  # noqa: BLE001 - gold with no derivation label: counted without one
            try:
                data = self.door.query("data.series", {**params, "group_by": []}).get("data") or {}
            except Exception:  # noqa: BLE001 - said when known; a chart stands without it
                return {}
        rows = data.get("series") or []
        split = bool(rows) and isinstance(rows[0], Mapping) and "points" in rows[0]
        counts: dict[str, float] = {}
        labels: dict[str, int] = {}
        for group in rows if split else [{"key": {}, "points": rows}]:
            label = str((group.get("key") or {}).get("derivation") or "")
            for p in group.get("points") or []:
                n = p.get("value") if isinstance(p, Mapping) else None
                if isinstance(n, int | float) and n > 0:
                    counts[str(p.get("t"))] = counts.get(str(p.get("t")), 0.0) + float(n)
                    if label:
                        labels[label] = labels.get(label, 0) + int(n)
        out: dict[str, Any] = {}
        if counts:
            out.update(bucket_s=bucket, per_bucket=[counts[t] for t in sorted(counts)])
        if labels:
            out["derivation"] = labels
        return out

    def _series_chunk(self, site: str, chans: list[Channel], start: datetime, end: datetime,
                      bucket: int, fn: str = "mean",
                      quality: dict[tuple[str, str], dict[datetime, str | None]] | None = None,
                      uncertainty: dict[tuple[str, str], dict[datetime, list[float] | None]] | None = None,
                      ) -> dict[tuple[str, str], list[tuple[datetime, float | None]]]:
        params = self._series_params(site, chans, start, end, bucket, fn)
        try:
            value = self.door.query("data.series", params)
        except Exception as exc:  # noqa: BLE001 - only the source-class guard is answered here
            # A measurement beside the estimate of it spans two source classes,
            # and the node refuses to summarise across them in one group. Each
            # series is one channel of one class, so grouping by the class too
            # is the honest read, not a blend. Asked only when refused, so a
            # node whose signals carry no class column is never asked for one.
            if "source_class" not in str(exc):
                raise
            value = self.door.query("data.series", {**params, "group_by": ["feed", "channel", "source_class"]})
        out: dict[tuple[str, str], list[tuple[datetime, float | None]]] = {}
        for group in (value.get("data") or {}).get("series") or []:
            key = group.get("key") or {}
            k = (str(key.get("feed") or ""), str(key.get("channel") or ""))
            pts = out.setdefault(k, [])
            for p in group.get("points") or []:
                t = _parse_ts(p.get("t"))
                v = p.get("value")
                if t is None:
                    continue
                if quality is not None:
                    # Each bucket's worst verdict, when gold carries one (MVP-18-A2).
                    quality.setdefault(k, {})[t] = p.get("quality")
                if uncertainty is not None:
                    # Each bucket's served bound (ADR-265 D7), or None where none is claimable.
                    uncertainty.setdefault(k, {})[t] = _bound(p.get("uncertainty"))
                try:
                    pts.append((t, None if v is None else float(v)))
                except (TypeError, ValueError):
                    pts.append((t, None))
        return out

    def _chunks(self, start: datetime, end: datetime, bucket: int,
                chunk: timedelta | None = None) -> list[tuple[datetime, datetime]]:
        span = max(chunk or self.chunk, (end - start) / self.max_chunks, timedelta(seconds=bucket))
        # Chunk edges on bucket multiples, so no bucket is split across two reads.
        step = timedelta(seconds=bucket * max(1, int(span.total_seconds() // bucket)))
        edges: list[tuple[datetime, datetime]] = []
        lo = start
        while lo < end:
            hi = min(end, lo + step)
            edges.append((lo, hi))
            lo = hi
        return edges

    def read(self, site: str, chans: list[Channel], start: datetime, end: datetime,
             bucket: int, fn: str = "mean", chunk: timedelta | None = None,
             quality: dict[tuple[str, str], dict[datetime, str | None]] | None = None,
             uncertainty: dict[tuple[str, str], dict[datetime, list[float] | None]] | None = None,
             ) -> dict[tuple[str, str], list[tuple[datetime, float | None]]]:
        """Bucketed points per (feed, channel). ``quality`` and ``uncertainty``, when given, are
        filled with each bucket's worst verdict and served bound beside them, so the points keep
        their two-tuple shape."""
        chunks = self._chunks(start, end, bucket, chunk)
        if len(chunks) == 1:
            return self._series_chunk(site, chans, start, end, bucket, fn, quality, uncertainty)
        merged: dict[tuple[str, str], list[tuple[datetime, float | None]]] = {}
        with ThreadPoolExecutor(max_workers=min(self.workers, len(chunks))) as pool:
            parts = list(pool.map(
                lambda c: self._series_chunk(site, chans, c[0], c[1], bucket, fn, quality, uncertainty),
                chunks))
        for part in parts:
            for k, pts in part.items():
                merged.setdefault(k, []).extend(pts)
        for k in merged:
            seen: dict[datetime, float | None] = {}
            for t, v in merged[k]:
                seen.setdefault(t, v)
            merged[k] = sorted(seen.items())
        return merged

    def _read_paced(self, site: str, chans: list[Channel], start: datetime, end: datetime,
                    bucket: int, fn: str, chunk: timedelta,
                    ) -> dict[tuple[str, str], list[tuple[datetime, float | None]]]:
        """Like :meth:`read`, with a fixed chunk and no cap on how many reads it takes."""
        merged: dict[tuple[str, str], list[tuple[datetime, float | None]]] = {}
        edges, lo = [], start
        while lo < end:
            edges.append((lo, min(end, lo + chunk)))
            lo = edges[-1][1]
        with ThreadPoolExecutor(max_workers=max(1, min(self.workers, len(edges)))) as pool:
            parts = list(pool.map(lambda c: self._series_chunk(site, chans, c[0], c[1], bucket, fn), edges))
        for part in parts:
            for k, pts in part.items():
                merged.setdefault(k, []).extend(pts)
        return merged

    def _channel_days(self, c: Channel) -> dict[str, int]:
        """One channel's readings per day, read from the node."""
        if c.first is None or c.last is None:
            return {}
        start = c.first.replace(hour=0, minute=0, second=0, microsecond=0)
        end = c.last.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        chunk = timedelta(days=max(1, int(self.dates_chunk_rows / (_rows_per_day(c) or 1.0))))
        got = self._read_paced(c.site, [c], start, end, 86400, "count", chunk)
        counts: dict[str, int] = {}
        for pts in got.values():
            for t, v in pts:
                if v:
                    day = t.strftime("%Y-%m-%d")
                    counts[day] = counts.get(day, 0) + int(v)
        return counts

    def _days_store(self) -> dict[str, Any]:
        if not self.dates_cache_path:
            return {}
        try:
            data = json.loads(Path(self.dates_cache_path).expanduser().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _days_save(self, key: str, at: float, counts: dict[str, int]) -> None:
        if not self.dates_cache_path:
            return
        path = Path(self.dates_cache_path).expanduser()
        with self._lock:
            data = self._days_store()
            data[key] = {"at": at, "days": counts}
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(path)

    def _days(self, c: Channel) -> dict[str, int]:
        """A channel's days: fresh from memory, else from disk, else read once.

        A stale answer is served while a fresh one is read behind it, so the
        calendar never waits on a scan it has already done once.
        """
        key = f"{c.site}|{c.feed}|{c.channel}"
        now = time.time()
        with self._lock:
            hit = self._dates.get(key)
        if hit is None:
            stored = self._days_store().get(key)
            if isinstance(stored, dict) and isinstance(stored.get("days"), dict):
                hit = (float(stored.get("at") or 0), {str(k): int(v) for k, v in stored["days"].items()})
                with self._lock:
                    self._dates[key] = hit
        if hit is not None:
            if now - hit[0] > self.dates_ttl:
                self._refresh(key, c, block=False)
            return hit[1]
        return self._refresh(key, c, block=True) or {}

    def _refresh(self, key: str, c: Channel, *, block: bool) -> dict[str, int] | None:
        with self._lock:
            pending = self._inflight.get(key)
            if pending is None:
                pending = self._pool().submit(self._read_days, key, c)
                self._inflight[key] = pending
        return pending.result() if block else None

    def _read_days(self, key: str, c: Channel) -> dict[str, int]:
        try:
            counts = self._channel_days(c)
            at = time.time()
            with self._lock:
                self._dates[key] = (at, counts)
            self._days_save(key, at, counts)
            return counts
        finally:
            with self._lock:
                self._inflight.pop(key, None)

    def _pool(self) -> ThreadPoolExecutor:
        if self._background is None:
            self._background = ThreadPoolExecutor(max_workers=2, thread_name_prefix="figure-days")
        return self._background

    def dates(self, site: str, tokens: Iterable[str], feed: str = "") -> list[dict[str, Any]]:
        """The days these channels have readings on, with how many. Cached per channel."""
        counts: dict[str, int] = {}
        for c in self.resolve(site, tokens, feed):
            for day, n in self._days(c).items():
                counts[day] = counts.get(day, 0) + n
        return [{"date": d, "rows": n} for d, n in sorted(counts.items())]

    def warm(self, site: str, tokens: Iterable[str], feed: str = "") -> None:
        """Read these channels' days in the background, so the first calendar is instant."""
        for c in self.resolve(site, tokens, feed):
            key = f"{c.site}|{c.feed}|{c.channel}"
            with self._lock:
                hit = self._dates.get(key)
            if hit is None:
                stored = self._days_store().get(key)
                if isinstance(stored, dict) and time.time() - float(stored.get("at") or 0) < self.dates_ttl:
                    continue
            elif time.time() - hit[0] < self.dates_ttl:
                continue
            self._refresh(key, c, block=False)

    # --- the figure -----------------------------------------------------------
    def window(self, chans: list[Channel], t_from: datetime | None, t_to: datetime | None,
               last: timedelta | None) -> tuple[datetime, datetime, list[str]]:
        notes: list[str] = []
        data_last = max((c.last for c in chans if c.last), default=datetime.now(UTC))
        end = t_to or data_last
        if t_from:
            start = t_from
        elif last:
            start = end - last
        else:
            # Open on when these channels were last doing something: their last day.
            start = end - timedelta(days=1)
            notes.append("opened on when these channels were last doing something")
        if end <= start:
            end = start + timedelta(hours=1)
        start = self._within_budget(chans, start, end, notes)
        return start, end, notes

    def _within_budget(self, chans: list[Channel], start: datetime, end: datetime,
                       notes: list[str]) -> datetime:
        """The start of the newest part of ``start..end`` these channels draw quickly, said."""
        per_day = sum(_rows_per_day(c) for c in chans)
        allowed = max(self.min_window, timedelta(days=self.row_budget / per_day)) if per_day else None
        if allowed is not None and end - start > allowed:
            notes.append(
                f"showing the last {_span_words(allowed)} of the window asked for, which is as "
                "much as these channels draw quickly; narrow the window to see earlier readings"
            )
            return end - allowed
        return start

    # --- where a figure opens -------------------------------------------------
    def _activity_span(self, site: str, chans: list[Channel], bounds: Any,
                       on: date | None = None) -> tuple[datetime, datetime] | None:
        """When the charted channels were DOING something on a day, or None.

        The record's last calendar day unless ``on`` names one (a calendar click). Read at
        :data:`ACTIVITY_PROBE_S` buckets over that one day, and judged by
        :func:`.chart_window.active_span`: departure from the channel's own resting level, so it
        needs nothing declared and works for any channel. The union across channels: if any of
        them was busy, that period belongs on screen.
        """
        from .chart_window import active_span

        if on is None:
            start = bounds.latest.replace(hour=0, minute=0, second=0, microsecond=0)
            if start == bounds.latest:
                start -= timedelta(days=1)
        else:
            start = datetime(on.year, on.month, on.day, tzinfo=UTC)
        got = self.read(site, chans, start, start + timedelta(days=1), ACTIVITY_PROBE_S)
        spans = []
        for pts in got.values():
            found = active_span([(t, float(v)) for t, v in pts if v is not None])
            if found:
                spans.append(found)
        if not spans:
            return None
        began, ended = min(a for a, _ in spans), max(b for _, b in spans)
        if ended <= began:
            # Everything happened at one instant. A sample stands for the bucket it summarises,
            # so that is the window's honest width; a window with none is refused downstream.
            ended = began + timedelta(seconds=ACTIVITY_PROBE_S)
        return began, ended

    def _record_latest(self, site: str, fixtures: str, patterns: Iterable[str]) -> datetime | None:
        """The newest reading anywhere in the site's catalogue, as this figure shows the site.

        Arithmetic on the catalogue already held, so it costs no read. Fixture channels are
        counted only when the figure shows them: a producer that never stops must not make every
        real channel look stale.
        """
        from .figure_fixtures import split

        every = self.readable(site)
        refs = [(c.feed, c.channel) for c in every]
        try:
            keep = set(split(refs, list(patterns), fixtures or "exclude")[0])
        except ValueError:
            keep = set(refs)
        lasts = [c.last for c in every if c.last and (c.feed, c.channel) in keep]
        return max(lasts) if lasts else None

    def _opening(self, site: str, chans: list[Channel], bounds: Any, opening: str,
                 on_day: date | None, fixtures: str, patterns: Iterable[str],
                 ) -> tuple[datetime, datetime, list[str], bool]:
        """Where a figure nobody gave a window opens: ``(start, end, notes, empty_day)``.

        * ``all``: the whole record.
        * ``activity`` with a day: that day's activity; a day where nothing stood out is the
          whole day, said; a day the record never reached is that day, empty, said, with where
          each channel's nearest readings are (``empty_day``).
        * ``activity`` alone, or nothing: the activity on the record's last day. With nothing,
          channels whose record ends before the site's most recent day open on the last stretch
          of their own record instead of a stale sliver, and channels that never overlap open on
          a window holding them all. When no activity stands out, the ordinary default.
        """
        from .chart_window import (
            _window,
            behind_the_record,
            cadence_of,
            default_window,
            drawable_bounds,
            settle,
            window_bounds,
        )

        notes: list[str] = []
        if opening == "all":
            return bounds.earliest, bounds.latest, notes, False

        def settled(lo: datetime, hi: datetime) -> tuple[datetime, datetime]:
            window, moved = settle(_window(lo, hi), bounds=bounds)
            notes.extend(moved)
            return window_bounds(window)

        if on_day is not None:
            span = self._activity_span(site, chans, bounds, on=on_day)
            if span is not None:
                return (*settled(*span), notes, False)
            midnight = datetime(on_day.year, on_day.month, on_day.day, tzinfo=UTC)
            next_day = midnight + timedelta(days=1)
            if bounds.latest < midnight or bounds.earliest >= next_day:
                # The day itself, empty: widening to the record would draw somewhere else.
                for c in chans:
                    if not c.first or not c.last:
                        continue
                    nearest = (f"its first reading is {c.first:%Y-%m-%d %H:%M} UTC" if next_day <= c.first
                               else f"its last reading is {c.last:%Y-%m-%d %H:%M} UTC")
                    notes.append(f"{c.channel} has no readings on {on_day.isoformat()}; {nearest}")
                return midnight, next_day, notes, True
            notes.append(f"nothing in these channels departed from its resting level on "
                         f"{on_day.isoformat()}, so this is the whole day rather than an activity window")
            day_from, day_to = max(midnight, bounds.earliest), min(next_day, bounds.latest)
            if day_to <= day_from:
                return midnight, next_day, notes, False
            return (*settled(day_from, day_to), notes, False)

        spans = {f"{c.feed}:{c.channel}": (c.first, c.last) for c in chans if c.first and c.last}
        drawable = drawable_bounds(spans)
        cadence = max((cadence_of(c.rows, (c.last - c.first).total_seconds())
                       for c in chans if c.first and c.last), default=0.0)

        def ordinary() -> tuple[datetime, datetime]:
            window, opened = default_window(drawable.bounds, cadence=cadence)
            notes.extend([*drawable.notes, *opened])
            return window_bounds(window)

        if opening == "activity":
            span = self._activity_span(site, chans, bounds)
            if span is not None:
                return (*settled(*span), notes, False)
            notes.append("nothing in these channels departed from its resting level on the last "
                         "day of the record, so this is the default window rather than an "
                         "activity window")
            return (*ordinary(), notes, False)

        if drawable.disjoint:
            notes.extend(drawable.notes)
            return drawable.bounds.earliest, drawable.bounds.latest, notes, False
        record_latest = self._record_latest(site, fixtures, patterns)
        if behind_the_record(bounds.latest, record_latest):
            start, end = ordinary()
            names = ", ".join(c.channel for c in chans)
            notes.append(f"the readings of {names} end {bounds.latest.date().isoformat()}, before "
                         f"this site's most recent readings ({record_latest.date().isoformat()}), "
                         "so this is the last stretch of their record")
            return start, end, notes, False
        span = self._activity_span(site, chans, bounds)
        if span is None:
            return (*ordinary(), notes, False)
        start, end = settled(*span)
        notes.extend([*drawable.notes, "opened on when these channels were last doing something, "
                      "rather than on the whole day"])
        return start, end, notes, False

    def facts(self, site: str, chans: list[Channel], start: datetime, end: datetime,
              ) -> dict[tuple[str, str], dict[str, str]]:
        """What produced each channel's readings in this window: its ``source_class`` and
        ``model_ref``, from gold.

        One grouped count over the window, not a probe per channel. A node whose readings carry
        no model column is asked again without it, and one that cannot answer at all leaves the
        figure drawing as measured, which is what it did before it was asked.
        """
        base = {
            "table": SIGNALS_TABLE, "column": "value", "fn": "count",
            "window": {"column": "ts", "start": _iso(start), "end": _iso(end)},
            "filter": self._filter(site, chans), "allow_mixed_units": True,
        }
        value: dict[str, Any] | None = None
        for group in (["feed", "channel", "source_class", "model_ref"], ["feed", "channel", "source_class"]):
            try:
                value = self.door.query("data.aggregate", {**base, "group_by": group})
                break
            except NodeReadError as exc:
                if group[-1] not in str(exc):
                    return {}
        if value is None:
            return {}
        best: dict[tuple[str, str], tuple[float, dict[str, str]]] = {}
        for g in (value.get("data") or {}).get("groups") or []:
            k = (str(g.get("feed") or ""), str(g.get("channel") or ""))
            try:
                n = float(g.get("value") or 0)
            except (TypeError, ValueError):
                n = 0.0
            if k not in best or n > best[k][0]:
                best[k] = (n, {"source_class": str(g.get("source_class") or ""),
                               "model_ref": str(g.get("model_ref") or "")})
        return {k: v for k, (_n, v) in best.items()}

    def record_extent(self, site: str, chans: list[Channel]) -> dict[str, tuple[float, float]]:
        """Each unit's value range over these channels' WHOLE record, for a sweep to hold.

        The one time-unbounded read in this lane (#1827): asked only when a figure holds its
        axis, never for an ordinary figure, and kept until the site's catalogue revision moves,
        since only a new reading can widen it. Grouped by channel so a cached channel is not
        asked again when it is drawn beside a new one.
        """
        rev = self.revision(site)
        want = [c for c in chans if (site, c.feed, c.channel, rev) not in self._record]
        if want:
            got: dict[tuple[str, str], dict[str, float]] = {}
            for fn in ("min", "max"):
                value = self.door.query("data.aggregate", {
                    "table": SIGNALS_TABLE, "column": "value", "fn": fn,
                    "filter": self._filter(site, want), "group_by": ["feed", "channel"],
                    "allow_mixed_units": True,
                })
                for g in (value.get("data") or {}).get("groups") or []:
                    try:
                        v = float(g.get("value"))
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(v):
                        got.setdefault((str(g.get("feed") or ""), str(g.get("channel") or "")), {})[fn] = v
            with self._lock:
                for c in want:
                    lohi = got.get((c.feed, c.channel), {})
                    self._record[(site, c.feed, c.channel, rev)] = (
                        (lohi["min"], lohi["max"]) if {"min", "max"} <= set(lohi) else None)
        out: dict[str, tuple[float, float]] = {}
        for c in chans:
            lohi = self._record.get((site, c.feed, c.channel, rev))
            if lohi is None or not c.unit:
                continue
            lo, hi = out.get(c.unit, lohi)
            out[c.unit] = (min(lo, lohi[0]), max(hi, lohi[1]))
        return out

    def figure(
        self,
        site: str,
        tokens: Iterable[str],
        *,
        feed: str = "",
        t_from: datetime | None = None,
        t_to: datetime | None = None,
        last: timedelta | None = None,
        width: int = 0,
        height: int = 0,
        palette: list[str] | None = None,
        held_extent: Mapping[str, tuple[float, float]] | None = None,
        hold: bool = False,
        title: str = "",
        subtitle: str = "",
        exact: bool = False,
        nudge: str = "",
        factor: float = 0.0,
        at: datetime | None = None,
        bucket: int | None = None,
        log: str = "",
        secondary: str = "",
        rebase_to: str = "",
        bases: Mapping[str, float] | None = None,
        pins: Mapping[int, float] | None = None,
        reserve: float = 0.0,
        names: Mapping[str, str] | None = None,
        fixtures: str = "exclude",
        fixture_patterns: Iterable[str] = (),
        opening: str = "",
        on_day: date | None = None,
        said: Iterable[str] = (),
    ) -> dict[str, Any]:
        """The Figure JSON the appkit ``FigureSource`` contract draws.

        ``hold`` is a sweep: the value axis is held to the channels' whole-record range so it
        does not jump as the window moves (``held_extent`` gives it instead of reading it), and
        the readings are drawn a little past the right edge while the axis still ends at the
        window. The rest are the figure lane's view parameters:

        * ``exact``: a window given by its two ends is taken as given (a drag). Otherwise it is
          brought inside the readings, and the note says so (a typed or restored window).
        * ``nudge`` ``in``/``out`` zooms by ``factor`` (2 in, 0.5 out) around ``at``;
          ``left``/``right`` pans by half the window. Never past the readings.
        * ``bucket`` (seconds) replaces the bucket the window would choose.
        * ``log`` draws that unit's axis on a log scale; ``secondary`` names the unit that takes
          the second axis.
        * ``rebase_to`` (``percent``) draws each series as its change from its first reading,
          or from ``bases[name]``; every unit then shares one axis.
        * ``pins`` labels a held axis at given values; ``reserve`` keeps room above the plot.
        * ``names`` (``{"feed:channel": name}``) is what this graph calls its plots.
        * ``fixtures`` (``exclude``, ``include``, ``only``) against ``fixture_patterns``
          (:mod:`.figure_fixtures`): hidden by default, and said.
        * With no window, where it opens (:meth:`_opening`): ``opening`` ``all`` is the whole
          record, ``activity`` with ``on_day`` that day's activity, and otherwise the channels'
          most recent activity. ``said`` carries notes the caller owes the reader.

        Each drawn series is marked a model when gold says it was predicted, estimated or
        simulated (``modelled``), and ``models`` names their producers.
        """
        from .chart_rebase import REBASE_MODES, rebase
        from .chart_window import Bounds, WindowError, pan, settle, window_bounds, zoom
        from .chart_window import _window as as_window
        from .figure_fixtures import split

        tokens = list(tokens)
        chans, missing = self.resolve_report(site, tokens, feed)
        if not chans:
            raise FigureNote(f"not found at {site}: " + "; ".join(_missing_words(missing)))
        if rebase_to and rebase_to not in REBASE_MODES:
            raise FigureRefused(f"unknown rebase {rebase_to!r}; expected one of {REBASE_MODES}")
        try:
            kept, held_back = split([(c.feed, c.channel) for c in chans], list(fixture_patterns),
                                    fixtures or "exclude")
        except ValueError as exc:
            raise FigureRefused(str(exc)) from None
        withheld = [ch for _f, ch in held_back]
        chans = [c for c in chans if (c.feed, c.channel) in kept]
        if not chans:
            raise FigureRefused(
                f"nothing to draw: {', '.join(withheld)} "
                + ("comes" if len(withheld) == 1 else "come")
                + " from a test-fixture producer, and fixtures are hidden (fixtures=include "
                "shows them)")

        firsts = [c.first for c in chans if c.first]
        lasts = [c.last for c in chans if c.last]
        bounds = Bounds(min(firsts), max(lasts)) if firsts and lasts else None
        empty_day = False
        if t_from or t_to or last or bounds is None:
            start, end, notes = self.window(chans, t_from, t_to, last)
        else:
            start, end, notes, empty_day = self._opening(
                site, chans, bounds, opening, on_day, fixtures, fixture_patterns)
            if not empty_day:
                start = self._within_budget(chans, start, end, notes)
        notes = [*said, *notes]
        try:
            if t_from and t_to and not exact and bounds is not None:
                settled, moved = settle(as_window(start, end), bounds=bounds)
                start, end = window_bounds(settled)
                notes += moved
            if nudge in ("in", "out"):
                zoomed, moved = zoom(as_window(start, end),
                                     factor=factor if factor > 0 else (2.0 if nudge == "in" else 0.5),
                                     at=at, bounds=bounds)
                start, end = window_bounds(zoomed)
                notes += moved
            elif nudge in ("left", "right"):
                panned, moved = pan(as_window(start, end),
                                    fraction=-0.5 if nudge == "left" else 0.5, bounds=bounds)
                start, end = window_bounds(panned)
                notes += moved
            elif nudge:
                raise FigureRefused(f"nudge must be in, out, left or right, got {nudge!r}")
        except WindowError as exc:
            raise FigureRefused(str(exc)) from None

        bucket = bucket or choose_bucket((end - start).total_seconds(), self.target_points)
        # A sweep draws a little past its right edge, so the newest reading is never clipped
        # by the frame it is moving through; the axis still ends at the window.
        read_end = end + (end - start) * SWEEP_AHEAD if hold else end
        graded: dict[tuple[str, str], dict[datetime, str | None]] = {}
        bounded: dict[tuple[str, str], dict[datetime, list[float] | None]] = {}
        got = self.read(site, chans, start, read_end, bucket, quality=graded, uncertainty=bounded)
        # Channels from several feeds in one graph is the twin's core view: a
        # measurement beside the estimate of it. Two names that collide across
        # feeds are told apart by their feed; a name this graph gives a plot wins.
        bare = [c.channel for c in chans]
        given = dict(names or {})
        name_of = {c: given.get(f"{c.feed}:{c.channel}")
                   or (c.channel if bare.count(c.channel) == 1 else f"{c.feed}:{c.channel}")
                   for c in chans}
        from .chart_data import MODELLED_CLASSES

        made = self.facts(site, chans, start, end)
        every = [Series(name=name_of[c], points=got.get((c.feed, c.channel), []), unit=c.unit, mark="line",
                        modelled=made.get((c.feed, c.channel), {}).get("source_class", "") in MODELLED_CLASSES)
                 for c in chans]
        reference = ""
        rebase_bases: dict[str, float] = {}
        if rebase_to:
            rebased = rebase(every, mode=rebase_to, bases=dict(bases or {}) or None)
            for name, why in rebased.refused:
                notes.append(f"{name} was not rebased: {why}")
            if not rebased:
                raise FigureRefused("nothing in that window can be shown as % change: "
                                    + "; ".join(f"{n} {why}" for n, why in rebased.refused))
            every, reference, rebase_bases = list(rebased.series), rebased.reference, dict(rebased.bases)
        # Which units get an axis is the renderer's rule (two labelled axes at
        # most), asked of it here so the figure and its notes agree.
        # Only a third unit is left out; a series with no readings in the window
        # stays, honestly empty, rather than being reported as a unit problem.
        plan = axis_selection(every, secondary_unit=secondary)
        dropped = {so.name for so in plan.dropped}
        kept_names = {so.name for so in every if so.name not in dropped}
        drawn = [c for c in chans if name_of[c] in kept_names]
        skipped = [name_of[c] for c in chans if name_of[c] not in kept_names]
        series_objs = [so for so in every if so.name in kept_names]
        key_of = {name_of[c]: (c.feed, c.channel) for c in chans}
        readout: list[dict[str, Any]] = []
        for so in series_objs:
            q_at = graded.get(key_of.get(so.name, ("", "")), {})
            u_at = bounded.get(key_of.get(so.name, ("", "")), {})
            kept_pts = [(t, v) for t, v in so.points if v is not None]
            readout.append({
                "name": so.name, "unit": so.unit,
                "points": [[int(t.timestamp() * 1000), v] for t, v in kept_pts],
                # Aligned 1:1 with points; None is "not reported", never "good" (MVP-18-A2).
                "quality": [_known_quality(q_at.get(t)) for t, _ in kept_pts],
                # Aligned 1:1 with points: [low, high] in the series' unit, or None where the
                # node claimed no bound. None is "not reported", never 0 (ADR-265 D7).
                "uncertainty": [u_at.get(t) for t, _ in kept_pts],
            })
        marks = figure_marks(series_objs, graded, key_of, bucket)
        if not any(r["points"] for r in readout) and not empty_day:
            raise FigureNote(f"nothing to draw for {', '.join(name_of[c] for c in drawn)} "
                             f"between {_iso(start)} and {_iso(end)}")
        if missing:
            notes.append(f"not found at {site}: " + "; ".join(_missing_words(missing)))
        if withheld:
            notes.append(f"{', '.join(withheld)} {'is a' if len(withheld) == 1 else 'are'} "
                         "test-fixture channel" + ("" if len(withheld) == 1 else "s")
                         + ", hidden; fixtures=include shows them")
        if hold and not held_extent:
            held_extent = self.record_extent(site, drawn)
        colours = ({name_of[c]: palette[i % len(palette)] for i, c in enumerate(drawn)}
                   if palette else None)
        units = [u for u in (plan.leading, plan.secondary) if u]
        log_units = tuple(u for u in set(units) if u == log) if log else ()
        svg = render_svg(
            series_objs,
            title=title or ", ".join(name_of[c] for c in drawn),
            subtitle=reference or subtitle,
            # What a reader needs: whose readings, and how they were summarised. Which
            # storage tier served them is in ``served.source``, for programs.
            provenance=f"{site} · {_interval(bucket)} means",
            geometry=Geometry.for_width(width, height=height) if width else None,
            series_colours=colours,
            held_extent=held_extent or None,
            held_labels=dict(pins) if pins else None,
            title_reserve=max(0.0, reserve),
            secondary_unit=secondary,
            log_units=log_units,
            window=(start, end),
            marks=hatch_marks(marks) or None,
        )
        extent: dict[str, list[float]] = {}
        for so in series_objs:
            vals = [v for _, v in so.points if v is not None and math.isfinite(v)]
            if vals and so.unit:
                lo, hi = extent.get(so.unit, [vals[0], vals[0]])
                extent[so.unit] = [min(lo, *vals), max(hi, *vals)]
        if skipped:
            notes.append(f"left out {', '.join(skipped)}: a third unit, and a figure has two axes")
        window = {"from": start.isoformat(), "to": end.isoformat()}
        # The first and last reading drawn, across every plot: what a run is framed to (the
        # chart page reads it as readout.extent). Nothing is cut; a quiet stretch inside stays a gap.
        drawn_ms = [pt[0] for r in readout for pt in r.get("points") or []]
        drawn_extent = (
            {"first": datetime.fromtimestamp(min(drawn_ms) / 1000, UTC).isoformat(),
             "last": datetime.fromtimestamp(max(drawn_ms) / 1000, UTC).isoformat()}
            if drawn_ms else None
        )
        return {
            "svg": svg,
            "window": window,
            "bounds": {
                "from": (min(firsts) if firsts else start).isoformat(),
                "to": (max(lasts) if lasts else end).isoformat(),
            },
            "units": sorted({c.unit for c in drawn if c.unit}),
            "axes": {"leading": plan.leading, "secondary": plan.secondary},
            "log": list(log_units),
            "extent": extent,
            **({"held": {u: [float(lo), float(hi)] for u, (lo, hi) in held_extent.items()}}
               if hold and held_extent else {}),
            **({"pinned": {str(i): float(v) for i, v in pins.items()}} if pins else {}),
            "rebased": rebase_to or "",
            "reference": reference,
            **({"rebase_bases": rebase_bases} if rebase_bases else {}),
            "fixtures": {"shown": fixtures or "exclude", "withheld": withheld},
            # Which drawn lines are models, and whose: a reader comparing a measurement with a
            # prediction needs to know the answer came from a model and not an instrument.
            "modelled": sorted(so.name for so in series_objs if so.modelled),
            "models": sorted({made.get(key_of[so.name], {}).get("model_ref", "")
                              for so in series_objs} - {""}),
            "readout": {"from": window["from"], "to": window["to"], "series": readout,
                        **({"extent": drawn_extent} if drawn_extent else {})},
            "kind": "line",
            # Held, stale, suspect and gap spans in the drawn window (MVP-18-A1), drawn as a
            # neutral "—" hatch in the SVG and overlaid the same way by the browser.
            "marks": marks,
            "notes": notes,
            "missing": missing,
            "served": {"bucket": _interval(bucket), "source": f"gold.{SIGNALS_TABLE}"},
        }


def _bound(served: object) -> list[float] | None:
    """A served bound as ``[low, high]``, or None when nothing is claimable."""
    if not isinstance(served, dict):
        return None
    low, high = served.get("low"), served.get("high")
    if low is None or high is None:
        return None
    return [float(low), float(high)]


def _known_quality(value: Any) -> str | None:
    from axiom.extensions.builtins.data_platform.company import QUALITY

    return value if isinstance(value, str) and value in QUALITY else None


def figure_marks(
    series: list[Any],
    graded: Mapping[tuple[str, str], Mapping[datetime, str | None]],
    key_of: Mapping[str, tuple[str, str]],
    bucket: int,
) -> list[dict[str, Any]]:
    """The marked spans of a figure's series: ``[{"mark","start","end","reason","series"}]``.

    A bucket the node returned with no value had rows whose values were withheld (gold
    nulls a reading a verdict refuses, ADR-132 D3): held. A bucket's worst verdict marks
    it stale or suspect. A long run of buckets the node did not return at all is a gap.
    Each span ends where its last bucket ends.
    """
    from axiom.extensions.builtins.data_platform.marks import bucket_marks, mark_spans

    step = timedelta(seconds=bucket)
    out: list[dict[str, Any]] = []
    for so in series:
        q_at = graded.get(key_of.get(so.name, ("", "")), {})
        pts = [{"t": t, "value": v, "quality": q_at.get(t), "held": v is None} for t, v in so.points]
        for span in mark_spans(pts):
            out.append({"mark": span["mark"], "start": _iso(span["start"]),
                        "end": _iso(span["end"] + step), "reason": span["reason"], "series": so.name})
        present = [{"channel": so.name, "ts": _iso(t), "n": 1, "held": 0} for t, _ in so.points]
        for span in bucket_marks(present, step_s=bucket):
            out.append({"mark": "gap", "start": span["start"], "end": span["end"],
                        "reason": span["reason"], "series": so.name})
    out.sort(key=lambda m: (str(m["start"]), str(m["series"])))
    return out


#: The marks a figure hatches: data that is absent or not current, never a status colour (DC-11).
HATCHED = ("held", "stale", "gap")


def hatch_marks(marks: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Data marks as chart marks: a neutral hatch labelled "—" over each held, stale or gap span."""
    return [{"type": "hatch", "axis": "x", "from": m["start"], "to": m["end"], "label": "\u2014",
             "title": f"{m.get('series') or ''} {m['mark']}: {m.get('reason') or ''}".strip()}
            for m in marks if m.get("mark") in HATCHED]


__all__ = [
    "figure_marks",
    "hatch_marks",
    "Channel",
    "DataDoor",
    "FigureNote",
    "FigureRefused",
    "NodeFigureSource",
    "NodeReadError",
    "SiteRefused",
    "choose_bucket",
    "key_from_vault",
]
