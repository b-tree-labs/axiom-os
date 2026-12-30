# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A clip of each event, kept on the node, with what its triggers read drawn on it.

VID-039..045, spec-video §Clips and §Design, Clips, ADR-20261204-1702. A source whose
connector file has a ``[connector.params.clips]`` table runs a :class:`ClipRecorder`
beside its triggers: its own subscription on the source's bus and its own thread. It
keeps the last ``pre_s`` seconds of frames in memory, reduced to the clip's size, and
for each event the trigger set hands it writes a short MP4 through an ``ffmpeg``
subprocess, with the time and each trigger's ``proof()`` drawn on it, and a JSON file
beside it.

:class:`ClipMaker` is the rule, with no thread: frames, events and proofs in, clips
out. The recorder feeds it on its thread. Nothing here stops capture or a trigger: a
clip that cannot be made is counted with its fix.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from . import drawing
from .frame import Frame, require_numpy
from .luma import _block_sums
from .proof import Proof, checked
from .sources import InvalidSourceConfig

log = logging.getLogger(__name__)

#: A clip's JSON file says this.
FORMAT = "video-clip/1"
#: A kept frame is written once it is this much older than the newest, so the proofs of
#: the frames before it have arrived.
LAG_S = 2.0
#: A gap in the frames up to this long is filled with the frame before it; a longer one
#: is recorded and not filled.
GAP_FILL_S = 10.0
#: The recorder's subscription on the bus, and how many frames it may fall behind.
SUBSCRIPTION = "clips"
SUBSCRIPTION_MAXSIZE = 16
#: What the recorder may have waiting from the triggers; past it the oldest is dropped.
INBOX_MAXSIZE = 4096
#: Where a source's clips are, under the state directory.
CLIPS_DIRNAME = "clips"
ENCODERS = ("libx264", "libx265")
PRESETS = (
    "ultrafast",
    "superfast",
    "veryfast",
    "faster",
    "fast",
    "medium",
    "slow",
    "slower",
    "veryslow",
)
#: Every setting, its default and what it may be (spec-video §Clips).
DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "pre_s": 10.0,
    "post_s": 10.0,
    "max_s": 120.0,
    "fps": 5,
    "width": 1280,
    "crf": 30,
    "encoder": "libx264",
    "preset": "veryfast",
    "overlay": True,
    "triggers": [],
    "keep_days": 30.0,
    "max_gb": 10.0,
}
TABLE = "[connector.params.clips]"
_EPISODE = re.compile(r"[^a-z0-9_-]+")


class ClipSettingsError(InvalidSourceConfig):
    """A ``[connector.params.clips]`` setting that cannot work; ``fix`` says how to correct it."""


class ClipEncodeError(Exception):
    """A clip could not be encoded or written; ``fix`` is the remedy when there is one."""

    def __init__(self, message: str, *, fix: str = "") -> None:
        super().__init__(message)
        self.fix = fix


# ---- settings ----------------------------------------------------------------------------


@dataclass(frozen=True)
class ClipSettings:
    """A source's clip settings, checked (:func:`parse_settings`)."""

    enabled: bool = True
    pre_s: float = 10.0
    post_s: float = 10.0
    max_s: float = 120.0
    fps: int = 5
    width: int = 1280
    crf: int = 30
    encoder: str = "libx264"
    preset: str = "veryfast"
    overlay: bool = True
    triggers: tuple[str, ...] = ()
    keep_days: float = 30.0
    max_gb: float = 10.0

    def makes(self, attachment: str) -> bool:
        """Does an event of ``attachment`` make a clip? Every one's does when ``triggers`` is empty."""
        return not self.triggers or attachment in self.triggers

    def as_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["triggers"] = list(self.triggers)
        return out


def _fix(key: str) -> str:
    return f"set {key} = {DEFAULTS[key]!r} (the default) under {TABLE}, or remove it"


def _number(
    table: Mapping[str, Any], key: str, lo: float, hi: float, *, above: bool = False
) -> float:
    value = table.get(key, DEFAULTS[key])
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ClipSettingsError(
            f"clips: {key} is a number of seconds or a size, not {value!r}", fix=_fix(key)
        )
    if (value <= lo if above else value < lo) or value > hi:
        low = f"above {lo:g}" if above else f"{lo:g}"
        raise ClipSettingsError(
            f"clips: {key} is from {low} to {hi:g}, got {value!r}", fix=_fix(key)
        )
    return float(value)


