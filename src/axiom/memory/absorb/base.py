# Copyright (c) 2026 The University of Texas at Austin
# SPDX-License-Identifier: Apache-2.0

"""Absorb adapter seam (ADR-087 D8, PRD F3).

One adapter per harness memory model (markdown-hierarchy, local
structured store, vector/passage, cloud API). Adapters are **read-only**
against source stores: they scan, normalize, and yield
:class:`FragmentCandidate`s stamped with a write-once ``SourceOrigin``
coordinate — they never write anywhere. All writes land via the D2
import primitive (:func:`axiom.memory.absorb.importer.import_candidates`),
which goes through ``CompositionService`` — the single door in.

Schema drift in app-owned stores degrades to skip-with-audit
(:class:`SkippedSource` records in the scan), never a crash and never a
partial write.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from axiom.memory.fragment import SourceOrigin


@dataclass(frozen=True)
class FragmentCandidate:
    """A normalized, not-yet-written memory read out of a source store.

    ``content`` is the eventual fragment content dict; ``cognitive_type``
    is a MIRIX type name (adapters emit ``semantic`` unless the source
    carries stronger typing); ``origin`` is the ADR-087 D1 coordinate —
    ``(harness, account, source_ref)`` is the idempotency key that
    suppresses re-absorb echo downstream.
    """

    content: dict[str, Any]
    cognitive_type: str
    origin: SourceOrigin


@dataclass(frozen=True)
class SkippedSource:
    """One source location an adapter (or the importer) could not use.

    ``source`` names the store/file/row; ``reason`` says why. Skips are
    surfaced in reports and audit-logged on import — degraded, never
    silent.
    """

    source: str
    reason: str


@dataclass
class AbsorbScan:
    """What one adapter scan produced: candidates + what it skipped."""

    candidates: list[FragmentCandidate] = field(default_factory=list)
    skipped: list[SkippedSource] = field(default_factory=list)


@runtime_checkable
class AbsorbAdapter(Protocol):
    """Structural contract every absorb adapter satisfies.

    ``harness`` is the origin-coordinate harness label the adapter
    stamps; ``scan()`` reads the source store (read-only) and returns
    an :class:`AbsorbScan`. Adapters hold no write handles.
    """

    harness: str

    def scan(self) -> AbsorbScan: ...


@runtime_checkable
class SessionCapable(Protocol):
    """Optional second capability: read whole conversations (see :mod:`.sessions`).

    Additive and read-only, like ``scan()``: an adapter or reader that has it can list a harness's
    sessions (newest first) and load one by its source id. Nothing here writes to the source.
    """

    harness: str

    def list_sessions(self, limit: int = 50) -> list[Any]: ...

    def load_session(self, source_session_id: str) -> Any | None: ...


__all__ = [
    "AbsorbAdapter",
    "SessionCapable",
    "AbsorbScan",
    "FragmentCandidate",
    "SkippedSource",
]


def file_stamps(paths: list[Path]) -> dict[str, str]:
    """A cheap fingerprint of files: ``path -> "<mtime_ns>:<size>"``. Missing files are left out.

    Adapters use it for ``fingerprint()``: if no stamp changed since the last sync, nothing
    needs to be read, parsed or looked up in the ledger.
    """
    out: dict[str, str] = {}
    for path in paths:
        try:
            st = Path(path).stat()
        except OSError:
            continue
        out[str(path)] = f"{st.st_mtime_ns}:{st.st_size}"
    return out
