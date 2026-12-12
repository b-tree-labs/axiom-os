# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A kit's ``conform/`` code on a node, behind the ``kit_code`` flag (ADR-20261207-1637 slice 2).

A node refused every bundle that carried code (ADR-203 decision 6). With the flag on, and
a sandbox runtime that passed the probe at production grade, a bundle's row normalizers are
loaded in a sandbox when it is submitted (so a bundle that does not load is refused before
anyone reviews it), and conform runs the normalizers of every applied bundle in a sandbox
of its own. With the flag off nothing here runs and the node refuses code as before.

What holds on a node that serves several sites:

- A site's code is looked up only for that site's connectors. It never sees a record of
  another site, whatever schema ref the record carries.
- A normalizer the node's own packages supply is never replaced by kit code.
- A row from kit code cannot name a site, a schema ref, a row hash or a conform version:
  the platform fills those, and anything the code put there is dropped.

A kit's ``transforms/*.py`` run in the same sandbox, in the node's derive. A transform reads
through the reader the runner lends it for one call; that reader is already held to one
site, one feed and the feed's watermark, so the code cannot ask for anything else.

A kit's deposit normalizers run there too. A deposit normalizer reads a file's bytes, and
the node's content store holds every site's files side by side, so the code is never shown
the store. Each bundle has a folder of its own, mounted read only (the files-in path of
D5). For one call the node lends it the file in hand and the files deposited beside it,
and takes them back when the next file comes from somewhere else.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
from itertools import islice
from pathlib import Path
from typing import Any

from axiom.infra import sandbox
from axiom.infra.sandbox import Limits, SandboxPolicy
from axiom.infra.sandbox.channel import Refuse

from ..conformance.deposits import Deposit
from ..derive import DEFAULT_CHUNK, DerivedEvent, NotNow, Transform, TransformError
from . import sandboxed
from .project import KitError, KitProject

FLAG = "kit_code"

#: What one bundle's code gets for one conform pass.
LIMITS = Limits(cpu_cores=1.0, memory_mb=1024, processes=16, wall_clock_seconds=3600)

#: What the platform fills on every row. Kit code may not set them.
PLATFORM_FILLS = ("site", "schema_ref", "row_hash", "conform_version", "_deposit")

#: The most readings one ``reader.readings`` answer carries. More is refused: a transform
#: over a fast feed asks for ``reader.buckets``, or for a shorter span.
MAX_READINGS = 200_000


def enabled() -> bool:
    """Whether this node runs kit code (the ``kit_code`` flag; off by default)."""
    try:
        from axiom.extensions.builtins.flags.service import FlagService, env_override

        pinned = env_override(FLAG)
        if pinned is not None:
            return pinned == "on"
        return bool(FlagService().is_enabled(FLAG))
    except Exception:  # noqa: BLE001 - an unreadable flag store leaves kit code off
        return False


def open_guest(policy: SandboxPolicy, modules: list[str], offered: Any = None) -> sandbox.Session:
    """Start a bundle's sandbox. A node accepts only a production-grade runtime.

    The calls a transform makes back are bounded per derive call by what the reader will
    answer, not by a count for the whole pass.
    """
    return sandbox.open_session(
        policy, modules, offered=offered, max_calls=None, least=sandbox.PRODUCTION
    )


def _open(
    root: Path,
    label: str,
    *,
    offered: Any = None,
    transforms: list | None = None,
    lent: Path | None = None,
):
    """The code of the kit at ``root``: ``conform/`` and ``transforms/`` in one sandbox.

    ``lent`` is the one other folder it may read: where the node puts a deposit's files
    for the length of a call.
    """
    return sandboxed.open_code(
        root / "conform",
        also=root / "transforms",
        bronze=lent,
        label=label,
        opener=lambda p, m, o=None: open_guest(p, m, o),
        limits=LIMITS,
        offered=offered,
        transforms=transforms,
    )


