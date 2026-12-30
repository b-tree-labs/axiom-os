# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A marker set: what ``color-marker`` looks for and where (spec-video §Marker set).

One JSON file the consumer writes, named by an absolute path, in format
:data:`FORMAT`: a name and a version, the working size, the box markers are looked
for in, masks, one or more markers (each a hue, saturation and value range and the
least patch that counts), one or more named zones, and the exposure guard. The
platform reads a set and never writes one. Nothing here knows what a marker is on or
what a zone means: every name is the set's, and only :data:`RESERVED` belong to the
trigger. The checks on names, numbers and boxes are the reference set's.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .held import CHANGING, UNKNOWN
from .reference_set import Box, _is_number, _Reader
from .triggers import TriggerConfigError

#: The format this version reads. A change to the format is a new string.
FORMAT = "marker-set/1"
#: Where a marker seen in no zone is.
ELSEWHERE = "elsewhere"
#: Zone names the trigger reports itself, so no set may declare them.
RESERVED = (ELSEWHERE, CHANGING, UNKNOWN)
#: The whole frame: the default ``bounds``.
WHOLE: Box = (0.0, 0.0, 1.0, 1.0)

_TOP = {"format", "name", "version", "working_size", "markers", "zones", "guards"}
_TOP_OPTIONAL = {"bounds", "masks", "provenance"}
_MARKER = {"name", "hue", "saturation", "value", "min_pixels"}
_ZONE = {"name", "bounds"}
_GUARDS = {"exposure", "clipped"}


class MarkerSetError(TriggerConfigError):
    """A marker set that cannot be used as written. The message names the field; ``fix`` says
    what to change."""


@dataclass(frozen=True)
class Marker:
    """One marker: its colors (hue in degrees, ``from`` above ``to`` wrapping through 0;
    saturation and value as fractions) and the least patch, in working-size pixels."""

    name: str
    hue: tuple[float, float]
    saturation: tuple[float, float]
    value: tuple[float, float]
    min_pixels: int


@dataclass(frozen=True)
class Zone:
    """A named part of the view a marker can be in."""

    name: str
    box: Box


@dataclass(frozen=True)
class Guards:
    """``exposure``: the mean luma allowed, ``(low, high)``; ``clipped``: the largest fraction
    of pixels at 2 or below or 253 or above."""

    exposure: tuple[float, float]
    clipped: float


@dataclass(frozen=True)
class MarkerSet:
    """A loaded, checked marker set."""

    path: Path
    sha256: str
    name: str
    version: str
    working_size: tuple[int, int]
    bounds: Box
    masks: tuple[Box, ...]
    markers: tuple[Marker, ...]
    zones: tuple[Zone, ...]
    guards: Guards
    provenance: Mapping[str, Any] = field(default_factory=dict)


def _overlap(a: Box, b: Box) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


