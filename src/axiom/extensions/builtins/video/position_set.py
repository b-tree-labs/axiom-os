# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A position set: what ``reference-position`` looks for, and where (spec-video §Position set).

A directory the consumer builds, named by an absolute path: :data:`MANIFEST` (format
:data:`FORMAT`) and the pictures it names, side by side, read exactly as a reference
set's are (:mod:`.reference_set`): each a 2-D ``.npy`` array of BT.601 luma at the
working size, loaded without pickle and checked against the SHA-256 the manifest
records. Each *item* is a search box and one or more reference pictures of one thing
that moves within it, each no larger than the box, with the least match a reading needs.

Nothing here knows what a picture shows or what a position means: the items, the boxes,
the pictures and the least match are the set's. The platform reads a set and never writes
one it is given; :func:`write_position_set` is for a consumer's builder. numpy is
imported when a set is loaded or written, not at import.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .frame import require_numpy
from .reference_set import FLAT_STD, Box, Picture, _is_number, _Reader, box_pixels
from .triggers import TriggerConfigError

#: The format this version reads and writes. A change to the format is a new string.
FORMAT = "position-set/1"
#: The manifest's file name inside a set's directory.
MANIFEST = "position-set.json"

_TOP = {"format", "name", "version", "working_size", "items"}
_TOP_OPTIONAL = {"masks", "provenance"}
_ITEM = {"name", "bounds", "min_match", "references"}
_ITEM_OPTIONAL = {"min_contrast", "track"}
_TRACK = {"from", "to", "within"}
_REFERENCE = {"image", "sha256"}


class PositionSetError(TriggerConfigError):
    """A position set that cannot work as written; the message names the field and the file."""


@dataclass(frozen=True)
class Track:
    """The line a thing moves on, ``start`` to ``end`` (``[x, y]`` fractions of the frame), and
    how far its picture's centre may be from it, ``within`` (a fraction of the frame's width)."""

    start: tuple[float, float]
    end: tuple[float, float]
    within: float

    def distance(self, x: float, y: float, width: int, height: int) -> float:
        """How far ``(x, y)`` (fractions) is from the line, in pixels at ``width`` x ``height``."""
        x0, y0 = self.start[0] * width, self.start[1] * height
        x1, y1 = self.end[0] * width, self.end[1] * height
        px, py = x * width, y * height
        dx, dy = x1 - x0, y1 - y0
        return abs(dy * (px - x0) - dx * (py - y0)) / (dx * dx + dy * dy) ** 0.5


@dataclass(frozen=True)
class Item:
    """One thing that moves within ``bounds``, and its pictures."""

    name: str
    bounds: Box
    min_match: float
    references: tuple[Picture, ...]
    #: The least share of its picture's contrast a match must show (0: any); see VID-055.
    min_contrast: float = 0.0
    #: The line it moves on, or ``None``: any place in its bounds; see VID-056.
    track: Track | None = None


@dataclass(frozen=True)
class PositionSet:
    """A loaded, checked position set."""

    path: Path
    name: str
    version: str
    working_size: tuple[int, int]
    masks: tuple[Box, ...]
    items: tuple[Item, ...]
    provenance: Mapping[str, Any] = field(default_factory=dict)