def lends(holder: dict[str, Any]) -> dict[str, Callable[..., Any]]:
    """What a transform may ask the node: the reader lent for the call in hand, nothing else."""

    def reader() -> Any:
        lent = holder.get("reader")
        if lent is None:
            raise Refuse("a reader is lent only for the length of a derive call")
        return lent

    def at(text: str) -> datetime:
        return datetime.fromisoformat(str(text))

    def roles() -> dict[str, list[str]]:
        return {role: list(channels) for role, channels in reader().roles().items()}

    def readings(channels: list[str], start: str, end: str) -> dict[str, list[Any]]:
        rows = list(
            islice(
                reader().readings([str(c) for c in channels], at(start), at(end)),
                MAX_READINGS + 1,
            )
        )
        if len(rows) > MAX_READINGS:
            raise Refuse(
                f"that span holds more than {MAX_READINGS} readings, the most one answer "
                "carries. Ask for a shorter span, or for reader.buckets"
            )
        return {
            "ts": [r[0].isoformat() for r in rows],
            "channel": [r[1] for r in rows],
            "value": [r[2] for r in rows],
        }

    def buckets(channel: str, start: str, end: str, seconds: float = 1.0) -> list[list[Any]]:
        got = reader().buckets(str(channel), at(start), at(end), seconds=float(seconds))
        return [[row[0].isoformat(), *row[1:]] for row in got]

    def units() -> dict[str, Any]:
        return dict(reader().units())

    return {
        "reader.roles": roles,
        "reader.readings": readings,
        "reader.buckets": buckets,
        "reader.units": units,
    }


def as_transform(said: dict[str, Any], holder: dict[str, Any]) -> Transform:
    """A kit's transform as the runner runs it: the reader is lent for each call."""
    call = said["derive"]

    def when(text: Any) -> datetime | None:
        return None if text is None else datetime.fromisoformat(str(text))

    def derive(reader: Any, start: datetime, end: datetime, state: Any, params: Any):
        holder["reader"] = reader
        try:
            got = call(start, end, state, params)
        finally:
            holder["reader"] = None
        if "not_now" in got:
            raise NotNow(str(got["not_now"]))
        if got.get("error"):
            raise sandboxed.raised(got["error"])
        events = [
            DerivedEvent(
                start=when(e.get("start")),
                end=when(e.get("end")),
                kind=str(e.get("kind") or ""),
                label=str(e.get("label") or ""),
                confidence=e.get("confidence"),
                channels=tuple(e.get("channels") or ()),
                attributes=dict(e.get("attributes") or {}),
            )
            for e in got["events"]
        ]
        return events, got.get("state")

    if not said.get("family"):
        raise TransformError(f"{said.get('name')}: declares the event family it writes")
    seconds = said.get("chunk_seconds")
    return Transform(
        name=str(said.get("name") or ""),
        version=str(said.get("version") or ""),
        roles=tuple(said.get("roles") or ()),
        family=str(said["family"]),
        derive=derive,
        chunk=timedelta(seconds=float(seconds)) if seconds else DEFAULT_CHUNK,
        # A kit carries its own thresholds; the site's declared configuration, when there
        # is one, still reaches it as params.
        needs_config=False,
    )