class _MarkerReader(_Reader):
    """Reads one marker set, naming the field and the file in every refusal."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.manifest = path

    def fail(self, where: str, problem: str, fix: str | None = None) -> MarkerSetError:
        return MarkerSetError(
            f"marker set {self.path}: {where} {problem}",
            fix=fix or f"correct {where} in {self.path}; spec-video §Marker set has the format",
        )

    def pair(
        self, value: Any, where: str, lo: float, hi: float, *, ordered: bool
    ) -> tuple[float, float]:
        """``[a, b]``, each from ``lo`` to ``hi``; ``a < b`` when ``ordered``, else ``a != b``."""
        if (
            not isinstance(value, (list, tuple))
            or len(value) != 2
            or not all(_is_number(v) for v in value)
            or not all(lo <= v <= hi for v in value)
        ):
            raise self.fail(where, f"is {value!r}; it is two numbers from {lo:g} to {hi:g}")
        a, b = float(value[0]), float(value[1])
        if ordered and not a < b:
            raise self.fail(where, f"is {list(value)}; it is [low, high] with low below high")
        if not ordered and a == b:
            raise self.fail(
                where,
                f"is {list(value)}: a range from a hue to itself is empty",
                fix=f"give {where} as [from, to]; from above to wraps through 0, as a red does",
            )
        return a, b

    def read(self) -> MarkerSet:  # type: ignore[override]
        try:
            raw = self.path.read_bytes()
        except OSError:
            raise MarkerSetError(
                f"marker set {self.path} does not exist or cannot be read",
                fix="write the set there, or point marker_set at the file that holds it",
            ) from None
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise self.fail("the file", f"is not JSON: {exc}") from None
        top = self.table(data, "the file", _TOP | _TOP_OPTIONAL, _TOP_OPTIONAL)
        if top["format"] != FORMAT:
            raise self.fail(
                "format",
                f"is {top['format']!r}; this version reads {FORMAT}",
                fix=f"write the set in format {FORMAT}, or upgrade to a version that reads "
                f"{top['format']!r}",
            )
        name = self.text(top["name"], "name")
        version = self.text(top["version"], "version")
        size = top["working_size"]
        if (
            not isinstance(size, (list, tuple))
            or len(size) != 2
            or not all(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in size)
        ):
            raise self.fail("working_size", f"is {size!r}; it is [width, height] in whole pixels")
        self.width, self.height = int(size[0]), int(size[1])
        bounds = self.box(top["bounds"], "bounds") if "bounds" in top else WHOLE
        self.masks = self.boxes(top.get("masks"), "masks")
        markers = self.markers(top["markers"])
        zones = self.zones(top["zones"], bounds)
        guards = self.guards(top["guards"])
        provenance = top.get("provenance") or {}
        if not isinstance(provenance, Mapping):
            raise self.fail("provenance", f"is {type(provenance).__name__}, not an object")
        return MarkerSet(
            path=self.path,
            sha256=hashlib.sha256(raw).hexdigest(),
            name=name,
            version=version,
            working_size=(self.width, self.height),
            bounds=bounds,
            masks=self.masks,
            markers=markers,
            zones=zones,
            guards=guards,
            provenance=dict(provenance),
        )

    def markers(self, value: Any) -> tuple[Marker, ...]:
        if not isinstance(value, (list, tuple)) or not value:
            raise self.fail("markers", f"is {value!r}; a set declares one or more markers")
        out: list[Marker] = []
        for i, raw in enumerate(value):
            where = f"markers[{i}]"
            table = self.table(raw, where, _MARKER, set())
            name = self.name(table["name"], f"{where} name")
            where = f"markers[{i}] ({name})"
            if name in {m.name for m in out}:
                raise self.fail(
                    f"{where} name", f"{name!r} is declared twice; each marker has its own"
                )
            least = table["min_pixels"]
            if not isinstance(least, int) or isinstance(least, bool) or least < 1:
                raise self.fail(
                    f"{where} min_pixels",
                    f"is {least!r}; it is a whole number of working-size pixels, 1 or more",
                )
            out.append(
                Marker(
                    name=name,
                    hue=self.pair(table["hue"], f"{where} hue", 0.0, 360.0, ordered=False),
                    saturation=self.pair(
                        table["saturation"], f"{where} saturation", 0.0, 1.0, ordered=True
                    ),
                    value=self.pair(table["value"], f"{where} value", 0.0, 1.0, ordered=True),
                    min_pixels=least,
                )
            )
        return tuple(out)

    def zones(self, value: Any, bounds: Box) -> tuple[Zone, ...]:
        if not isinstance(value, (list, tuple)) or not value:
            raise self.fail("zones", f"is {value!r}; a set declares one or more zones")
        out: list[Zone] = []
        for i, raw in enumerate(value):
            where = f"zones[{i}]"
            table = self.table(raw, where, _ZONE, set())
            name = self.name(table["name"], f"{where} name")
            where = f"zones[{i}] ({name})"
            if name in RESERVED:
                raise self.fail(
                    f"{where} name",
                    f"{name!r} is reserved: the trigger reports {', '.join(RESERVED)} itself",
                    fix=f"call the zone something other than {', '.join(RESERVED)}",
                )
            if name in {z.name for z in out}:
                raise self.fail(
                    f"{where} name", f"{name!r} is declared twice; each zone has its own"
                )
            box = self.box(table["bounds"], f"{where} bounds")
            if not _overlap(box, bounds):
                raise self.fail(
                    f"{where} bounds",
                    f"{list(box)} does not overlap the set's bounds {list(bounds)}, so no marker "
                    "can be read in it",
                    fix=f"move {name}, or widen bounds to take it in",
                )
            out.append(Zone(name, box))
        return tuple(out)

    def guards(self, value: Any) -> Guards:  # type: ignore[override]
        table = self.table(value, "guards", _GUARDS, set())
        exposure = table["exposure"]
        if (
            not isinstance(exposure, (list, tuple))
            or len(exposure) != 2
            or not all(_is_number(v) for v in exposure)
            or not 0.0 <= exposure[0] < exposure[1] <= 255.0
        ):
            raise self.fail(
                "guards exposure",
                f"is {exposure!r}; it is [low, high] mean luma, 0 <= low < high <= 255",
            )
        clipped = self.number(table["clipped"], "guards clipped", 0.0, 1.0)
        return Guards(exposure=(float(exposure[0]), float(exposure[1])), clipped=clipped)


def load_marker_set(path: str | Path) -> MarkerSet:
    """Read and check the set in file ``path``; :class:`MarkerSetError` with a fix if it
    cannot work as written."""
    return _MarkerReader(Path(path)).read()


__all__ = [
    "ELSEWHERE",
    "FORMAT",
    "Guards",
    "Marker",
    "MarkerSet",
    "MarkerSetError",
    "RESERVED",
    "WHOLE",
    "Zone",
    "load_marker_set",
]
