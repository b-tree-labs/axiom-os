# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The history policy as a versioned, approved, editable data document.

Nothing about which channels matter is hard-coded here. A policy names, per channel
pattern: the lossless archive, the rollup tiers, the event rule (margins, cap and the
detectors domain staff own), and a retention per layer. Every revision records who
approved it. The document is TOML or JSON; ``load_policy`` reports every problem at
once rather than the first.

Rules the validator enforces on purpose:

* the archive codec is lossless. Deadband and swinging-door style compression is
  allowed for plotting only and must never feed ML, analysis or anything regulatory;
* a tier keeps min and max (and the rest of REQUIRED_STATS). A mean-only rollup hides
  the peak and is refused;
* tiers widen, and each is a whole multiple of the one before, so they compose;
* the archive outlives everything derived from it;
* every detector is pinned to a version, and the revision that approves the policy lists
  those versions, so an upgrade cannot silently change which windows are kept;
* production expectations are stated: detectors are separately versioned packages with
  minimal declared dependencies, tagged releases and a changelog.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA = "axiom.history-policy/1"
LOSSLESS_CODECS = frozenset({"delta-zstd", "zstd", "lossless"})
LOSSY_PLOT_ONLY = frozenset({"deadband", "swinging-door", "swinging_door", "lossy"})
REQUIRED_STATS = ("min", "max", "mean", "first", "last", "count", "stddev", "t_min", "t_max")
DEFAULT_STATS = REQUIRED_STATS + ("sum",)
FOREVER = 0  # retention_days = 0 means keep


class PolicyError(ValueError):
    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("history policy is not valid:\n  - " + "\n  - ".join(problems))


@dataclass(frozen=True)
class ArchiveRule:
    codec: str = "delta-zstd"
    retention_days: int = FOREVER

    @property
    def lossless(self) -> bool:
        return self.codec in LOSSLESS_CODECS


@dataclass(frozen=True)
class TierRule:
    name: str
    width_s: float
    retention_days: int = FOREVER
    stats: tuple[str, ...] = DEFAULT_STATS


@dataclass(frozen=True)
class DetectorRef:
    ref: str
    version: str
    package: str | None = None
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EventRule:
    owner: str
    detectors: tuple[DetectorRef, ...]
    pre_s: float = 0.0
    post_s: float = 0.0
    merge_gap_s: float = 0.0
    cap_fraction: float = 0.2
    max_windows: int | None = None
    retention_days: int = FOREVER
    #: A detector that runs longer than this, or returns more windows than the limit, has failed,
    #: and the span it was reading stays at full resolution.
    timeout_s: float = 30.0
    max_output_windows: int = 100_000


@dataclass(frozen=True)
class ChannelPolicy:
    match: str
    archive: ArchiveRule
    tiers: tuple[TierRule, ...]
    events: EventRule | None = None
    native_interval_s: float | None = None


@dataclass(frozen=True)
class Revision:
    version: int
    approved_by: str
    approved_at: str
    summary: str = ""
    #: The detector versions this revision approved (ref -> version).
    detectors: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class HistoryPolicy:
    id: str
    version: int
    revisions: tuple[Revision, ...]
    channels: tuple[ChannelPolicy, ...]
    fingerprint: str
    production: dict[str, bool] = field(default_factory=dict)

    def detector_pins(self) -> dict[str, str]:
        return {d.ref: d.version for c in self.channels if c.events for d in c.events.detectors}

    @property
    def approved_by(self) -> str:
        return next(r.approved_by for r in self.revisions if r.version == self.version)

    def channel_for(self, name: str) -> ChannelPolicy | None:
        """First matching rule wins; no match means no policy, never a default."""
        for c in self.channels:
            if fnmatch.fnmatchcase(name, c.match):
                return c
        return None