def inspect(
    project: KitProject,
    *,
    taken: frozenset[str] | None = None,
    taken_transforms: frozenset[str] | None = None,
    taken_deposits: frozenset[str] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """``(what the code registers, why the node refuses it)`` for a submitted bundle.

    The code is loaded in a sandbox and asked what it registered; none of its functions is
    called. ``taken`` is the schema refs the node's own packages already read,
    ``taken_deposits`` the ones they read deposits of, and ``taken_transforms`` the
    transforms they supply (each looked up when not given).
    """
    if not enabled():
        return {}, [
            "the bundle carries code (conform/*.py or transforms/*.py), and kit code is off on this node "
            f"(the {FLAG} flag). Promote the declarations alone, or ask the node's operator "
            "to turn the flag on"
        ]
    found: list[dict[str, Any]] = []
    try:
        with _open(project.root, project.tenant, transforms=found) as (registry, deposits, loaded):
            refs, files_in = registry.refs(), deposits.refs()
    except KitError as exc:
        return {}, [f"the bundle's code was not accepted: {exc}"]
    if files_in and taken_deposits is None:
        from ..conformance.deposits import DepositRegistry
        from ..conformance.discovery import DEPOSIT_GROUP, register_discovered

        own_deposits = DepositRegistry()
        register_discovered(own_deposits, group=DEPOSIT_GROUP)
        taken_deposits = frozenset(own_deposits.refs())
    problems = [
        f"conform code registers a deposit normalizer for {ref!r}, which this node's own "
        "packages already read deposits of. Kit code never replaces one; use a schema ref "
        "of your own"
        for ref in files_in
        if ref in (taken_deposits or ())
    ]
    if taken is None:
        from ..conformance.runner import build_registry

        taken = frozenset(build_registry()[0].refs())
    problems += [
        f"conform code registers a normalizer for {ref!r}, which this node's own packages "
        "already read. Kit code never replaces one; use a schema ref of your own"
        for ref in refs
        if ref in taken
    ]
    if found and taken_transforms is None:
        from ..derive import TransformRegistry
        from ..derive.runner import discover

        own = TransformRegistry()
        discover(own)
        taken_transforms = frozenset(t.name for t in own.all())
    for said in found:
        try:
            as_transform(said, {})
        except TransformError as exc:
            problems.append(f"the transform is not one a node can run: {exc}")
            continue
        if said["name"] in (taken_transforms or ()):
            problems.append(
                f"the bundle registers a transform named {said['name']!r}, which this node's "
                "own packages already supply. Kit code never replaces one; use a name of your own"
            )
    if not refs and not files_in and not found and not problems:
        problems.append("the bundle's code registers no normalizer and no transform")
    what: dict[str, Any] = {"normalizers": refs, "files": loaded}
    if files_in:
        what = {"normalizers": refs, "deposits": files_in, "files": loaded}
    if found:
        what["transforms"] = [
            {k: said.get(k) for k in ("name", "version", "roles", "family")} for said in found
        ]
    return what, problems


def _platform_fills(fn: Callable[[dict[str, Any]], list[dict[str, Any]]]) -> Callable[..., Any]:
    def normalize(record: dict[str, Any]) -> list[dict[str, Any]]:
        return [{k: v for k, v in row.items() if k not in PLATFORM_FILLS} for row in fn(record)]

    normalize.conform_version = getattr(fn, "conform_version", None)  # type: ignore[attr-defined]
    return normalize


def _lend(source: Path, to: Path) -> None:
    """Put one file of the content store where a bundle's code may read it.

    A link where the file system gives one: no byte is copied and the store's file is
    not touched. A copy otherwise (another volume), and always on Windows, where a file
    is readable by the sandbox's identity only when it is created inside the folder.
    """
    if os.name != "nt":
        try:
            os.link(source, to)
            return
        except OSError:
            pass
    shutil.copyfile(source, to)


class _Lender:
    """One bundle's folder of lent files: the deposit in hand and what was beside it."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self._held: tuple[frozenset[str], Path] | None = None
        self._count = 0

    def lend(self, deposit: Deposit) -> Deposit:
        """``deposit`` as the code is handed it: every path inside the bundle's folder."""
        every = (deposit, *deposit.folder)
        key = frozenset(str(d.path) for d in every)
        if self._held is None or self._held[0] != key:
            # Files deposited together are read one after another and lent once.
            self.take_back()
            self._count += 1
            # Made plainly (not ``mkdtemp``), so it inherits what the mount was granted.
            held = self.folder / str(self._count)
            held.mkdir()
            for d in every:
                to = held / (d.sha256 or d.path.name)
                if not to.exists():
                    _lend(d.path, to)
            self._held = (key, held)
        held = self._held[1]

        def lent(d: Deposit) -> Deposit:
            return Deposit(
                record=d.record, path=held / (d.sha256 or d.path.name), connector=d.connector
            )

        return Deposit(
            record=deposit.record,
            path=lent(deposit).path,
            connector=deposit.connector,
            folder=tuple(lent(d) for d in deposit.folder),
        )

    def take_back(self) -> None:
        if self._held is not None:
            shutil.rmtree(self._held[1], ignore_errors=True)
            self._held = None


def _lending(fn: Callable[[Deposit], Any], lender: _Lender) -> Callable[..., Any]:
    """A kit's deposit normalizer as conform calls it: lent the files, and held to its rows."""

    def read(deposit: Deposit) -> Iterator[dict[str, Any]]:
        for row in fn(lender.lend(deposit)):
            yield {k: v for k, v in row.items() if k not in PLATFORM_FILLS}

    read.conform_version = getattr(fn, "conform_version", None)  # type: ignore[attr-defined]
    return read


class _ForSite:
    """What one site's connectors are read with: the node's normalizers, then the site's own."""

    def __init__(self, base: Any, own: dict[str, Callable[..., Any]]) -> None:
        self._base = base
        self._own = own

    def get(self, ref: str) -> Callable[..., Any] | None:
        fn = self._base.get(ref)
        return fn if fn is not None else self._own.get(ref)

    def refs(self) -> list[str]:
        return sorted({*self._base.refs(), *self._own})


class KitCode:
    """The node's own normalizers and transforms, plus each site's applied kit code.

    Used as the registry of a conform pass, or of a derive pass, and as a context manager:
    leaving it ends every sandbox. Asked without a site (``get``, ``refs``, ``all``) it
    answers for the node's own only. ``report`` says, per site and bundle, what was loaded
    or why not.
    """

    def __init__(self, base: Any = None, *, transforms: Any = None) -> None:
        if base is None:
            from ..conformance import NormalizerRegistry

            base = NormalizerRegistry()
        self._base = base
        self._base_transforms = transforms
        self._own: dict[str, dict[str, Callable[..., Any]]] = {}
        self._transforms: dict[str, dict[str, Transform]] = {}
        self._files_in: dict[str, dict[str, Callable[..., Any]]] = {}
        self._holders: dict[str, list[dict[str, Any]]] = {}
        self._views: dict[str, _ForSite] = {}
        self._stack = ExitStack()
        self.report: dict[str, list[dict[str, Any]]] = {}

    def __enter__(self) -> KitCode:
        return self

    def __exit__(self, *exc: object) -> None:
        self._stack.close()

    def get(self, ref: str) -> Callable[..., Any] | None:
        return self._base.get(ref)

    def refs(self) -> list[str]:
        return self._base.refs()

    def for_site(self, site: str) -> _ForSite:
        if site not in self._views:
            self._views[site] = _ForSite(self._base, self._own.setdefault(site, {}))
        return self._views[site]

    def deposits(self, base: Any) -> _Deposits:
        """The registry a deposit pass reads with: ``base`` (the node's own deposit
        normalizers), then each site's own, asked per site."""
        return _Deposits(base, self._files_in)

    def all(self) -> list[Transform]:
        return [] if self._base_transforms is None else self._base_transforms.all()

    def transforms_for(self, site: str) -> list[Transform]:
        """The node's own transforms, then the site's own, by name."""
        own = self._transforms.get(site, {})
        return [*self.all(), *(own[name] for name in sorted(own))]

    def lent(self, site: str) -> Any:
        """The reader a transform of ``site`` holds at this moment, or ``None``."""
        for holder in self._holders.get(site, ()):
            if holder.get("reader") is not None:
                return holder["reader"]
        return None

    def add(self, site: str, root: Path, *, bundle: int) -> None:
        """Start the code of the kit at ``root`` for ``site``. A failure is reported and
        nothing is added."""
        entry: dict[str, Any] = {"bundle": bundle}
        self.report.setdefault(site, []).append(entry)
        holder: dict[str, Any] = {"reader": None}
        found: list[dict[str, Any]] = []
        # Entered first, so it is removed after the sandbox that could read it has ended.
        folder = self._stack.enter_context(tempfile.TemporaryDirectory(prefix="axiom-kit-lent-"))
        lender = _Lender(Path(os.path.realpath(folder)))
        try:
            registry, deposits, loaded = self._stack.enter_context(
                _open(root, site, offered=lends(holder), transforms=found, lent=lender.folder)
            )
        except KitError as exc:
            entry["error"] = str(exc)
            return
        self._holders.setdefault(site, []).append(holder)
        own = self._own.setdefault(site, {})
        shadowed = []
        for ref in registry.refs():
            if self._base.get(ref) is not None or ref in own:
                shadowed.append(ref)
                continue
            own[ref] = _platform_fills(registry.get(ref))
        entry.update(normalizers=sorted(set(registry.refs()) - set(shadowed)))
        if deposits.refs():
            # Whether the node's own packages read the ref is known only to the deposit
            # pass, which holds their registry: it is asked first there (``_Deposits``).
            files_in = self._files_in.setdefault(site, {})
            mine_in = [ref for ref in deposits.refs() if ref not in files_in]
            shadowed += [ref for ref in deposits.refs() if ref in files_in]
            files_in.update({ref: _lending(deposits.get(ref), lender) for ref in mine_in})
            entry["deposits"] = mine_in
        entry["files"] = loaded
        mine = self._transforms.setdefault(site, {})
        taken = {t.name for t in self.all()}
        added = []
        for said in found:
            name = str(said.get("name"))
            if name in taken or name in mine:
                shadowed.append(name)
                continue
            try:
                mine[name] = as_transform(said, holder)
            except TransformError as exc:
                entry.setdefault("refused", []).append(str(exc))
                continue
            added.append(name)
        if found:
            entry["transforms"] = sorted(added)
        if shadowed:
            entry["shadowed"] = shadowed


class _Deposits:
    """The node's own deposit normalizers, then each site's applied kit code, per site.

    Asked without a site it answers for the node's own only.
    """

    def __init__(self, base: Any, own: dict[str, dict[str, Callable[..., Any]]]) -> None:
        self._base = base
        self._own = own
        self._views: dict[str, _ForSite] = {}

    def get(self, ref: str) -> Callable[..., Any] | None:
        return self._base.get(ref)

    def refs(self) -> list[str]:
        return self._base.refs()

    def for_site(self, site: str) -> _ForSite:
        if site not in self._views:
            self._views[site] = _ForSite(self._base, self._own.setdefault(site, {}))
        return self._views[site]


def applied(cur: Any) -> list[tuple[int, str, bytes]]:
    """``(bundle id, site, bundle)`` for every applied bundle that carries code, oldest first."""
    from .host import SCHEMA

    cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"{SCHEMA}.bundles",))
    if not cur.fetchone()[0]:
        return []
    cur.execute(
        f"SELECT id, site, bundle FROM {SCHEMA}.bundles "  # noqa: S608 - a constant schema name
        "WHERE state = 'applied' AND (manifest->>'has_code')::boolean "
        "ORDER BY applied_at NULLS LAST, id"
    )
    return [(int(i), str(site), bytes(data)) for i, site, data in cur.fetchall()]


