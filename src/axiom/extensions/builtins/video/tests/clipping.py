# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""What the clip tests share (spec-video §Clips): an encoder that keeps what it is given,
events built at a frame's time, and the clips a maker wrote.

:class:`KeepingEncoder` stands where ``ffmpeg`` stands: each clip it opens keeps the
frames piped to it, and writes ``bytes_per_clip`` bytes to its file on close, so a test
can see exactly what a clip holds and retention has sizes to count.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from axiom.extensions.builtins.video import clips as vclips
from axiom.extensions.builtins.video.frame import Frame
from axiom.extensions.builtins.video.triggers import TriggerEvent

from .scenes import T0

TRIGGER = "scripted@1.0.0"


@dataclass
class KeptClip:
    path: Path
    width: int
    height: int
    fps: int
    settings: Any
    frames: list[np.ndarray] = field(default_factory=list)
    closed: bool = False
    aborted: bool = False
    fail_on_close: bool = False
    size: int = 600

    def write(self, image: np.ndarray) -> None:
        assert image.dtype == np.uint8 and image.shape == (self.height, self.width, 3)
        self.frames.append(image.copy())

    def close(self) -> None:
        self.closed = True
        if self.fail_on_close:
            raise vclips.ClipEncodeError(
                "the encoder said: no space left on device", fix="free space on the node"
            )
        self.path.write_bytes(bytes([len(self.frames) % 256]) * self.size)

    def abort(self) -> None:
        self.aborted = True


class KeepingEncoder:
    """A :class:`clips.ClipEncoder` that keeps every frame it is given."""

    def __init__(
        self,
        *,
        missing: tuple[str, str] | None = None,
        fail_on_close: int | None = None,
        bytes_per_clip: int = 600,
    ) -> None:
        self.missing = missing
        self.fail_on_close = fail_on_close
        self.bytes_per_clip = bytes_per_clip
        self.clips: list[KeptClip] = []
        self.checked = 0

    def check(self, settings: Any) -> tuple[str, str] | None:
        self.checked += 1
        return self.missing

    def open(self, path: Path, *, width: int, height: int, fps: int, settings: Any) -> KeptClip:
        clip = KeptClip(
            Path(path),
            width,
            height,
            fps,
            settings,
            fail_on_close=self.fail_on_close == len(self.clips),
            size=self.bytes_per_clip,
        )
        self.clips.append(clip)
        return clip


def scene_clock() -> float:
    """The wall clock a maker playing the scenes reads: an hour after :data:`T0`.

    That is past every scene's end. Retention measures ``keep_days`` back from the clock, and the scenes are timed from
    :data:`T0`, so a maker on the real clock deletes every clip it writes once today is
    ``keep_days`` past :data:`T0`. Pinned here, what a test keeps does not depend on the date.
    """
    return (T0 + timedelta(hours=1)).timestamp()


def settings(**overrides: Any) -> vclips.ClipSettings:
    """Clip settings for the scenes: short margins, every attachment.

    The scenes are stamped at a fixed instant (``scenes.T0``) and a maker reads today's clock
    for retention, so with the 30-day default every clip a scene makes is deleted as too old
    once today is 30 days past ``T0``. The scenes keep their clips for as long as the setting
    allows; a test about retention passes its own ``keep_days`` and its own clock.
    """
    table = {"pre_s": 1.0, "post_s": 2.0, "fps": 5, "width": 320, "keep_days": 36500, **overrides}
    return vclips.parse_settings(table, fps_cap=10)


def event(
    frame: Frame,
    kind: str,
    episode: str = "e1",
    *,
    trigger: str = TRIGGER,
    detail: Mapping[str, Any] | None = None,
    sensitivity: str = "internal",
) -> TriggerEvent:
    return TriggerEvent(
        stream=frame.stream,
        trigger=trigger,
        ts=frame.ts,
        kind=kind,
        incident_key=f"{frame.stream}:{trigger}:{episode}",
        severity="info",
        score=None,
        detail=dict(detail or {}),
        sensitivity=sensitivity,
    )


def seconds(ts: str) -> float:
    return round(datetime.fromisoformat(ts).timestamp() - T0.timestamp(), 3)


def play(
    maker: vclips.ClipMaker,
    scene: Iterable[Frame],
    events: Mapping[int, Iterable[tuple[str, Any]]] | None = None,
    proofs: Mapping[int, Iterable[tuple[str, Any]]] | None = None,
    upstreams: Mapping[str, tuple[str, ...]] | None = None,
) -> None:
    """Give ``maker`` each frame, then the proofs and events of that frame, by its place in
    ``scene`` (not its ``seq``, which starts again after a gap):
    ``events[i] = [(attachment, event or (kind, episode[, detail]))]``,
    ``proofs[i] = [(attachment, Proof)]``."""
    events = events or {}
    proofs = proofs or {}
    for i, frame in enumerate(scene):
        maker.frame(frame)
        for attachment, proof in proofs.get(i, ()):
            maker.proof(attachment, frame, proof)
        for attachment, what in events.get(i, ()):
            if not isinstance(what, TriggerEvent):
                kind, episode, *rest = what
                what = event(frame, kind, episode, detail=rest[0] if rest else None)
            maker.event(attachment, what, upstreams=(upstreams or {}).get(attachment, ()))


def sidecars(state_dir: Path, stream: str = "cam-1") -> list[dict[str, Any]]:
    """Every finished clip's JSON, oldest first."""
    folder = vclips.clips_dir(state_dir, stream)
    rows = [json.loads(p.read_text()) for p in sorted(folder.rglob("*.json"))]
    return sorted(rows, key=lambda r: r["start"])


def partials(state_dir: Path, stream: str = "cam-1") -> list[Path]:
    return sorted(vclips.clips_dir(state_dir, stream).rglob("*.partial"))