def _whole(table: Mapping[str, Any], key: str, lo: int, hi: int) -> int:
    value = table.get(key, DEFAULTS[key])
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ClipSettingsError(
            f"clips: {key} is a whole number from {lo} to {hi}, got {value!r}", fix=_fix(key)
        )
    return int(value)


def _flag(table: Mapping[str, Any], key: str) -> bool:
    value = table.get(key, DEFAULTS[key])
    if not isinstance(value, bool):
        raise ClipSettingsError(f"clips: {key} is true or false, got {value!r}", fix=_fix(key))
    return value


def _choice(table: Mapping[str, Any], key: str, choices: tuple[str, ...]) -> str:
    value = table.get(key, DEFAULTS[key])
    if value not in choices:
        raise ClipSettingsError(
            f"clips: {key} is one of {', '.join(choices)}, got {value!r}", fix=_fix(key)
        )
    return str(value)


def parse_settings(
    table: Mapping[str, Any], *, fps_cap: int, attached: Iterable[str] | None = None
) -> ClipSettings:
    """A source's ``[connector.params.clips]``, checked; :class:`ClipSettingsError` with its fix
    for anything that cannot work. ``attached`` (the source's attachments) checks
    ``triggers``; ``None`` does not."""
    if not isinstance(table, Mapping):
        raise ClipSettingsError(
            f"clips: {TABLE} is a table, not {table!r}",
            fix=f"write it as {TABLE} with its settings",
        )
    unknown = sorted(set(table) - set(DEFAULTS))
    if unknown:
        raise ClipSettingsError(
            f"clips: there is no setting {', '.join(unknown)} (the settings: "
            f"{', '.join(DEFAULTS)})",
            fix=f"remove or correct {', '.join(unknown)} under {TABLE}",
        )
    fps = _whole(table, "fps", 1, 30)
    if fps > fps_cap:
        raise ClipSettingsError(
            f"clips: fps {fps} is above the source's fps_cap {fps_cap}: a clip has only the "
            "frames the source is decoded at",
            fix=f"set fps = {fps_cap} or less under {TABLE}, or raise the source's fps_cap",
        )
    triggers = table.get("triggers", DEFAULTS["triggers"])
    if not isinstance(triggers, (list, tuple)) or not all(isinstance(t, str) for t in triggers):
        raise ClipSettingsError(
            f"clips: triggers is a list of the attachments that make clips, got {triggers!r}",
            fix=f'set triggers = ["<attachment>"] under {TABLE}, or remove it for every one',
        )
    if attached is not None:
        names = set(attached)
        missing = [t for t in triggers if t not in names]
        if missing:
            raise ClipSettingsError(
                f"clips: triggers names {', '.join(missing)}, which "
                f"{'is' if len(missing) == 1 else 'are'} not attached to this source "
                f"(attached: {', '.join(sorted(names)) or 'none'})",
                fix=f"name attachments of this source in triggers under {TABLE}, or attach "
                f"{', '.join(missing)}",
            )
    return ClipSettings(
        enabled=_flag(table, "enabled"),
        pre_s=_number(table, "pre_s", 0, 60),
        post_s=_number(table, "post_s", 0, 300),
        max_s=_number(table, "max_s", 0, 3600, above=True),
        fps=fps,
        width=_whole(table, "width", 64, 7680),
        crf=_whole(table, "crf", 0, 51),
        encoder=_choice(table, "encoder", ENCODERS),
        preset=_choice(table, "preset", PRESETS),
        overlay=_flag(table, "overlay"),
        triggers=tuple(triggers),
        keep_days=_number(table, "keep_days", 0, 36500, above=True),
        max_gb=_number(table, "max_gb", 0, 1e6, above=True),
    )


def check_clips(connector: Any) -> list[str]:
    """Every reason a connector's clip table cannot work, with its fix; ``[]`` if it can or
    there is none."""
    table = getattr(connector, "clips", None)
    if table is None:
        return []
    names = [str(t.get("name")) for t in connector.triggers if isinstance(t, Mapping)]
    try:
        parse_settings(table, fps_cap=int(connector.fps_cap), attached=names)
    except ClipSettingsError as exc:
        return [f"{exc}. Fix: {exc.fix}"]
    return []


