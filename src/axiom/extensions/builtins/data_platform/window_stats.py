# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Statistics over a window of readings: computed here, with no database and no model.

``data.stats`` reads the readings of a few channels over a bounded span and hands them to
:func:`compute`. Everything a person asks of a window is worked out here, deterministically:

- of one window: how many readings, their mean, scatter (standard deviation and variance), least
  and greatest, first and last time, and the rate of change with time (a least-squares line, its
  slope per second and the slope's standard error);
- of rolling windows over the span: the same, one row per window;
- across channels: the mean of the channels' means and how far the channels sit from it;
- a ranking by a rule the caller passes as data, and the longer span adjacent passing windows make.

Three things it will not do, each of which a chat answer once did:

- **Call two readings a standard deviation.** Below a declared minimum of readings the scatter and
  the slope are ``None`` with the reason ``too_few_readings`` and the count.
- **Call a stored reading a mean.** What a reading *is* comes from the feed's declared derivation
  label, quoted; how often one is stored is measured from the span and labelled as measured.
- **Call scatter an uncertainty.** The mean's uncertainty comes from what the readings declared,
  through :mod:`axiom.uncertainty.serving`: a source shared by every reading does not average
  away, a magnitude with no sources gives a range, and nothing declared is ``claimable: false``.
  The scatter of the readings is reported beside it under its own name.

No threshold lives here. Every limit a ranking uses is an argument.
"""

from __future__ import annotations

import math
from bisect import bisect_left
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

#: The most windows one call returns. Over it the call is refused, never cut short.
MAX_WINDOWS = 1_000
#: The most readings one call reads. Over it the call is refused, never sampled.
MAX_READINGS = 200_000
#: Fewer readings than this and the scatter and the slope are withheld (an argument: ``min_readings``).
MIN_READINGS_DEFAULT = 5
#: The least ``min_readings`` may be set to: a slope's standard error needs three readings.
MIN_READINGS_FLOOR = 3
#: The reason a statistic is withheld for want of readings.
TOO_FEW = "too_few_readings"
#: Windows shown in the text table; every window is in ``data.windows``.
TEXT_WINDOWS = 25

SCATTER_NOTE = "std and variance are the scatter of the readings, not the uncertainty of the mean"
MEASURED_FROM_SPAN = "measured from this span"

#: The keys a ranking rule may carry.
RANK_KEYS = ("channel", "target", "tolerance", "max_abs_slope", "max_spread", "min_n", "top", "order_by")
RANK_ORDERS = ("deviation", "abs_slope", "spread", "n")
RANK_TOP_DEFAULT = 5


class StatsError(ValueError):
    """A request that cannot be answered as asked; the message says what to change."""


@dataclass(frozen=True)
class Reading:
    """One stored reading: its time (seconds since the epoch), its value, and what it declared
    about how well it is known (``u``: a magnitude; ``terms``: ``(symbol, coefficient,
    independent)`` for each declared source)."""

    t: float
    value: float
    u: float | None = None
    terms: tuple[tuple[str, float, bool], ...] = ()


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _acc(values: Sequence[float]) -> list[float]:
    out, total = [0.0], 0.0
    for v in values:
        total += v
        out.append(total)
    return out


class _Extreme:
    """The least or greatest of any index range, from per-block answers."""

    BLOCK = 256

    def __init__(self, values: Sequence[float], fn) -> None:
        self.values, self.fn = values, fn
        self.blocks = [fn(values[i:i + self.BLOCK]) for i in range(0, len(values), self.BLOCK)]

    def of(self, i: int, j: int) -> float | None:
        if j <= i:
            return None
        first, last = -(-i // self.BLOCK), j // self.BLOCK
        if first >= last:
            return self.fn(self.values[i:j])
        parts = list(self.blocks[first:last])
        if i < first * self.BLOCK:
            parts.append(self.fn(self.values[i:first * self.BLOCK]))
        if last * self.BLOCK < j:
            parts.append(self.fn(self.values[last * self.BLOCK:j]))
        return self.fn(parts)


class _Channel:
    """One channel's readings in time order, with the running sums any window is answered from."""

    def __init__(self, member: Mapping[str, Any], readings: Sequence[Reading], origin: float) -> None:
        self.member = dict(member)
        rs = sorted(readings, key=lambda r: r.t)
        self.times = [r.t for r in rs]
        self.values = [r.value for r in rs]
        n = len(rs)
        # Sums are taken about the channel's own centre and the span's start, so a small
        # scatter on a large value, late in a long span, is not lost to rounding.
        self.centre = (math.fsum(self.values) / n) if n else 0.0
        x = [t - origin for t in self.times]
        y = [v - self.centre for v in self.values]
        self.sx, self.sy = _acc(x), _acc(y)
        self.sxx = _acc([a * a for a in x])
        self.syy = _acc([b * b for b in y])
        self.sxy = _acc([a * b for a, b in zip(x, y, strict=True)])
        self.least, self.greatest = _Extreme(self.values, min), _Extreme(self.values, max)
        # What each reading declared about itself, in the three kinds (spec-uncertainty §2.4):
        # sources (structured), a magnitude only (loose), or nothing.
        structured = [1.0 if r.terms else 0.0 for r in rs]
        loose = [r.u if (not r.terms and r.u is not None) else None for r in rs]
        self.n_structured = _acc(structured)
        self.n_loose = _acc([0.0 if u is None else 1.0 for u in loose])
        self.loose_u = _acc([0.0 if u is None else abs(u) for u in loose])
        self.loose_uu = _acc([0.0 if u is None else u * u for u in loose])
        self.symbols: dict[tuple[str, bool], tuple[list[float], list[float]]] = {}
        keys = {(sym, bool(ind)) for r in rs for sym, _, ind in r.terms}
        for key in sorted(keys):
            a = [math.fsum(c for s, c, ind in r.terms if (s, bool(ind)) == key) for r in rs]
            # Within one reading a symbol named twice is one source, so its coefficients add.
            self.symbols[key] = (_acc(a), _acc([v * v for v in a]))

    @property
    def name(self) -> str:
        return str(self.member.get("channel"))

    @property
    def unit(self) -> str | None:
        return self.member.get("unit") or None

    def span(self, a: float, b: float) -> tuple[int, int]:
        return bisect_left(self.times, a), bisect_left(self.times, b)

    def cadence(self) -> dict[str, Any]:
        """How often a reading is stored: the median gap between successive readings in the span."""
        gaps = sorted(b - a for a, b in zip(self.times, self.times[1:], strict=False) if b > a)
        if not gaps:
            return {"seconds_per_reading": None, "readings_per_second": None,
                    "basis": "not measurable from fewer than two readings in this span"}
        mid = len(gaps) // 2
        gap = gaps[mid] if len(gaps) % 2 else (gaps[mid - 1] + gaps[mid]) / 2
        return {"seconds_per_reading": gap, "readings_per_second": 1.0 / gap, "basis": MEASURED_FROM_SPAN}


def mean_uncertainty(parts: Sequence[tuple[_Channel, int, int]]) -> dict[str, Any]:
    """The uncertainty of the mean of the channels' means over each channel's index range.

    One channel is the plain case. Each reading weighs ``1 / (channels x its channel's readings)``.
    A source declared shared adds across every reading that names it (across channels too: one
    calibration bath behind four sensors is one source); a per-reading source adds in quadrature;
    a bare magnitude is bounded, not combined; a reading that declared nothing is counted outside
    the bound. Correlation is never assumed: it is what the shared symbols say.
    """
    from axiom.uncertainty.serving import combine_structured

    live = [(ch, i, j) for ch, i, j in parts if j > i]
    shared: dict[str, float] = {}
    apart: dict[str, float] = {}
    loose_n = structured_n = total = 0
    loose_u = loose_uu = 0.0
    for ch, i, j in live:
        w = 1.0 / (len(live) * (j - i))
        total += j - i
        for (symbol, independent), (a, aa) in ch.symbols.items():
            if independent:
                apart[symbol] = apart.get(symbol, 0.0) + w * w * (aa[j] - aa[i])
            else:
                shared[symbol] = shared.get(symbol, 0.0) + w * (a[j] - a[i])
        structured_n += round(ch.n_structured[j] - ch.n_structured[i])
        loose_n += round(ch.n_loose[j] - ch.n_loose[i])
        loose_u += w * (ch.loose_u[j] - ch.loose_u[i])
        loose_uu += w * w * (ch.loose_uu[j] - ch.loose_uu[i])
    terms = {s: math.hypot(shared.get(s, 0.0), math.sqrt(max(apart.get(s, 0.0), 0.0)))
             for s in sorted(set(shared) | set(apart))}
    terms = {s: c for s, c in terms.items() if c}
    return combine_structured(
        terms=terms, loose_quantified=loose_n, loose_sum_u=loose_u, loose_sum_sq=loose_uu,
        unquantified=total - structured_n - loose_n, structured_rows=structured_n, scale=1.0, fn="mean",
    ).payload()


def _withheld(statistic: str, reason: str, n: int, minimum: int | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"statistic": statistic, "reason": reason, "n": n}
    if minimum is not None:
        out["minimum"] = minimum
    return out


def _stats(ch: _Channel, a: float, b: float, *, min_readings: int, population: bool) -> dict[str, Any]:
    """The statistics of one channel over ``[a, b)``."""
    i, j = ch.span(a, b)
    n = j - i
    out: dict[str, Any] = {"n": n, "mean": None, "std": None, "variance": None, "min": None, "max": None,
                           "first_ts": None, "last_ts": None, "slope": None, "withheld": [],
                           "uncertainty": mean_uncertainty([(ch, i, j)])}
    if n == 0:
        out["withheld"] = [_withheld(s, "no_readings", 0) for s in ("mean", "std", "variance", "slope")]
        return out
    sy = ch.sy[j] - ch.sy[i]
    out["mean"] = ch.centre + sy / n
    out["min"], out["max"] = ch.least.of(i, j), ch.greatest.of(i, j)
    out["first_ts"], out["last_ts"] = iso(ch.times[i]), iso(ch.times[j - 1])
    if n < min_readings:
        out["withheld"] = [_withheld(s, TOO_FEW, n, min_readings) for s in ("std", "variance", "slope")]
        return out
    syy = max((ch.syy[j] - ch.syy[i]) - sy * sy / n, 0.0)
    out["variance"] = syy / (n if population else n - 1)
    out["std"] = math.sqrt(out["variance"])
    sx = ch.sx[j] - ch.sx[i]
    sxx = (ch.sxx[j] - ch.sxx[i]) - sx * sx / n
    if sxx <= 0:
        out["withheld"].append(_withheld("slope", "no_time_spread", n))
        return out
    sxy = (ch.sxy[j] - ch.sxy[i]) - sx * sy / n
    slope = sxy / sxx
    residual = max(syy - slope * sxy, 0.0)
    out["slope"] = {"value": slope, "unit": f"{ch.unit}/s" if ch.unit else "per second",
                    "stderr": math.sqrt(residual / (n - 2) / sxx)}
    return out


def _across(channels: Sequence[_Channel], a: float, b: float, per: Mapping[str, dict[str, Any]],
            *, population: bool) -> dict[str, Any] | None:
    """The mean of the channels' means and how far the channels sit from it; ``None`` for one channel."""
    if len(channels) < 2:
        return None
    units = sorted({c.unit or "" for c in channels})
    if len(units) > 1:
        return {"channels": len(channels), "mean": None, "max_deviation": None, "std": None, "unit": None,
                "withheld": [{"statistic": "across", "reason": "mixed_units", "units": units}],
                "uncertainty": None}
    live = [c for c in channels if per[c.name]["n"]]
    means = [per[c.name]["mean"] for c in live]
    k = len(means)
    out: dict[str, Any] = {"channels": k, "mean": None, "max_deviation": None, "std": None,
                           "unit": units[0] or None, "withheld": [],
                           "uncertainty": mean_uncertainty([(c, *c.span(a, b)) for c in live])}
    if k == 0:
        out["withheld"] = [_withheld("across", "no_readings", 0)]
        return out
    centre = math.fsum(means) / k
    out["mean"] = centre
    if k < 2:
        out["withheld"] = [{"statistic": s, "reason": "too_few_channels", "channels": k, "minimum": 2}
                           for s in ("max_deviation", "std")]
        return out
    out["max_deviation"] = max(abs(m - centre) for m in means)
    if k < MIN_READINGS_FLOOR:
        out["withheld"] = [{"statistic": "std", "reason": "too_few_channels", "channels": k,
                            "minimum": MIN_READINGS_FLOOR}]
        return out
    out["std"] = math.sqrt(math.fsum((m - centre) ** 2 for m in means) / (k if population else k - 1))
    return out


def _window(channels: Sequence[_Channel], a: float, b: float, *, min_readings: int,
            population: bool) -> dict[str, Any]:
    per = {c.name: _stats(c, a, b, min_readings=min_readings, population=population) for c in channels}
    return {"start": iso(a), "end": iso(b), "channels": per,
            "across": _across(channels, a, b, per, population=population)}


def window_count(span_s: float, window_s: float, step_s: float) -> int:
    """How many whole windows of ``window_s`` fit in ``span_s`` when each starts ``step_s`` after the last."""
    if window_s > span_s:
        return 0
    return int(math.floor((span_s - window_s) / step_s + 1e-9)) + 1


def check_windows(span_s: float, window_s: float | None, step_s: float | None) -> None:
    """Refuse a rolling request that fits no window, or more than :data:`MAX_WINDOWS` of them."""
    if window_s is None:
        if step_s is not None:
            raise StatsError("a step needs a window: pass --window (for example 60s) with --step")
        return
    if window_s <= 0 or (step_s is not None and step_s <= 0):
        raise StatsError("the window and the step are lengths of time greater than zero, for example 60s and 10s")
    if window_s > span_s:
        raise StatsError(f"the window ({window_s:g} s) is longer than the span to read ({span_s:g} s); "
                         "shorten --window or widen --start/--end")
    count = window_count(span_s, window_s, step_s or window_s)
    if count > MAX_WINDOWS:
        least = math.ceil((span_s - window_s) / (MAX_WINDOWS - 1))
        raise StatsError(
            f"refused: {count:,} windows is over the limit of {MAX_WINDOWS:,} for one call, and none are "
            f"left out to fit; use a longer --step (at least {least:,} s for this span) or a shorter span")


def check_rank(rank: Any) -> dict[str, Any] | None:
    """The ranking rule as given, or a refusal naming the key that is not one."""
    if rank is None or rank == "" or rank == {}:
        return None
    if isinstance(rank, str):
        import json

        try:
            rank = json.loads(rank)
        except ValueError as exc:
            raise StatsError(f"the ranking rule is not JSON ({exc}); for example "
                             '\'{"max_abs_slope": 0.01, "min_n": 300}\'') from None
    if not isinstance(rank, Mapping):
        raise StatsError(f"the ranking rule is a mapping with any of: {', '.join(RANK_KEYS)}")
    unknown = sorted(k for k in rank if k not in RANK_KEYS)
    if unknown:
        raise StatsError(f"{', '.join(map(repr, unknown))} is not a ranking rule; use any of: "
                         f"{', '.join(RANK_KEYS)}")
    if ("target" in rank) != ("tolerance" in rank):
        raise StatsError("a ranking by target needs both target and tolerance")
    order = rank.get("order_by")
    if order is not None and order not in RANK_ORDERS:
        raise StatsError(f"order_by is one of {', '.join(RANK_ORDERS)}; not {order!r}")
    out = dict(rank)
    for key in ("target", "tolerance", "max_abs_slope", "max_spread"):
        if key in out:
            try:
                out[key] = float(out[key])
            except (TypeError, ValueError):
                raise StatsError(f"{key} is a number; not {out[key]!r}") from None
    for key in ("min_n", "top"):
        if key in out:
            try:
                out[key] = int(out[key])
            except (TypeError, ValueError):
                raise StatsError(f"{key} is a whole number; not {out[key]!r}") from None
    return out


def _judge(window: Mapping[str, Any], rule: Mapping[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Each declared rule against one window: ``(reasons, the measures it was judged on)``."""
    per: Mapping[str, dict[str, Any]] = window["channels"]
    across = window.get("across")
    named = rule.get("channel")
    one = per.get(named) if named else (next(iter(per.values())) if len(per) == 1 else None)
    reasons: list[dict[str, Any]] = []
    measures: dict[str, Any] = {}

    def say(name: str, value: Any, limit: Any, passed: bool, why: str) -> None:
        reasons.append({"rule": name, "passed": bool(passed), "value": value, "limit": limit, "why": why})

    if "min_n" in rule:
        fewest = min((s["n"] for s in per.values()), default=0)
        measures["n"] = fewest
        say("min_n", fewest, rule["min_n"], fewest >= rule["min_n"],
            f"the fewest readings in a channel is {fewest}")
    if "target" in rule:
        centre = one["mean"] if one is not None else (across or {}).get("mean")
        of = named or ("the one channel" if one is not None else "the mean across the channels")
        if centre is None:
            say("target", None, rule["tolerance"], False, f"{of} has no mean in this window")
        else:
            off = abs(centre - rule["target"])
            measures["deviation"] = off
            say("target", centre, rule["tolerance"], off <= rule["tolerance"],
                f"{of} is {off:.6g} from the target {rule['target']:g}")
    if "max_abs_slope" in rule:
        slopes = [one["slope"]] if (named and one is not None) else [s["slope"] for s in per.values()]
        if not slopes or any(s is None for s in slopes):
            say("max_abs_slope", None, rule["max_abs_slope"], False,
                "a rate of change was withheld in this window (too few readings)")
        else:
            steepest = max(abs(s["value"]) for s in slopes)
            measures["abs_slope"] = steepest
            say("max_abs_slope", steepest, rule["max_abs_slope"], steepest <= rule["max_abs_slope"],
                f"the steepest rate of change is {steepest:.6g} per second")
    if "max_spread" in rule:
        spread = (across or {}).get("max_deviation")
        if spread is None:
            say("max_spread", None, rule["max_spread"], False,
                "there is no spread across channels here (it needs two or more channels in one unit)")
        else:
            measures["spread"] = spread
            say("max_spread", spread, rule["max_spread"], spread <= rule["max_spread"],
                f"the channel farthest from the mean across them is {spread:.6g} away")
    return reasons, measures


def _rank(windows: Sequence[dict[str, Any]], rule: Mapping[str, Any], channels: Sequence[_Channel],
          *, min_readings: int, population: bool) -> dict[str, Any]:
    if rule.get("channel") and rule["channel"] not in {c.name for c in channels}:
        raise StatsError(f"the ranking names channel {rule['channel']!r}, which is not one of the channels "
                         f"read ({', '.join(c.name for c in channels)})")
    judged = []
    for index, w in enumerate(windows):
        reasons, measures = _judge(w, rule)
        if reasons and all(r["passed"] for r in reasons):
            judged.append((index, w, reasons, measures))
    order = rule.get("order_by") or next(
        (o for o, key in (("deviation", "target"), ("abs_slope", "max_abs_slope"), ("spread", "max_spread"))
         if key in rule), "n")

    def key(item):
        index, _w, _r, measures = item
        value = measures.get(order)
        if order == "n":
            return (-(value or 0), index)
        return (math.inf if value is None else value, index)

    top = max(1, int(rule.get("top") or RANK_TOP_DEFAULT))
    best = [{**w, "reasons": reasons} for _i, w, reasons, _m in sorted(judged, key=key)[:top]]

    merged: list[dict[str, Any]] = []
    run: list[tuple[int, dict[str, Any]]] = []

    def close() -> None:
        if not run:
            return
        a = datetime.fromisoformat(run[0][1]["start"].replace("Z", "+00:00")).timestamp()
        b = datetime.fromisoformat(run[-1][1]["end"].replace("Z", "+00:00")).timestamp()
        merged.append({**_window(channels, a, b, min_readings=min_readings, population=population),
                       "windows": len(run), "seconds": b - a})

    for index, w, _reasons, _measures in judged:
        if run and index != run[-1][0] + 1:
            close()
            run = []
        run.append((index, w))
    close()
    merged.sort(key=lambda m: (-m["seconds"], m["start"]))
    return {"rule": dict(rule), "order_by": order, "windows": len(windows), "qualified": len(judged),
            "best": best, "merged": merged[:top]}


def _rate_words(cadence: Mapping[str, Any]) -> str:
    gap = cadence.get("seconds_per_reading")
    if gap is None:
        return "how often a reading is stored could not be measured (fewer than two readings in this span)"
    basis = cadence.get("basis") or MEASURED_FROM_SPAN
    if gap >= 1.0:
        return f"one stored reading every {gap:.4g} s ({basis})"
    return f"{1.0 / gap:.4g} stored readings a second ({basis})"


def derivation_words(derivations: Mapping[str, int] | None) -> str:
    """What a stored reading is, in the feed's own declared words, quoted and never interpreted."""
    labels = [k for k in (derivations or {}) if k]
    if not labels:
        return ("the feed declares no derivation, so whether a reading is one instant, a mean or a "
                "peak is not stated")
    quoted = " or ".join(f'"{label}"' for label in labels)
    says_mean = any(word in label.lower() for label in labels for word in ("mean", "average"))
    tail = "" if says_mean else ", which is not stated to be a mean"
    return f"each is what the feed declares as {quoted}{tail}"


def reading_line(feed: str | None, cadence: Mapping[str, Any], derivations: Mapping[str, int] | None) -> str:
    """One plain sentence saying what a stored reading of ``feed`` is."""
    head = f"{feed}: " if feed else ""
    return f"{head}{_rate_words(cadence)}; {derivation_words(derivations)}."


def compute(
    members: Sequence[tuple[Mapping[str, Any], Sequence[Reading], Mapping[str, int] | None]],
    *,
    start: float,
    end: float,
    window_s: float | None = None,
    step_s: float | None = None,
    min_readings: int = MIN_READINGS_DEFAULT,
    population: bool = False,
    rank: Any = None,
) -> dict[str, Any]:
    """The statistics of ``members`` (``(channel, its readings, its derivation labels)``) over ``[start, end)``."""
    if min_readings < MIN_READINGS_FLOOR:
        raise StatsError(
            f"min_readings is at least {MIN_READINGS_FLOOR}: a standard deviation or a rate of change "
            "from fewer readings is not one")
    span_s = end - start
    if span_s <= 0:
        raise StatsError("the span ends before it starts; pass a start earlier than the end")
    check_windows(span_s, window_s, step_s)
    rule = check_rank(rank)
    if rule is not None and window_s is None:
        raise StatsError("a ranking ranks windows: pass --window (and --step) with it")
    total = sum(len(readings) for _m, readings, _d in members)
    if total > MAX_READINGS:
        raise StatsError(
            f"refused: the span holds {total:,} readings for these channels, over the limit of "
            f"{MAX_READINGS:,} for one call, and none are left out to fit; narrow the span or name fewer channels")

    channels = [_Channel(member, readings, start) for member, readings, _d in members]
    whole = _window(channels, start, end, min_readings=min_readings, population=population)
    described = []
    lines: list[str] = []
    for ch, (_member, _readings, derivations) in zip(channels, members, strict=True):
        cadence = ch.cadence()
        labels = {str(k): int(v) for k, v in (derivations or {}).items() if k}
        line = reading_line(ch.member.get("feed"), cadence, labels)
        if line not in lines:
            lines.append(line)
        described.append({
            "channel": ch.name, "feed": ch.member.get("feed"), "unit": ch.unit, "role": ch.member.get("role"),
            "derivation": next(iter(labels), None) if len(labels) == 1 else (sorted(labels) or None),
            "derivations": labels, "cadence": cadence, "reading_is": line,
            "stats": whole["channels"][ch.name],
        })

    data: dict[str, Any] = {
        "span": {"start": iso(start), "end": iso(end)},
        "window_seconds": window_s, "step_seconds": (step_s or window_s) if window_s else None,
        "min_readings": min_readings, "spread": "population" if population else "sample",
        "scatter": SCATTER_NOTE,
        "channels": described, "across": whole["across"], "what_a_reading_is": lines,
        "bounds": {"max_windows": MAX_WINDOWS, "max_readings": MAX_READINGS, "readings_read": total},
    }
    if window_s is not None:
        step = step_s or window_s
        count = window_count(span_s, window_s, step)
        data["windows"] = [
            _window(channels, start + k * step, start + k * step + window_s,
                    min_readings=min_readings, population=population)
            for k in range(count)
        ]
        if rule is not None:
            data["ranking"] = _rank(data["windows"], rule, channels,
                                    min_readings=min_readings, population=population)
    data["withheld"] = _withheld_summary(data)
    return data


def _short(stats: Mapping[str, Any]) -> bool:
    return any(w.get("reason") == TOO_FEW for w in stats.get("withheld") or ())


def _withheld_summary(data: Mapping[str, Any]) -> dict[str, Any] | None:
    """How much of the answer had too few readings, as data; ``None`` when none did."""
    short = [(c["channel"], c["stats"]["n"]) for c in data["channels"] if _short(c["stats"])]
    windows = [w for w in data.get("windows") or () if any(_short(s) for s in w["channels"].values())]
    if not short and not windows:
        return None
    return {"reason": TOO_FEW, "minimum": data["min_readings"],
            "statistics": ["std", "variance", "slope"],
            "channels": [{"channel": name, "n": n} for name, n in short],
            "windows": len(windows), "of_windows": len(data.get("windows") or ())}


# ---------------------------------------------------------------------------
# what a person reads
# ---------------------------------------------------------------------------


def _num(value: Any) -> str:
    if value is None:
        return "-"
    return f"{value:.6g}" if isinstance(value, (int, float)) else str(value)


def _why_not(stats: Mapping[str, Any], statistic: str) -> str:
    for w in stats.get("withheld") or ():
        if w.get("statistic") == statistic:
            if w.get("reason") == TOO_FEW:
                return f"withheld: too few readings ({w['n']}, fewer than {w['minimum']})"
            return "withheld: " + str(w.get("reason", "")).replace("_", " ")
    return "-"


def _slope_words(stats: Mapping[str, Any]) -> str:
    slope = stats.get("slope")
    if slope is None:
        return _why_not(stats, "slope")
    return f"{slope['value']:.4g} ± {slope['stderr']:.2g} {slope['unit']}"


def _span_words(span: Mapping[str, Any]) -> str:
    return f"{span['start']} to {span['end']}"


def summary_lines(data: Mapping[str, Any]) -> list[str]:
    """The plain lines that go with the table: what was read, what a reading is, what was withheld."""
    lines: list[str] = []
    n = sum(c["stats"]["n"] for c in data["channels"])
    lines.append(f"{n:,} readings of {len(data['channels'])} channel(s), {_span_words(data['span'])}.")
    across = data.get("across")
    if across and across.get("mean") is not None:
        unit = f" {across['unit']}" if across.get("unit") else ""
        spread = (f"; the farthest channel is {_num(across['max_deviation'])}{unit} from it"
                  if across.get("max_deviation") is not None else "")
        lines.append(f"Across the {across['channels']} channels the mean is {_num(across['mean'])}{unit}{spread}.")
    elif across and across.get("withheld"):
        lines.append("The channels are not in one unit, so no mean across them is given.")
    if data.get("windows") is not None:
        lines.append(f"{len(data['windows'])} windows of {data['window_seconds']:g} s, "
                     f"one every {data['step_seconds']:g} s.")
    ranking = data.get("ranking")
    if ranking:
        if ranking["qualified"]:
            longest = ranking["merged"][0]
            lines.append(
                f"{ranking['qualified']} of {ranking['windows']} windows pass the rule. The longest stretch "
                f"of adjacent passing windows is {longest['start']} to {longest['end']} "
                f"({longest['seconds']:g} s).")
        else:
            lines.append(f"None of the {ranking['windows']} windows passes the rule.")
    lines.extend(data["what_a_reading_is"])
    withheld = data.get("withheld")
    if withheld:
        minimum = withheld["minimum"]
        for c in withheld["channels"]:
            lines.append(
                f"{c['channel']} has {c['n']} readings in the span, fewer than {minimum}: its standard "
                "deviation, variance and rate of change are withheld (too few readings), not estimated.")
        if withheld["windows"]:
            lines.append(
                f"{withheld['windows']} of {withheld['of_windows']} windows have fewer than {minimum} "
                "readings in a channel: the standard deviation, variance and rate of change are withheld "
                "there (too few readings).")
    if not any(c["stats"]["uncertainty"].get("claimable") for c in data["channels"]):
        lines.append("No reading reported an uncertainty, so none is claimed for a mean; the scatter "
                     "(std) is how much the readings vary, not how well the mean is known.")
    return lines


def _channel_table(data: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[tuple]]:
    from axiom.observation import uncertainty_words

    rows = []
    for c in data["channels"]:
        s, unit = c["stats"], c.get("unit")
        rows.append({
            "channel": c["channel"], "n": s["n"],
            "mean": f"{_num(s['mean'])} {unit}" if (unit and s["mean"] is not None) else _num(s["mean"]),
            "uncertainty": uncertainty_words(s["uncertainty"], unit),
            "std": _num(s["std"]) if s["std"] is not None else _why_not(s, "std"),
            "min": _num(s["min"]), "max": _num(s["max"]), "slope": _slope_words(s),
        })
    columns = [("channel", "Channel", False, "left"), ("n", "Readings", False, "right"),
               ("mean", "Mean", False, "right"), ("uncertainty", "Uncertainty of the mean", False, "left"),
               ("std", "Scatter (std)", False, "right"), ("min", "Min", False, "right"),
               ("max", "Max", False, "right"), ("slope", "Rate of change", False, "left")]
    return rows, columns


def _window_rows(windows: Sequence[Mapping[str, Any]], single: bool) -> list[dict[str, Any]]:
    rows = []
    for w in windows:
        per = w["channels"]
        fewest = min((s["n"] for s in per.values()), default=0)
        if single:
            s = next(iter(per.values()))
            rows.append({"start": w["start"], "n": fewest, "mean": _num(s["mean"]),
                         "std": _num(s["std"]) if s["std"] is not None else _why_not(s, "std"),
                         "slope": _slope_words(s)})
            continue
        across = w.get("across") or {}
        slopes = [s["slope"] for s in per.values()]
        steepest = ("withheld: too few readings" if any(s is None for s in slopes) or not slopes
                    else f"{max(abs(s['value']) for s in slopes):.4g}")
        rows.append({"start": w["start"], "n": fewest, "mean": _num(across.get("mean")),
                     "spread": _num(across.get("max_deviation")), "slope": steepest})
    return rows


def _window_table(data: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[tuple], str]:
    single = len(data["channels"]) == 1
    ranking = data.get("ranking")
    shown = ranking["best"] if ranking else data["windows"]
    title = "the windows that pass the rule, best first" if ranking else "each window"
    if single:
        columns = [("start", "Window starts", False, "left"), ("n", "Readings", False, "right"),
                   ("mean", "Mean", False, "right"), ("std", "Scatter (std)", False, "right"),
                   ("slope", "Rate of change", False, "left")]
    else:
        columns = [("start", "Window starts", False, "left"), ("n", "Readings (fewest)", False, "right"),
                   ("mean", "Mean across", False, "right"), ("spread", "Farthest channel", False, "right"),
                   ("slope", "Steepest rate of change (per s)", False, "left")]
    return _window_rows(shown, single), columns, title


def present(data: dict[str, Any], *, site: str, target: str, source: str = "gold.signals",
            method: str = "", extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The one result every surface carries: the data, the shared table, and the plain lines.

    ``text`` is the table as :func:`scidisplay.table_spec.tabulate` lays it out, then the lines:
    the terminal prints it, chat shows it as the tool's answer, and MCP returns it.
    """
    from axiom.extensions.builtins.scidisplay.table_spec import tabulate

    data = {"site": site, "target": target, **(extra or {}), **data}
    lines = summary_lines(data)
    if data.get("windows") is not None:
        rows, columns, what = _window_table(data)
        title = f"{target} at {site}: {what}"
    else:
        rows, columns = _channel_table(data)
        title = f"{target} at {site}, {_span_words(data['span'])}"
    table = tabulate(rows, columns=columns, title=title, page_size=TEXT_WINDOWS,
                     complete=len(rows) <= TEXT_WINDOWS)
    if len(rows) > TEXT_WINDOWS:
        lines.append(f"The table shows the first {TEXT_WINDOWS} of {len(rows)} windows; "
                     "every window is in the result's data.")
    units = sorted({c["unit"] for c in data["channels"] if c.get("unit")})
    lead = data["across"] if (data.get("across") and data["across"].get("uncertainty")) else None
    uncertainty = (lead or data["channels"][0]["stats"])["uncertainty"] if data["channels"] else None
    out: dict[str, Any] = {
        "data": data,
        "summary": lines,
        "text": table["text"].rstrip() + "\n\n" + "\n".join(lines),
        "spec": table["spec"],
        "datatable_props": table["datatable_props"],
        "rows": table["rows"],
        "provenance": {
            "source": source, "tier": "gold", "site": site,
            "method": method or "statistics computed from the stored readings in the span",
            "rows": data["bounds"]["readings_read"],
        },
        "uncertainty": uncertainty,
    }
    if len(units) == 1:
        out["unit"] = {"value": units[0]}
    return out


__all__ = [
    "MAX_READINGS",
    "MAX_WINDOWS",
    "MIN_READINGS_DEFAULT",
    "MIN_READINGS_FLOOR",
    "Reading",
    "StatsError",
    "check_rank",
    "check_windows",
    "compute",
    "derivation_words",
    "mean_uncertainty",
    "present",
    "reading_line",
    "summary_lines",
    "window_count",
]
