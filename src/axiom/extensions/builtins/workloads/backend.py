# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The isolation backend interface: four calls (ADR-297 D5).

``submit``, ``poll``, ``cancel``, ``collect``. A container on the node, a
short-lived machine, a virtual machine and a batch scheduler are each a
provider of this one interface. None is built here; the only implementation is
the test fake in ``adapters/fake.py``.

The interface is not stable until two scheduler providers pass one conformance
suite. A backend never holds a credential, so the handle has no place for one.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from axiom.agents.runs.handle import RunHandle


class BackendState(str, Enum):
    QUEUED = "queued"
    """Waiting at the backend. A queue is not a failure."""
    RUNNING = "running"
    FINISHED = "finished"
    FAILED = "failed"
    CANCELLED = "cancelled"
    LOST = "lost"
    """The backend cannot see the job right now. Poll again from the recorded id."""

    @property
    def terminal(self) -> bool:
        return self in (BackendState.FINISHED, BackendState.FAILED, BackendState.CANCELLED)


@dataclass(frozen=True)
class BackendHandle:
    """What ``submit`` returns and the node records, so a job survives a restart."""

    backend: str
    job_id: str
    """The backend's own id for the job."""
    run_id: str


class UnknownHandle(LookupError):
    """A handle this backend never issued."""


class NotFinished(RuntimeError):
    """Outputs were asked for before the job finished."""


@runtime_checkable
class Backend(Protocol):
    def submit(self, run: RunHandle) -> BackendHandle:
        """Start the run, or return the handle it already has. Never starts it twice."""
        ...

    def poll(self, handle: BackendHandle) -> BackendState:
        """Where the job is now. Works from a recorded handle after any restart."""
        ...

    def cancel(self, handle: BackendHandle) -> None:
        """Stop the job and everything it started. No effect on a finished one."""
        ...

    def collect(self, handle: BackendHandle) -> Mapping[str, Any]:
        """The outputs the run declared, and nothing else it left behind."""
        ...


__all__ = [
    "Backend",
    "BackendHandle",
    "BackendState",
    "NotFinished",
    "UnknownHandle",
]