# ---- where clips are, and reading them -----------------------------------------------------


def clips_dir(state_dir: Path, stream: str) -> Path:
    """``<state>/video/clips/<source>/``."""
    return Path(state_dir) / "video" / CLIPS_DIRNAME / stream


def _epoch(ts: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(ts)).timestamp()
    except (TypeError, ValueError):
        return None


def _sidecars(folder: Path) -> list[tuple[Path, dict[str, Any]]]:
    out = []
    if not folder.is_dir():
        return out
    for path in folder.rglob("*.json"):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(row, dict) and row.get("format") == FORMAT:
            out.append((path, row))
    return out


def read_clips(
    state_dir: Path, *, stream: str | None = None, since: str | datetime | None = None
) -> list[dict[str, Any]]:
    """Every finished clip on the node, or one source's, oldest first by ``start``: the JSON
    file's fields, with ``path`` (the MP4) and ``exists``. ``since`` without an offset is
    local time."""
    from .ledger import parse_since

    root = Path(state_dir) / "video" / CLIPS_DIRNAME
    if stream is not None:
        from axiom.extensions.builtins.instrument.shared.state import checked_name

        folders = [root / checked_name(stream)]
    else:
        folders = sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
    cutoff = parse_since(since).timestamp() if since is not None else None
    rows = []
    for folder in folders:
        for path, row in _sidecars(folder):
            start = _epoch(row.get("start"))
            if cutoff is not None and (start is None or start < cutoff):
                continue
            mp4 = path.with_name(str(row.get("file") or path.with_suffix(".mp4").name))
            rows.append({**row, "path": str(mp4), "exists": mp4.is_file()})
    return sorted(rows, key=lambda r: (_epoch(r.get("start")) or 0.0, str(r.get("stream"))))


def time_line(ts: str, stream: str) -> str:
    """``2026-11-10 12:00:02.3 UTC  cam-1``: the first line of every clip frame."""
    at = datetime.fromisoformat(ts).astimezone(UTC)
    return f"{at:%Y-%m-%d %H:%M:%S}.{at.microsecond // 100000} UTC  {stream}"


# ---- the encoder ------------------------------------------------------------------------


class ClipWriter(Protocol):
    def write(self, image: Any) -> None: ...

    def close(self) -> None:
        """Finish the file; :class:`ClipEncodeError` if it could not be."""
        ...

    def abort(self) -> None: ...


class ClipEncoder(Protocol):
    def check(self, settings: ClipSettings) -> tuple[str, str] | None:
        """``None`` if clips can be encoded with these settings, else ``(why, fix)``."""
        ...

    def open(
        self, path: Path, *, width: int, height: int, fps: int, settings: ClipSettings
    ) -> ClipWriter: ...


class _FfmpegWriter:
    def __init__(self, cmd: list[str]) -> None:
        self._err = tempfile.TemporaryFile()
        try:
            self._proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self._err
            )
        except OSError as exc:
            self._err.close()
            raise ClipEncodeError(f"ffmpeg could not be started: {exc}") from None

    def _said(self) -> str:
        from .ffmpeg import scrub

        with contextlib.suppress(OSError, ValueError):
            self._err.seek(0)
            text = self._err.read().decode("utf-8", "replace").strip()
            return scrub(" ".join(text.splitlines()[-3:]))
        return ""

    def write(self, image: Any) -> None:
        try:
            assert self._proc.stdin is not None
            self._proc.stdin.write(image.tobytes())
        except (BrokenPipeError, OSError, ValueError):
            with contextlib.suppress(Exception):
                self._proc.wait(timeout=10)
            raise ClipEncodeError(
                f"ffmpeg stopped taking frames: {self._said() or 'it exited'}"
            ) from None

    def close(self) -> None:
        try:
            with contextlib.suppress(BrokenPipeError, OSError):
                if self._proc.stdin is not None:
                    self._proc.stdin.close()
            try:
                code = self._proc.wait(timeout=120)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                raise ClipEncodeError("ffmpeg did not finish the clip in 120 s") from None
            if code != 0:
                raise ClipEncodeError(
                    f"ffmpeg could not encode the clip (exit {code}): {self._said()}",
                    fix="the message is ffmpeg's; a full disk or an encoder this ffmpeg lacks is "
                    "the usual cause",
                )
        finally:
            self._err.close()

    def abort(self) -> None:
        with contextlib.suppress(Exception):
            self._proc.kill()
            self._proc.wait(timeout=10)
        with contextlib.suppress(Exception):
            self._err.close()