_TOP = {"schema", "id", "version", "revision", "channel", "production"}
_PROD = ("detectors_separately_versioned", "minimal_dependencies", "tagged_releases", "changelog")
_REV = {"version", "approved_by", "approved_at", "summary", "detectors"}
_CHAN = {"match", "archive", "tier", "events", "native_interval_s"}
_ARCH = {"codec", "retention_days"}
_TIER = {"name", "width_s", "retention_days", "stats"}
_EVT = {"owner", "detector", "pre_s", "post_s", "merge_gap_s", "cap_fraction", "max_windows", "retention_days",
        "timeout_s", "max_output_windows"}
_DET = {"ref", "version", "package", "params"}


def _num(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _unknown(where: str, d: dict, allowed: set[str], errs: list[str]) -> None:
    for k in d:
        if k not in allowed:
            errs.append(f"{where}: unknown key {k!r}")


def _known_detectors(known: dict[str, str] | set[str] | None) -> dict[str, str | None]:
    """Installed detectors and their versions. A bare set of names skips the version check."""
    if isinstance(known, dict):
        return dict(known)
    if known is not None:
        return {n: None for n in known}
    from .events import default_registry

    return default_registry().versions()


def validate_policy(doc: dict[str, Any], known_detectors: dict[str, str] | set[str] | None = None) -> list[str]:
    """Every problem with the document, as readable strings. Empty means valid."""
    errs: list[str] = []
    if not isinstance(doc, dict):
        return ["policy must be a table"]
    _unknown("policy", doc, _TOP, errs)
    if doc.get("schema") != SCHEMA:
        errs.append(f"schema must be {SCHEMA!r}, got {doc.get('schema')!r}")
    if not doc.get("id"):
        errs.append("id is required")
    version = doc.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        errs.append("version must be an integer of 1 or more")
        version = None

    revs = doc.get("revision") or []
    last = 0
    seen: set[int] = set()
    for i, r in enumerate(revs):
        where = f"revision[{i}]"
        _unknown(where, r, _REV, errs)
        v = r.get("version")
        if not isinstance(v, int) or v <= last:
            errs.append(f"{where}: versions must increase (got {v!r} after {last})")
        else:
            last = v
            seen.add(v)
        if not str(r.get("approved_by") or "").strip():
            errs.append(f"{where}: approved_by is required (who approved this revision)")
        if not str(r.get("approved_at") or "").strip():
            errs.append(f"{where}: approved_at is required")
        rd = r.get("detectors", {})
        if not isinstance(rd, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in rd.items()):
            errs.append(f"{where}: detectors must map a detector name to its approved version")
    if version is not None and version not in seen:
        errs.append(f"version {version} has no approval: add a revision with approved_by and approved_at")
    if version is not None and seen and max(seen) > version:
        errs.append(f"a revision is newer than the policy version {version}")

    prod = doc.get("production", {})
    for k in prod:
        if k not in _PROD:
            errs.append(f"production: unknown key {k!r}")
    for k in _PROD:
        if prod.get(k, True) is not True:
            errs.append(f"production.{k} must be true: detectors are installed as separately versioned "
                        "packages with minimal declared dependencies, tagged releases and a changelog")

    known = _known_detectors(known_detectors)
    pins: dict[str, str] = {}
    chans = doc.get("channel") or []
    if not chans:
        errs.append("at least one [[channel]] rule is required")
    matches: set[str] = set()
    for i, c in enumerate(chans):
        where = f"channel[{i}]"
        _unknown(where, c, _CHAN, errs)
        m = c.get("match")
        if not m or not isinstance(m, str):
            errs.append(f"{where}: match is required")
        elif m in matches:
            errs.append(f"{where}: match {m!r} appears twice")
        else:
            matches.add(m)
        nat = c.get("native_interval_s")
        if nat is not None and not (_num(nat) and nat > 0):
            errs.append(f"{where}: native_interval_s must be a positive number")

        arch = c.get("archive") or {}
        _unknown(f"{where}.archive", arch, _ARCH, errs)
        codec = arch.get("codec", "delta-zstd")
        if codec in LOSSY_PLOT_ONLY:
            errs.append(f"{where}.archive: codec {codec!r} is lossy (deadband / swinging-door style) "
                        "and is allowed for plotting only; the archive must be lossless "
                        f"({', '.join(sorted(LOSSLESS_CODECS))})")
        elif codec not in LOSSLESS_CODECS:
            errs.append(f"{where}.archive: codec {codec!r} is not a known lossless codec "
                        f"({', '.join(sorted(LOSSLESS_CODECS))})")
        a_ret = arch.get("retention_days", FOREVER)
        if not isinstance(a_ret, int) or a_ret < 0:
            errs.append(f"{where}.archive: retention_days must be a whole number, 0 to keep forever")
            a_ret = FOREVER

        rets: list[tuple[str, int]] = []
        prev_w: float | None = None
        names: set[str] = set()
        for j, t in enumerate(c.get("tier") or []):
            tw = f"{where}.tier[{j}]"
            _unknown(tw, t, _TIER, errs)
            n = t.get("name")
            if not n:
                errs.append(f"{tw}: name is required")
            elif n in names:
                errs.append(f"{tw}: tier names must be unique ({n!r} repeats)")
            names.add(n)
            w = t.get("width_s")
            if not (_num(w) and w > 0):
                errs.append(f"{tw}: width_s must be a positive number")
            elif prev_w is not None:
                if w <= prev_w:
                    errs.append(f"{tw}: width_s {w} must be wider than the previous tier ({prev_w})")
                else:
                    ratio = w / prev_w
                    if abs(ratio - round(ratio)) > 1e-9:
                        errs.append(f"{tw}: width_s {w} must be a whole multiple of {prev_w} so the tiers compose exactly")
            if _num(w) and w > 0:
                prev_w = w
            stats = t.get("stats")
            if stats is not None:
                missing = [s for s in REQUIRED_STATS if s not in stats]
                if missing:
                    errs.append(f"{tw}: a rollup keeps min and max and the rest of its statistics; "
                                f"missing {', '.join(missing)} (a mean-only rollup hides the peak)")
            r = t.get("retention_days", FOREVER)
            if not isinstance(r, int) or r < 0:
                errs.append(f"{tw}: retention_days must be a whole number, 0 to keep forever")
            else:
                rets.append((f"tier {n}", r))

        ev = c.get("events")
        if ev is not None:
            ew = f"{where}.events"
            _unknown(ew, ev, _EVT, errs)
            if not str(ev.get("owner") or "").strip():
                errs.append(f"{ew}: owner is required (the domain staff who own what counts as an event)")
            dets = ev.get("detector") or []
            if not dets:
                errs.append(f"{ew}: at least one detector is required")
            for k, d in enumerate(dets):
                _unknown(f"{ew}.detector[{k}]", d, _DET, errs)
                ref, pin = d.get("ref"), d.get("version")
                if ref not in known:
                    errs.append(f"{ew}.detector[{k}]: unknown detector {ref!r} "
                                f"(known: {', '.join(sorted(known)) or 'none'})")
                if not (isinstance(pin, str) and pin.strip()):
                    errs.append(f"{ew}.detector[{k}]: version is required (pin the approved detector version)")
                else:
                    if known.get(ref) not in (None, pin) and ref in known:
                        errs.append(f"{ew}.detector[{k}]: {ref} is pinned to {pin} but {known[ref]} is installed; "
                                    "a detector upgrade needs a new policy revision with a recorded approval")
                    if pins.setdefault(ref, pin) != pin:
                        errs.append(f"{ew}.detector[{k}]: {ref} is pinned to two versions in one policy")
                if isinstance(ref, str) and not ref.startswith("builtin.") and not d.get("package"):
                    errs.append(f"{ew}.detector[{k}]: package is required for a detector that is not built in "
                                "(the separately versioned package that provides it)")
            for key in ("pre_s", "post_s", "merge_gap_s"):
                if key in ev and not (_num(ev[key]) and ev[key] >= 0):
                    errs.append(f"{ew}: {key} must be a number of 0 or more")
            cf = ev.get("cap_fraction", 0.2)
            if not (_num(cf) and 0 < cf <= 1):
                errs.append(f"{ew}: cap_fraction must be above 0 and at most 1")
            for key in ("timeout_s",):
                if key in ev and not (_num(ev[key]) and ev[key] > 0):
                    errs.append(f"{ew}: {key} must be a positive number")
            mo = ev.get("max_output_windows")
            if mo is not None and not (isinstance(mo, int) and mo > 0):
                errs.append(f"{ew}: max_output_windows must be a positive whole number")
            mw = ev.get("max_windows")
            if mw is not None and not (isinstance(mw, int) and mw > 0):
                errs.append(f"{ew}: max_windows must be a positive whole number")
            er = ev.get("retention_days", FOREVER)
            if not isinstance(er, int) or er < 0:
                errs.append(f"{ew}: retention_days must be a whole number, 0 to keep forever")
            else:
                rets.append(("event windows", er))

        if isinstance(a_ret, int) and a_ret != FOREVER:
            for label, r in rets:
                if r == FOREVER or r > a_ret:
                    errs.append(f"{where}: archive retention ({a_ret} d) must be at least as long as "
                                f"{label} ({'forever' if r == FOREVER else f'{r} d'}); the archive is what they derive from")
    cur = next((r for r in revs if r.get("version") == version), None)
    if cur is not None and pins and dict(cur.get("detectors") or {}) != pins:
        errs.append(f"revision {version} must list the detector versions it approves ({pins}) in `detectors`; "
                    f"it lists {dict(cur.get('detectors') or {})}. A detector version change needs an approved revision")
    return errs


def parse_policy(doc: dict[str, Any], known_detectors: dict[str, str] | set[str] | None = None) -> HistoryPolicy:
    errs = validate_policy(doc, known_detectors)
    if errs:
        raise PolicyError(errs)
    channels = []
    for c in doc["channel"]:
        a = c.get("archive") or {}
        tiers = tuple(TierRule(t["name"], t["width_s"], t.get("retention_days", FOREVER),
                               tuple(t.get("stats") or DEFAULT_STATS)) for t in c.get("tier") or [])
        ev = c.get("events")
        rule = None
        if ev is not None:
            rule = EventRule(
                owner=ev["owner"],
                detectors=tuple(DetectorRef(d["ref"], d["version"], d.get("package"), dict(d.get("params") or {})) for d in ev["detector"]),
                pre_s=float(ev.get("pre_s", 0)), post_s=float(ev.get("post_s", 0)),
                merge_gap_s=float(ev.get("merge_gap_s", 0)), cap_fraction=float(ev.get("cap_fraction", 0.2)),
                max_windows=ev.get("max_windows"), retention_days=ev.get("retention_days", FOREVER),
                timeout_s=float(ev.get("timeout_s", 30.0)), max_output_windows=ev.get("max_output_windows", 100_000),
            )
        channels.append(ChannelPolicy(c["match"], ArchiveRule(a.get("codec", "delta-zstd"), a.get("retention_days", FOREVER)),
                                      tiers, rule, c.get("native_interval_s")))
    revs = tuple(Revision(r["version"], r["approved_by"], r["approved_at"], r.get("summary", ""),
                          dict(r.get("detectors") or {})) for r in doc["revision"])
    fp = hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
    prod = {k: True for k in _PROD}
    return HistoryPolicy(doc["id"], doc["version"], revs, tuple(channels), fp, prod)


def load_policy(path: str | Path, known_detectors: dict[str, str] | set[str] | None = None) -> HistoryPolicy:
    p = Path(path)
    try:
        raw = p.read_bytes()
        doc = json.loads(raw) if p.suffix == ".json" else tomllib.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as exc:  # tomllib.TOMLDecodeError is a ValueError
        raise PolicyError([f"cannot read {p}: {exc}"]) from exc
    return parse_policy(doc, known_detectors)