class _PositionReader(_Reader):
    def track(self, value: Any, where: str) -> Track:
        return _track(self, value, where)

    """A reference set's reader, refusing in this format's words."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.manifest = path / MANIFEST

    def fail(self, where: str, problem: str, fix: str | None = None) -> PositionSetError:
        return PositionSetError(
            f"position set {self.path}: {where} {problem}",
            fix=fix
            or f"correct {where} in {self.manifest}; spec-video §Position set has the format",
        )

    def read(self) -> PositionSet:  # type: ignore[override]
        if not self.path.is_dir():
            raise PositionSetError(
                f"position set {self.path} does not exist or is not a directory",
                fix=f"build the set there, or point position_set at the directory that holds {MANIFEST}",
            )
        try:
            text = self.manifest.read_text(encoding="utf-8")
        except OSError:
            raise PositionSetError(
                f"position set {self.path} has no {MANIFEST}",
                fix=f"point position_set at the directory that holds {MANIFEST}",
            ) from None
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise self.fail(MANIFEST, f"is not JSON: {exc}") from None
        top = self.table(data, MANIFEST, _TOP | _TOP_OPTIONAL, _TOP_OPTIONAL)
        if top["format"] != FORMAT:
            raise self.fail(
                "format",
                f"is {top['format']!r}; this version reads {FORMAT}",
                fix=f"rebuild the set in format {FORMAT}",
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
        self.masks = self.boxes(top.get("masks"), "masks")
        provenance = top.get("provenance") or {}
        if not isinstance(provenance, Mapping):
            raise self.fail("provenance", f"is {type(provenance).__name__}, not an object")
        return PositionSet(
            path=self.path,
            name=name,
            version=version,
            working_size=(self.width, self.height),
            masks=self.masks,
            items=self.items(top["items"]),
            provenance=dict(provenance),
        )

    def items(self, value: Any) -> tuple[Item, ...]:
        np = self.np
        if not isinstance(value, (list, tuple)) or not value:
            raise self.fail("items", f"is {value!r}; a set declares one or more items")
        out: list[Item] = []
        for i, raw in enumerate(value):
            table = self.table(raw, f"items[{i}]", _ITEM | _ITEM_OPTIONAL, _ITEM_OPTIONAL)
            name = self.name(table["name"], f"items[{i}] name")
            where = f"items[{i}] ({name})"
            if name in {it.name for it in out}:
                raise self.fail(
                    f"{where} name", f"{name!r} is declared twice; each item has its own"
                )
            bounds = self.box(table["bounds"], f"{where} bounds")
            rows, cols = box_pixels(bounds, self.width, self.height)
            box_shape = (rows.stop - rows.start, cols.stop - cols.start)
            min_match = self.number(table["min_match"], f"{where} min_match", -1.0, 1.0)
            min_contrast = self.number(
                table.get("min_contrast", 0.0), f"{where} min_contrast", 0.0, 10.0
            )
            refs = table["references"]
            if not isinstance(refs, (list, tuple)) or not refs:
                raise self.fail(f"{where} references", "must list one or more pictures")
            pictures: list[Picture] = []
            for j, ref_raw in enumerate(refs):
                ref_where = f"{where} references[{j}]"
                ref = self.table(ref_raw, ref_where, _REFERENCE, set())
                file, digest, values = self.array(ref, ref_where)
                if values.shape[0] > box_shape[0] or values.shape[1] > box_shape[1]:
                    raise self.fail(
                        f"{ref_where} image",
                        f"{file} is {tuple(values.shape)}, larger than its item's bounds "
                        f"{box_shape} (rows, columns) at the working size, so it cannot sit in them",
                        fix=f"widen the bounds of {name}, or take a smaller picture",
                    )
                if float(values.astype(np.float64).std()) < FLAT_STD:
                    raise self.fail(
                        f"{ref_where} image",
                        f"{file} is flat (no contrast), so nothing can match it",
                        fix=f"take {file} where it shows something",
                    )
                pictures.append(Picture(file=file, sha256=digest, array=values))
            track = self.track(table["track"], f"{where} track") if "track" in table else None
            out.append(Item(name, bounds, min_match, tuple(pictures), min_contrast, track))
        return tuple(out)


def _track(reader: Any, value: Any, where: str) -> Track:
    table = reader.table(value, where, _TRACK, set())
    ends = []
    for key in ("from", "to"):
        point = table[key]
        if (
            not isinstance(point, (list, tuple))
            or len(point) != 2
            or not all(_is_number(v) and 0.0 <= v <= 1.0 for v in point)
        ):
            raise reader.fail(
                f"{where} {key}", f"is {point!r}; a point is [x, y], fractions of the frame"
            )
        ends.append((float(point[0]), float(point[1])))
    if ends[0] == ends[1]:
        raise reader.fail(where, "from and to are the same point, so they draw no line")
    within = reader.number(table["within"], f"{where} within", 0.0, 1.0)
    return Track(ends[0], ends[1], within)


def load_position_set(path: str | Path) -> PositionSet:
    """Read and check the set in directory ``path``; :class:`PositionSetError` with a fix if it
    cannot work as written."""
    return _PositionReader(Path(path)).read()


def write_position_set(
    directory: str | Path, manifest: Mapping[str, Any], images: Mapping[str, Any]
) -> Path:
    """Write ``images`` (file name to 2-D luma array) as ``.npy`` into ``directory`` and the
    manifest beside them with each picture's ``sha256`` filled in; the manifest's path.

    The set is loaded back before this returns, so a set that cannot work is refused here,
    with the same :class:`PositionSetError` the trigger would give.
    """
    import io

    np = require_numpy()
    folder = Path(directory)
    folder.mkdir(parents=True, exist_ok=True)
    hashes: dict[str, str] = {}
    for file, image in images.items():
        if Path(file).name != file or not file.endswith(".npy"):
            raise PositionSetError(
                f"picture {file!r} is not a .npy file name",
                fix="name each picture by its file name alone, ending in .npy",
            )
        buf = io.BytesIO()
        np.save(buf, np.asarray(image, dtype=np.float32), allow_pickle=False)
        raw = buf.getvalue()
        (folder / file).write_bytes(raw)
        hashes[file] = hashlib.sha256(raw).hexdigest()
    out = json.loads(json.dumps(manifest))
    for item in out.get("items", []):
        for ref in item.get("references", []):
            if isinstance(ref, dict) and ref.get("image") in hashes:
                ref["sha256"] = hashes[ref["image"]]
    path = folder / MANIFEST
    path.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    load_position_set(folder)
    return path


__all__ = [
    "FORMAT",
    "MANIFEST",
    "Item",
    "PositionSet",
    "PositionSetError",
    "load_position_set",
    "write_position_set",
]