class FfmpegClipEncoder:
    """Clips encoded by an ``ffmpeg`` subprocess fed raw ``rgb24`` frames on stdin."""

    def __init__(self, env: Mapping[str, str] | None = None) -> None:
        self._env = env

    def _tool(self) -> Any:
        from .ffmpeg import FFmpegTool

        return FFmpegTool.locate(self._env)

    def check(self, settings: ClipSettings) -> tuple[str, str] | None:
        from .ffmpeg import FFmpegMissing, install_hint

        tool = self._tool()
        try:
            found = tool.encoders()
        except FFmpegMissing as exc:
            return str(exc), install_hint()
        except Exception as exc:  # noqa: BLE001 - an ffmpeg that cannot list is reported, not raised
            return f"ffmpeg could not list its encoders: {exc}", install_hint()
        if settings.encoder in found:
            return None
        other = next((e for e in ENCODERS if e != settings.encoder and e in found), None)
        fix = f"install an ffmpeg built with the {settings.encoder} encoder"
        if other:
            fix += f', or set encoder = "{other}" under {TABLE} (this ffmpeg has it)'
        return f"this ffmpeg has no {settings.encoder} encoder", fix

    def open(
        self, path: Path, *, width: int, height: int, fps: int, settings: ClipSettings
    ) -> ClipWriter:
        cmd = self._tool().encode_command(
            str(path),
            width=width,
            height=height,
            fps=fps,
            encoder=settings.encoder,
            preset=settings.preset,
            crf=settings.crf,
        )
        return _FfmpegWriter(cmd)


# ---- the rule ---------------------------------------------------------------------------


@dataclass
class _Kept:
    t: float
    ts: str
    session: str
    image: Any


@dataclass
class _Clip:
    attachment: str
    trigger: str
    key: str
    kind: str
    start_t: float
    cap_t: float
    sensitivity: str
    upstreams: tuple[str, ...]
    end_t: float | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    #: When its event is in progress: ``[from, to]``, ``to`` ``None`` while open.
    progress: list[list[float | None]] = field(default_factory=list)
    writer: Any = None
    partial: Path | None = None
    size: tuple[int, int] | None = None
    base_t: float | None = None
    slots: int = 0
    frames: int = 0
    last: Any = None
    last_t: float | None = None
    first_ts: str | None = None
    last_ts: str | None = None
    gaps: list[list[str]] = field(default_factory=list)
    failed: bool = False
    #: Its episode was closed by the capture service (capture stopped or the trigger went).
    closed: bool = False

    @property
    def limit(self) -> float:
        return self.end_t if self.end_t is not None else self.cap_t


def _episode(key: str) -> str:
    return _EPISODE.sub("-", key.rsplit(":", 1)[-1].lower()).strip("-") or "event"


