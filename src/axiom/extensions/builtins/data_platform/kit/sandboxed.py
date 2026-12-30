# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A kit's ``conform/`` files, run in a sandbox (ADR-20261207-1637 slice 2).

The files are never imported into this process. They are loaded by the guest loop inside
one session of the sandbox primitive, which may read the kit's ``conform/`` folder and its
sample bronze and nothing else, has no network, and is ended when the caller is done.

What the callers hold is unchanged: a :class:`NormalizerRegistry` and a
:class:`DepositRegistry` whose functions take a record or a deposit and give rows. Each
function here forwards over the channel. What kit code raises is raised here under the
name it was raised with, so every message a provider reads says what it said before.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from axiom.infra import sandbox
from axiom.infra.sandbox import Limits, Mount, SandboxPolicy

from ..conformance import NormalizerRegistry
from ..conformance.deposits import Deposit, DepositDeclined, DepositRegistry
from .project import KitError, KitProject

#: What one kit's code gets while it is tried or checked. The wall clock is for the whole
#: try: one deposit can be a history dump of millions of readings.
LIMITS = Limits(cpu_cores=1.0, memory_mb=1024, processes=16, wall_clock_seconds=1800)

#: How many rows of one deposit are asked for at a time.
DEPOSIT_BATCH = 2000


class KitCodeRaised(Exception):
    """What kit code raised in its sandbox. Its class is named as the code named it."""


def open_guest(policy: SandboxPolicy, modules: list[str], offered: Any = None) -> sandbox.Session:
    """Start the kit's sandbox. The author's own machine may use a development-grade runtime."""
    return sandbox.open_session(policy, modules, offered=offered, least=sandbox.DEVELOPMENT)


def raised(text: str) -> Exception:
    """The exception kit code raised, under the name it raised it with."""
    name, sep, message = str(text).partition(": ")
    if not name.isidentifier():
        name, message = "Exception", str(text)
    elif not sep:
        message = ""
    return type(name, (KitCodeRaised,), {})(message)