@contextmanager
def _for_pass(
    cur: Any, code: KitCode, sites: frozenset[str] | None
) -> Iterator[tuple[KitCode, dict[str, Any]]]:
    from .bundle import unpack

    report: dict[str, Any] = {"sites": code.report}
    with code, tempfile.TemporaryDirectory(prefix="axiom-kit-code-") as tmp:
        try:
            # Its own (nested) transaction: a registry this login may not read fails
            # here alone and leaves the pass's transaction as it was.
            with cur.connection.transaction():
                bundles = applied(cur)
        except Exception as exc:  # noqa: BLE001 - the pass goes on without kit code
            report["error"] = f"the kit registry could not be read: {str(exc).splitlines()[0]}"
            bundles = []
        for bundle_id, site, data in bundles:
            if sites is not None and site not in sites:
                continue
            try:
                root = unpack(data, Path(tmp) / str(bundle_id))
            except KitError as exc:
                code.report.setdefault(site, []).append({"bundle": bundle_id, "error": str(exc)})
                continue
            code.add(site, root, bundle=bundle_id)
        yield code, report


@contextmanager
def for_conform(
    cur: Any, registry: Any, *, sites: frozenset[str] | None = None
) -> Iterator[tuple[Any, dict[str, Any] | None]]:
    """``(the registry conform reads with, the kit-code report)`` for one pass.

    With the flag off: the registry it was given and no report. With it on: a
    :class:`KitCode` over it holding every applied bundle's code for ``sites`` (all sites
    when ``None``). A registry that cannot be read, or a bundle that cannot be unpacked, is
    in the report; the pass goes on with the node's own normalizers.
    """
    if not enabled():
        yield registry, None
        return
    with _for_pass(cur, KitCode(registry), sites) as (code, report):
        yield code, report


@contextmanager
def for_derive(
    cur: Any, registry: Any, *, sites: frozenset[str] | None = None
) -> Iterator[tuple[Any, dict[str, Any] | None]]:
    """``(the registry derive runs from, the kit-code report)`` for one pass, as
    :func:`for_conform` is for conform. The runner asks it for each site's transforms."""
    if not enabled():
        yield registry, None
        return
    with _for_pass(cur, KitCode(transforms=registry), sites) as (code, report):
        yield code, report


__all__ = [
    "FLAG",
    "LIMITS",
    "PLATFORM_FILLS",
    "KitCode",
    "applied",
    "enabled",
    "for_conform",
    "for_derive",
    "inspect",
    "open_guest",
]