class ClipMaker:
    """The clips of one source, from its frames, events and proofs, on whoever's thread
    calls it (one at a time)."""

    def __init__(
        self,
        stream: str,
        *,
        state_dir: Path,
        settings: ClipSettings,
        encoder: ClipEncoder | None = None,
        clock: Any = time.time,
    ) -> None:
        self.stream = stream
        self.settings = settings
        self.folder = clips_dir(state_dir, stream)
        self._encoder = encoder or FfmpegClipEncoder()
        self._clock = clock
        self._slot = 1.0 / settings.fps
        self._ring: deque[_Kept] = deque()
        self._proofs: dict[str, deque[tuple[float, Proof]]] = {}
        self._open: list[_Clip] = []
        self._newest: float | None = None
        self.state = "stopped"
        self.written = self.failed = self.deleted = self.marks_dropped = 0
        self.bytes = 0
        self.last: str | None = None
        self.last_error: str | None = None
        self.fix: str | None = None

    # ---- life ---------------------------------------------------------------------------

    def start(self) -> None:
        """Remove what a crash left half written, check the encoder, and apply retention."""
        for leftover in self.folder.rglob("*.partial") if self.folder.is_dir() else ():
            with contextlib.suppress(OSError):
                leftover.unlink()
        problem = self._encoder.check(self.settings)
        if problem is not None:
            self.state = "failed"
            self.last_error, self.fix = problem
            log.warning("video %s: clips: %s", self.stream, self.last_error)
            return
        self.state = "running"
        self._retain()

    def close(self) -> None:
        """Write every open clip to its last frame held and finish it."""
        for clip in list(self._open):
            self._write_until(clip, math.inf)
            if clip in self._open:
                cut = (
                    clip.end_t is None
                    or clip.closed
                    or (clip.last_t is not None and clip.last_t < clip.end_t - self._slot / 2)
                )
                self._finish(clip, cut=cut)
        self._ring.clear()
        self._proofs.clear()
        if self.state == "running":
            self.state = "stopped"

    # ---- what comes in ---------------------------------------------------------------------

    def frame(self, frame: Frame) -> None:
        if self.state != "running":
            return
        t = _epoch(frame.ts)
        if t is None:
            return
        last = self._ring[-1] if self._ring else None
        if (
            last is not None
            and frame.session_id == last.session
            and last.t <= t < last.t + self._slot - 1e-6
        ):
            return
        self._ring.append(_Kept(t, frame.ts, frame.session_id, self._reduce(frame.array)))
        self._newest = t if self._newest is None else max(self._newest, t)
        # Write first: after a gap, frames before it that a clip still needs are older than
        # the ring keeps, and are written now, before they go.
        self._advance()
        keep = self.settings.pre_s + LAG_S + 1.0
        while self._ring and self._ring[0].t < self._newest - keep:
            self._ring.popleft()
        self._trim_proofs()

    def proof(self, attachment: str, frame: Frame, proof: Any) -> None:
        if self.state != "running" or not self.settings.overlay:
            return
        t = _epoch(frame.ts)
        if t is None:
            return
        good, dropped = checked(proof)
        self.marks_dropped += dropped
        if good is None:
            return
        self._proofs.setdefault(attachment, deque()).append((t, good))

    def event(self, attachment: str, event: Any, *, upstreams: Iterable[str] = ()) -> None:
        if self.state != "running":
            return
        t = _epoch(event.ts)
        if t is None:
            return
        detail = event.detail or {}
        s = self.settings
        if event.kind == "started":
            if s.makes(attachment):
                clip = self._new(attachment, event, upstreams, "episode", t - s.pre_s)
                clip.progress.append([t, None])
        elif event.kind == "ended":
            closed_by = bool(detail.get("closed_by"))
            clip = next((c for c in self._open if c.key == event.incident_key), None)
            if clip is not None:
                clip.end_t = min(t if closed_by else t + s.post_s, clip.cap_t)
                clip.closed = closed_by
                clip.events.append({"kind": event.kind, "ts": event.ts})
                for span in clip.progress:
                    if span[1] is None:
                        span[1] = t
            elif not closed_by and s.makes(attachment):
                clip = self._new(attachment, event, upstreams, "end", t - s.pre_s)
                clip.end_t = min(t + s.post_s, clip.cap_t)
                clip.progress.append([t, t])
        elif event.kind == "occurred":
            if s.makes(attachment) and not detail.get("heartbeat"):
                clip = self._new(attachment, event, upstreams, "moment", t - s.pre_s)
                clip.end_t = min(t + s.post_s, clip.cap_t)
                clip.progress.append([t, t])
        self._advance()

    def _new(
        self, attachment: str, event: Any, upstreams: Iterable[str], kind: str, start: float
    ) -> _Clip:
        clip = _Clip(
            attachment=attachment,
            trigger=event.trigger,
            key=event.incident_key,
            kind=kind,
            start_t=start,
            cap_t=start + self.settings.max_s,
            sensitivity=getattr(event, "sensitivity", "internal") or "internal",
            upstreams=tuple(u for u in upstreams if u != attachment),
            events=[{"kind": event.kind, "ts": event.ts}],
        )
        self._open.append(clip)
        return clip

    # ---- keeping frames -----------------------------------------------------------------------

    def _reduce(self, array: Any) -> Any:
        """At most ``width`` wide by the smallest whole factor (a block mean), even sides."""
        np = require_numpy()
        width = int(array.shape[1])
        k = max(1, math.ceil(width / self.settings.width))
        if k > 1:
            sums = _block_sums(array, k)
            image = ((sums + (k * k) // 2) // (k * k)).astype(np.uint8)
        else:
            image = array
        h, w = int(image.shape[0]) & ~1, int(image.shape[1]) & ~1
        return np.ascontiguousarray(image[:h, :w])

    def _trim_proofs(self) -> None:
        if not self._ring:
            return
        oldest = self._ring[0].t
        for held in self._proofs.values():
            while len(held) > 1 and held[1][0] <= oldest:
                held.popleft()

    def _proof_at(self, attachment: str, t: float) -> Proof | None:
        found = None
        for at, proof in self._proofs.get(attachment, ()):
            if at <= t + 1e-6:
                found = proof
            else:
                break
        return found

    # ---- writing ------------------------------------------------------------------------------

    def _advance(self) -> None:
        if self._newest is None:
            return
        horizon = self._newest - LAG_S
        for clip in list(self._open):
            self._write_until(clip, horizon)
            if clip in self._open and horizon >= clip.limit:
                self._finish(clip, cut=clip.end_t is None or clip.closed)

    def _write_until(self, clip: _Clip, horizon: float) -> None:
        limit = min(horizon, clip.limit)
        for kept in list(self._ring):
            if clip not in self._open or clip.failed:
                return
            if kept.t < clip.start_t - 1e-6 or kept.t > limit + 1e-6:
                continue
            if clip.last_t is not None and kept.t <= clip.last_t + 1e-6:
                continue
            self._write(clip, kept)

    def _write(self, clip: _Clip, kept: _Kept) -> None:
        h, w = int(kept.image.shape[0]), int(kept.image.shape[1])
        if clip.writer is None:
            clip.size = (w, h)
            self.folder.mkdir(parents=True, exist_ok=True)
            clip.partial = self.folder / f".{uuid.uuid4().hex}.mp4.partial"
            try:
                clip.writer = self._encoder.open(
                    clip.partial, width=w, height=h, fps=self.settings.fps, settings=self.settings
                )
            except (ClipEncodeError, OSError) as exc:
                self._fail(clip, exc)
                return
        elif clip.size != (w, h):
            self._finish(clip, cut=True)  # another size: the source changed under the clip
            return
        try:
            if clip.base_t is None:
                clip.base_t, clip.slots = kept.t, 0
            else:
                due = clip.base_t + clip.slots * self._slot
                if kept.t - due > GAP_FILL_S:
                    clip.gaps.append([str(clip.last_ts), kept.ts])
                    clip.base_t, clip.slots = kept.t, 0
                else:
                    while clip.base_t + clip.slots * self._slot + self._slot / 2 < kept.t:
                        clip.writer.write(clip.last)
                        clip.slots += 1
                        clip.frames += 1
            image = self._draw(clip, kept)
            clip.writer.write(image)
        except (ClipEncodeError, OSError) as exc:
            self._fail(clip, exc)
            return
        clip.slots += 1
        clip.frames += 1
        clip.last, clip.last_t, clip.last_ts = image, kept.t, kept.ts
        clip.first_ts = clip.first_ts or kept.ts

    def _draw(self, clip: _Clip, kept: _Kept) -> Any:
        image = kept.image.copy()
        half = self._slot / 2
        in_progress = any(
            a - half <= kept.t <= (math.inf if b is None else b + half) for a, b in clip.progress
        )
        lines = [time_line(kept.ts, self.stream)]
        marks: list[Any] = []
        if self.settings.overlay:
            for name in (clip.attachment, *clip.upstreams):
                proof = self._proof_at(name, kept.t)
                if proof is None:
                    continue
                marks.extend(proof.marks)
                lines.extend(f"{name}: {line}" for line in proof.lines)
        return drawing.frame(image, marks, lines, in_progress=in_progress)

    def _fail(self, clip: _Clip, exc: Exception) -> None:
        clip.failed = True
        if clip.writer is not None:
            with contextlib.suppress(Exception):
                clip.writer.abort()
        if clip.partial is not None:
            with contextlib.suppress(OSError):
                clip.partial.unlink()
        if clip in self._open:
            self._open.remove(clip)
        self.failed += 1
        self.last_error = str(exc)
        self.fix = getattr(exc, "fix", "") or None
        log.warning("video %s: a clip of %s failed: %s", self.stream, clip.key, exc)

    def _name(self, clip: _Clip) -> tuple[Path, str]:
        start = datetime.fromisoformat(str(clip.first_ts)).astimezone(UTC)
        folder = self.folder / f"{start:%Y-%m-%d}"
        base = f"{start:%Y%m%dT%H%M%S}Z-{clip.attachment}-{_episode(clip.key)}"
        name, n = base, 1
        while (folder / f"{name}.mp4").exists() or (folder / f"{name}.json").exists():
            n += 1
            name = f"{base}-{n}"
        return folder, name

    def _finish(self, clip: _Clip, *, cut: bool) -> None:
        if clip in self._open:
            self._open.remove(clip)
        if clip.writer is None or clip.failed:
            return  # no frame was written: nothing to keep
        try:
            clip.writer.close()
            folder, name = self._name(clip)
            folder.mkdir(parents=True, exist_ok=True)
            mp4 = folder / f"{name}.mp4"
            assert clip.partial is not None
            os.replace(clip.partial, mp4)
            digest = hashlib.sha256()
            with open(mp4, "rb") as fh:
                for block in iter(lambda: fh.read(1 << 20), b""):
                    digest.update(block)
            s = self.settings
            w, h = clip.size or (0, 0)
            row = {
                "format": FORMAT,
                "stream": self.stream,
                "attachment": clip.attachment,
                "trigger": clip.trigger,
                "incident_key": clip.key,
                "kind": clip.kind,
                "events": clip.events,
                "start": clip.first_ts,
                "end": clip.last_ts,
                "duration_s": round(
                    (_epoch(clip.last_ts) or 0.0) - (_epoch(clip.first_ts) or 0.0), 3
                ),
                "frames": clip.frames,
                "fps": s.fps,
                "width": w,
                "height": h,
                "encoder": s.encoder,
                "crf": s.crf,
                "preset": s.preset,
                "overlay": s.overlay,
                "proof_from": [clip.attachment, *clip.upstreams] if s.overlay else [],
                "cut": bool(cut),
                "gaps": clip.gaps,
                "sensitivity": clip.sensitivity,
                "file": mp4.name,
                "bytes": mp4.stat().st_size,
                "sha256": digest.hexdigest(),
                "made": datetime.now(UTC).isoformat(),
            }
            partial_json = folder / f".{name}.json.partial"
            partial_json.write_text(json.dumps(row, indent=1), encoding="utf-8")
            os.replace(partial_json, folder / f"{name}.json")
        except (ClipEncodeError, OSError) as exc:
            self._fail(clip, exc)
            return
        self.written += 1
        self.last = str(mp4)
        self._retain()

    # ---- retention ------------------------------------------------------------------------------

    def _retain(self) -> None:
        """Delete clips older than ``keep_days``, then the oldest past ``max_gb``."""
        rows = []
        for path, row in _sidecars(self.folder):
            mp4 = path.with_name(str(row.get("file") or path.with_suffix(".mp4").name))
            size = mp4.stat().st_size if mp4.is_file() else 0
            rows.append(
                (_epoch(row.get("start")) or 0.0, _epoch(row.get("end")) or 0.0, path, mp4, size)
            )
        rows.sort(key=lambda r: (r[0], r[2].name))
        oldest_kept = self._clock() - self.settings.keep_days * 86400.0
        limit = self.settings.max_gb * 1e9
        kept = []
        for row in rows:
            if row[1] < oldest_kept:
                self._delete(row[2], row[3])
            else:
                kept.append(row)
        total = sum(r[4] for r in kept)
        while kept and total > limit:
            row = kept.pop(0)
            self._delete(row[2], row[3])
            total -= row[4]
        self.bytes = total

    def _delete(self, sidecar: Path, mp4: Path) -> None:
        for path in (mp4, sidecar):
            with contextlib.suppress(OSError):
                path.unlink()
        self.deleted += 1
        folder = sidecar.parent
        if folder != self.folder:
            with contextlib.suppress(OSError):
                folder.rmdir()  # only when empty

    # ---- what it says about itself -------------------------------------------------------------

    def health(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "state": self.state,
            "recording": len(self._open),
            "written": self.written,
            "failed": self.failed,
            "deleted": self.deleted,
            "bytes": self.bytes,
            "kept": len(self._ring),
            "dropped": 0,
            "marks_dropped": self.marks_dropped,
            "last": self.last,
            "last_error": self.last_error,
            "fix": self.fix,
            "settings": self.settings.as_dict(),
        }


# ---- the recorder: the rule on a thread of its own -------------------------------------------


class ClipRecorder:
    """A :class:`ClipMaker` fed from its own subscription, on its own thread.

    Events and proofs come from the trigger threads (:meth:`notice`, :meth:`proof`) and
    are queued; the recorder's thread hands them to the maker with the frames, so the
    maker is only ever called from one thread.
    """

    def __init__(
        self,
        stream: str,
        *,
        bus: Any,
        state_dir: Path,
        settings: ClipSettings,
        encoder: ClipEncoder | None = None,
        clock: Any = time.time,
        poll_s: float = 0.2,
    ) -> None:
        self.stream = stream
        self.settings = settings
        self._bus = bus
        self._maker = ClipMaker(
            stream, state_dir=state_dir, settings=settings, encoder=encoder, clock=clock
        )
        self._poll_s = poll_s
        self._inbox: deque[tuple[str, tuple[Any, ...]]] = deque()
        self._inbox_lock = threading.Lock()
        self._inbox_dropped = 0
        self._sub: Any = None
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()
        self._lock = threading.Lock()

    def wants_proof(self, attachment: str) -> bool:
        return self.settings.overlay

    def start(self) -> None:
        self._maker.start()
        if self._maker.state != "running":
            return  # no encoder: no frame is kept
        self._sub = self._bus.subscribe(SUBSCRIPTION, maxsize=SUBSCRIPTION_MAXSIZE)
        self._thread = threading.Thread(
            target=self._run, name=f"video-clips-{self.stream}", daemon=True
        )
        self._thread.start()

    def _put(self, item: tuple[str, tuple[Any, ...]]) -> None:
        if self._stopping.is_set() or self._sub is None:
            return
        with self._inbox_lock:
            self._inbox.append(item)
            if len(self._inbox) > INBOX_MAXSIZE:
                self._inbox.popleft()
                self._inbox_dropped += 1

    def notice(self, attachment: str, event: Any, *, upstreams: Iterable[str] = ()) -> None:
        """An event, after it is journaled (from the trigger set)."""
        self._put(("event", (attachment, event, tuple(upstreams))))

    def proof(self, attachment: str, frame: Frame, proof: Any) -> None:
        """What a trigger read on ``frame`` (from its runner)."""
        self._put(("proof", (attachment, frame, proof)))

    def _drain(self) -> None:
        while True:
            with self._inbox_lock:
                if not self._inbox:
                    return
                what, args = self._inbox.popleft()
            try:
                with self._lock:
                    if what == "event":
                        attachment, event, upstreams = args
                        self._maker.event(attachment, event, upstreams=upstreams)
                    else:
                        self._maker.proof(*args)
            except Exception as exc:  # noqa: BLE001 - a clip never stops capture
                log.warning("video %s: clips: %s", self.stream, exc)

    def _run(self) -> None:
        sub = self._sub
        while not self._stopping.is_set():
            frame = sub.get(timeout=self._poll_s)
            self._drain()
            if frame is None:
                if sub.closed:
                    return
                continue
            try:
                with self._lock:
                    self._maker.frame(frame)
            except Exception as exc:  # noqa: BLE001 - a clip never stops capture
                log.warning("video %s: clips: %s", self.stream, exc)

    def stop(self) -> None:
        """Take what is queued, finish every open clip with what it has, and let go."""
        self._stopping.set()
        if self._sub is not None:
            self._bus.unsubscribe(self._sub.name)
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=10.0)
        self._drain()
        with self._lock:
            self._maker.close()

    def health(self) -> dict[str, Any]:
        with self._lock:
            out = self._maker.health()
        sub = self._sub
        out["dropped"] = (sub.dropped if sub is not None else 0) + self._inbox_dropped
        return out


__all__ = [
    "CLIPS_DIRNAME",
    "ClipEncodeError",
    "ClipEncoder",
    "ClipMaker",
    "ClipRecorder",
    "ClipSettings",
    "ClipSettingsError",
    "ClipWriter",
    "DEFAULTS",
    "ENCODERS",
    "FORMAT",
    "FfmpegClipEncoder",
    "GAP_FILL_S",
    "LAG_S",
    "PRESETS",
    "SUBSCRIPTION",
    "check_clips",
    "clips_dir",
    "parse_settings",
    "read_clips",
    "time_line",
]