def _revive(value: Any) -> Any:
    if isinstance(value, dict):
        if len(value) == 1 and isinstance(value.get("$datetime"), str):
            return datetime.fromisoformat(value["$datetime"])
        return {k: _revive(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_revive(v) for v in value]
    return value


def _rows_shape(rows: Any) -> None:
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise ValueError("rows must be a list of dicts")


class _Guest:
    """The one session a kit's code runs in, and the calls its functions forward."""

    def __init__(self, session: sandbox.Session) -> None:
        self._session = session
        self._ended: str | None = None

    def close(self) -> None:
        self._ended = self._ended or "its sandbox is closed"
        self._session.close()

    def call(self, method: str, params: dict[str, Any], check: Callable[[Any], None]) -> Any:
        if self._ended is not None:
            raise KitError(f"kit code cannot be called: {self._ended}")
        try:
            return self._session.call(method, params, check=check)
        except sandbox.GuestFailed as exc:
            raise KitError(f"kit code refused the call: {exc}") from None
        except sandbox.SessionEnded as exc:
            self._ended = f"its sandbox was stopped ({exc.reason}): {exc}"
            raise KitError(f"kit code was stopped ({exc.reason}): {exc}") from None

    def normalizer(
        self, ref: str, version: str
    ) -> Callable[[dict[str, Any]], list[dict[str, Any]]]:
        def shape(result: Any) -> None:
            slots = result["results"]
            if not isinstance(slots, list) or len(slots) != 1 or not isinstance(slots[0], dict):
                raise ValueError("one record gets one answer")
            if "error" not in slots[0]:
                _rows_shape(slots[0].get("rows"))

        def normalize(record: dict[str, Any]) -> list[dict[str, Any]]:
            slot = self.call("normalize", {"ref": ref, "records": [record]}, shape)["results"][0]
            if "error" in slot:
                raise raised(slot["error"])
            return [_revive(row) for row in slot["rows"]]

        normalize.conform_version = version  # type: ignore[attr-defined]
        return normalize

    def transform(self, name: str) -> Callable[..., dict[str, Any]]:
        """``derive(start, end, state, params)`` for one registered transform, as it answers."""

        def shape(result: Any) -> None:
            if not isinstance(result, dict):
                raise ValueError("a derive answer is a dict")
            if "not_now" not in result and "error" not in result:
                _rows_shape(result["events"])

        def derive(start: datetime, end: datetime, state: Any, params: Any) -> dict[str, Any]:
            asked = {
                "name": name,
                "start": start.isoformat(),
                "end": end.isoformat(),
                "state": state,
                "params": params,
            }
            return self.call("derive", asked, shape)

        return derive

    def deposit_normalizer(
        self, ref: str, version: str
    ) -> Callable[[Deposit], Iterator[dict[str, Any]]]:
        def opened(result: Any) -> None:
            if not isinstance(result["stream"], int):
                raise ValueError("an open deposit is a number")

        def batch(result: Any) -> None:
            _rows_shape(result["rows"])
            if not isinstance(result["done"], bool):
                raise ValueError("a batch says whether it is the last")

        def closed(result: Any) -> None:
            return None

        def wire(d: Deposit) -> dict[str, Any]:
            return {"record": d.record, "path": str(d.path), "connector": d.connector}

        def read(deposit: Deposit) -> Iterator[dict[str, Any]]:
            asked = {**wire(deposit), "folder": [wire(d) for d in deposit.folder]}
            stream = self.call("deposit.open", {"ref": ref, "deposit": asked}, opened)["stream"]
            done = False
            try:
                while not done:
                    got = self.call(
                        "deposit.next", {"stream": stream, "limit": DEPOSIT_BATCH}, batch
                    )
                    done = got["done"]
                    for row in got["rows"]:
                        yield _revive(row)
                    if got.get("declined") is not None:
                        raise DepositDeclined(str(got["declined"]))
                    if got.get("error"):
                        raise raised(got["error"])
            finally:
                if not done and self._ended is None:
                    self.call("deposit.close", {"stream": stream}, closed)

        read.conform_version = version  # type: ignore[attr-defined]
        return read


def _version(label: str, file: str, said: dict[str, Any]) -> str:
    if said.get("conform_version"):
        return str(said["conform_version"])
    name = f"kit_conform_{label}_{Path(file).stem}.{said.get('name') or ''}".strip(".")
    return f"{name}=={said['module_version']}" if said.get("module_version") else name


@contextmanager
def open_code(
    folder: Path,
    *,
    label: str,
    bronze: Path | None = None,
    opener: Callable[..., sandbox.Session] | None = None,
    limits: Limits | None = None,
    also: Path | None = None,
    offered: Any = None,
    transforms: list[dict[str, Any]] | None = None,
    registered_in: dict[str, str] | None = None,
) -> Iterator[tuple[NormalizerRegistry, DepositRegistry, list[str]]]:
    """The normalizers the ``*.py`` files in ``folder`` register, live for the ``with`` block.

    The sandbox may read ``folder`` and, when given, ``bronze``; nothing else. ``label``
    names the kit in the version stamped on rows. ``opener`` starts the sandbox: the
    default accepts a development-grade runtime (an author's own machine); a node passes
    one that does not.

    ``also`` is a second folder of files loaded into the same sandbox (a kit's
    ``transforms/``). ``offered`` is what the node answers when the code calls back.
    ``transforms``, when given, is filled with what the code registered as transforms, each
    with ``derive``, the function that calls it. ``registered_in``, when given, is filled with the
    file that registered each transform, by the transform's name.
    """
    registry = NormalizerRegistry()
    deposits = DepositRegistry()
    loaded: list[str] = []
    folders = [f for f in (folder, also) if f is not None and f.is_dir()]
    files = [p for f in folders for p in sorted(f.glob("*.py")) if not p.name.startswith("_")]
    guest: _Guest | None = None
    try:
        if files:
            mounts = [Mount(f"code{i}", str(f)) for i, f in enumerate(folders)]
            if bronze is not None and bronze.is_dir():
                mounts.append(Mount("bronze", str(bronze)))
            policy = SandboxPolicy(limits=limits or LIMITS, mounts=tuple(mounts))
            try:
                session = (opener or open_guest)(policy, [str(p) for p in files], offered)
            except sandbox.SandboxRefused as exc:
                why = "; ".join(f"{r.why} (to fix: {r.fix})" for r in exc.refusals)
                raise KitError(
                    f"the kit's conform/ code runs in a sandbox, and none could be started: {why}"
                ) from None
            except sandbox.SandboxError as exc:
                raise KitError(f"the kit's sandbox did not start: {exc}") from None
            guest = _Guest(session)
            by_name = {p.name: p for p in files}
            if transforms is not None:
                transforms.extend(
                    {**t, "derive": guest.transform(str(t["name"]))}
                    for t in session.guest.get("transforms") or ()
                )
            for said in session.guest.get("files") or ():
                path = by_name.get(str(said.get("file")), folder / str(said.get("file")))
                if said.get("error"):
                    raise KitError(f"{path}: importing it failed: {said['error']}")
                functions = said.get("functions") or {}
                if registered_in is not None:
                    registered_in.update({str(name): path.name for name in said.get("transforms") or ()})
                rows, files_in = said.get("normalizers") or (), said.get("deposits") or ()
                if not rows and not files_in and not said.get("transforms"):
                    raise KitError(
                        f"{path}: it registers nothing. Define register_all(registry) (rows) "
                        f"or register_deposits(registry) (mirrored files) for your schema_ref"
                    )
                for ref in rows:
                    version = _version(label, path.name, functions.get(ref) or {})
                    registry.register(ref, guest.normalizer(ref, version))
                for ref in files_in:
                    version = _version(label, path.name, functions.get(ref) or {})
                    deposits.register(ref, guest.deposit_normalizer(ref, version))
                loaded.append(path.name)
        yield registry, deposits, loaded
    finally:
        if guest is not None:
            guest.close()


@contextmanager
def open_normalizers(
    project: KitProject,
) -> Iterator[tuple[NormalizerRegistry, DepositRegistry, list[str]]]:
    """The kit's normalizers on its author's machine, live for the ``with`` block.

    ``(registry, deposits, loaded)``: row normalizers by schema ref, deposit normalizers by
    schema ref, and the ``conform/`` files that were loaded. A file registers with the
    ``axiom_guest`` decorators, or by defining ``register_all(registry)`` (rows) or
    ``register_deposits(registry)`` (mirrored files); a deposit normalizer is required
    exactly when ``kit.toml`` declares a ``kind = "deposit"`` source.
    """
    with open_code(
        project.folder("conform"),
        label=project.role,
        bronze=project.folder("samples") / "bronze",
    ) as (registry, deposits, loaded):
        missing = {
            ref for ref in project.deposit_sources.values() if ref and deposits.get(ref) is None
        }
        if missing:
            raise KitError(
                f"kit.toml declares deposit source(s) with schema_ref "
                f"{', '.join(sorted(missing))} but no conform/*.py registers a deposit "
                f"normalizer for them (register_deposits)"
            )
        yield registry, deposits, loaded


__all__ = [
    "DEPOSIT_BATCH",
    "LIMITS",
    "KitCodeRaised",
    "open_code",
    "open_guest",
    "open_normalizers",
    "raised",
]
