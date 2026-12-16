# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A backend for tests. It starts nothing, waits for nothing and reaches nothing."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from axiom.agents.runs.handle import RunHandle
from axiom.extensions.builtins.workloads.backend import (
    BackendHandle,
    BackendState,
    NotFinished,
    UnknownHandle,
)


@dataclass(frozen=True)
class BackendCall:
    name: str
    run_id: str
    job_id: str = ""


class FakeBackend:
    """A backend for tests: it records every call and follows a script of states.

    Each ``poll`` returns the next state in the script and stays on the last
    one. It starts nothing, waits for nothing and reaches nothing.
    """

    name = "fake"

    def __init__(
        self,
        script: Sequence[BackendState] = (BackendState.FINISHED,),
        *,
        outputs: Mapping[str, Any] | None = None,
    ) -> None:
        self._default = tuple(BackendState(s) for s in script) or (BackendState.FINISHED,)
        self._scripts: dict[str, tuple[BackendState, ...]] = {}
        self._outputs = MappingProxyType(dict(outputs or {}))
        self._handles: dict[str, BackendHandle] = {}  # run id -> handle
        self._position: dict[str, int] = {}  # job id -> polls answered
        self._state: dict[str, BackendState] = {}  # job id -> last state reported
        self.calls: list[BackendCall] = []
        self.submitted = 0

    def script_for(self, run_id: str, script: Sequence[BackendState]) -> None:
        """Give one run its own script. Must be set before the run is polled."""
        self._scripts[run_id] = tuple(BackendState(s) for s in script)

    def submit(self, run: RunHandle) -> BackendHandle:
        self.calls.append(BackendCall("submit", run.id))
        existing = self._handles.get(run.id)
        if existing is not None:
            return existing
        self.submitted += 1
        handle = BackendHandle(backend=self.name, job_id=f"fake-{self.submitted}", run_id=run.id)
        self._handles[run.id] = handle
        self._position[handle.job_id] = 0
        return handle

    def _known(self, handle: BackendHandle) -> BackendHandle:
        issued = self._handles.get(handle.run_id)
        if issued is None or issued != handle:
            raise UnknownHandle(f"{handle.job_id} was not issued by the {self.name} backend")
        return issued

    def poll(self, handle: BackendHandle) -> BackendState:
        self._known(handle)
        self.calls.append(BackendCall("poll", handle.run_id, handle.job_id))
        last = self._state.get(handle.job_id)
        if last is not None and last.terminal:
            return last
        script = self._scripts.get(handle.run_id, self._default)
        at = self._position[handle.job_id]
        state = script[min(at, len(script) - 1)]
        self._position[handle.job_id] = at + 1
        self._state[handle.job_id] = state
        return state

    def cancel(self, handle: BackendHandle) -> None:
        self._known(handle)
        self.calls.append(BackendCall("cancel", handle.run_id, handle.job_id))
        last = self._state.get(handle.job_id)
        if last is None or not last.terminal:
            self._state[handle.job_id] = BackendState.CANCELLED

    def collect(self, handle: BackendHandle) -> Mapping[str, Any]:
        self._known(handle)
        self.calls.append(BackendCall("collect", handle.run_id, handle.job_id))
        if self._state.get(handle.job_id) is not BackendState.FINISHED:
            raise NotFinished(f"{handle.job_id} has not finished; poll it until it has")
        return self._outputs


__all__ = ["BackendCall", "FakeBackend"]
