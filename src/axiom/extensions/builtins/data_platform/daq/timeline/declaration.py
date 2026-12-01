# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""What a site declares: its clock, its streams and its channels (ADR-266 decisions 2 and 5).

Standard library only (see the package docstring).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .model import QUALITY, ClockRef


def _positive(what: str, value: Any) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"{what} must be a positive finite number of seconds, got {value!r}")
    return float(value)


@dataclass(frozen=True)
class StreamDecl:
    """A stream is alive while its packets keep arriving within ``deadband_s``."""

    name: str
    deadband_s: float

    def __post_init__(self) -> None:
        if not self.name or "." in self.name:
            raise ValueError(f"stream name {self.name!r} must be non-empty and contain no '.'")
        object.__setattr__(
            self, "deadband_s", _positive(f"stream {self.name}: deadband_s", self.deadband_s)
        )


@dataclass(frozen=True)
class ChannelDecl:
    """How long a channel's value stays usable, and who needs it.

    ``held=True``: the channel reports only on change, so its value stays
    usable for as long as its stream is alive. ``held=False``: it must be
    refreshed within ``max_age_s`` (None means no age limit is declared).
    ``needed_by`` names the consumers the frame is stale for when this channel
    is unusable. ``usable_qualities`` is the ADR-132 qualities a consumer may
    act on; a sample of this channel with any other quality is unusable. The
    default is conservative: only ``good``.
    """

    key: str
    max_age_s: float | None = None
    held: bool = False
    needed_by: tuple[str, ...] = ()
    usable_qualities: tuple[str, ...] = ("good",)

    def __post_init__(self) -> None:
        stream, dot, channel = self.key.partition(".")
        if not (stream and dot and channel):
            raise ValueError(f"channel key {self.key!r} must be stream.channel")
        if self.held and self.max_age_s is not None:
            raise ValueError(
                f"channel {self.key}: a held channel takes no max_age_s "
                "(its stream's deadband decides); declare held or an age limit, not both"
            )
        if self.max_age_s is not None:
            object.__setattr__(
                self, "max_age_s", _positive(f"channel {self.key}: max_age_s", self.max_age_s)
            )
        object.__setattr__(self, "needed_by", tuple(self.needed_by))
        accepted = tuple(self.usable_qualities)
        if not accepted:
            raise ValueError(
                f"channel {self.key}: usable_qualities is empty, so the channel accepts no quality "
                f"and could never be used; list the qualities it accepts, for example ['good']"
            )
        if "bad" in accepted:
            raise ValueError(
                f"channel {self.key}: usable_qualities contains 'bad', but ADR-132 says a bad "
                "value is not usable, so no channel may accept it"
            )
        unknown = [q for q in accepted if q not in QUALITY]
        if unknown:
            raise ValueError(
                f"channel {self.key}: usable_qualities has {', '.join(map(repr, unknown))}, "
                f"not in the closed vocabulary: {', '.join(QUALITY)}"
            )
        object.__setattr__(self, "usable_qualities", accepted)

    @property
    def stream(self) -> str:
        return self.key.partition(".")[0]


def _check_keys(path: str, raw: Any, required: set[str], optional: set[str]) -> None:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{path} must be a mapping, got {type(raw).__name__}")
    unknown = sorted(set(raw) - required - optional)
    if unknown:
        raise ValueError(
            f"{path}: unknown key(s) {', '.join(repr(k) for k in unknown)}; "
            f"allowed: {', '.join(sorted(required | optional))}"
        )
    missing = sorted(required - set(raw))
    if missing:
        raise ValueError(f"{path}: missing required key(s) {', '.join(missing)}")


@dataclass(frozen=True)
class TimelineDecl:
    """A site's clock, streams and channels, ordered by name."""

    site_clock: ClockRef
    streams: tuple[StreamDecl, ...] = ()
    channels: tuple[ChannelDecl, ...] = ()

    def __post_init__(self) -> None:
        streams = tuple(sorted(self.streams, key=lambda s: s.name))
        channels = tuple(sorted(self.channels, key=lambda c: c.key))
        for what, names in (
            ("stream", [s.name for s in streams]),
            ("channel", [c.key for c in channels]),
        ):
            seen: set[str] = set()
            for n in names:
                if n in seen:
                    raise ValueError(f"{what} {n!r} is declared twice")
                seen.add(n)
        declared = {s.name for s in streams}
        for c in channels:
            if c.stream not in declared:
                raise ValueError(f"channel {c.key}: its stream {c.stream!r} is not declared")
        object.__setattr__(self, "streams", streams)
        object.__setattr__(self, "channels", channels)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> TimelineDecl:
        _check_keys("top", raw, {"site_clock"}, {"streams", "channels"})
        clock = raw["site_clock"]
        _check_keys("site_clock", clock, {"id", "kind"}, set())
        streams = []
        for i, s in enumerate(raw.get("streams", ())):
            _check_keys(f"streams[{i}]", s, {"name", "deadband_s"}, set())
            streams.append(StreamDecl(s["name"], s["deadband_s"]))
        channels = []
        for i, c in enumerate(raw.get("channels", ())):
            _check_keys(
                f"channels[{i}]", c, {"key"}, {"max_age_s", "held", "needed_by", "usable_qualities"}
            )
            channels.append(
                ChannelDecl(
                    c["key"],
                    c.get("max_age_s"),
                    bool(c.get("held", False)),
                    tuple(c.get("needed_by", ())),
                    tuple(c.get("usable_qualities", ("good",))),
                )
            )
        return cls(ClockRef(clock["id"], clock["kind"]), tuple(streams), tuple(channels))

    def stream(self, name: str) -> StreamDecl | None:
        for s in self.streams:
            if s.name == name:
                return s
        return None

    def channel(self, key: str) -> ChannelDecl | None:
        for c in self.channels:
            if c.key == key:
                return c
        return None
