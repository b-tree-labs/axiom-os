# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The loop a guest process runs: load the kit's files, answer the node over the channel.

Started by the runtime as ``python -m axiom_guest --fd-in N --fd-out M file.py ...``. The
node calls ``guest.describe``, ``normalize``, ``deposit.open`` / ``deposit.next`` and ``derive``;
guest code reaches the node only
through the ``reader`` it is handed, and only for the functions the session offers.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from .channel import Channel, Refuse, RemoteError
from .registry import Declined, DerivedEvent, GuestError, NotNow, Registry, registry

#: How many rows of one deposit travel in one answer, unless the node asks for fewer.
DEPOSIT_BATCH = 2000


class Reader:
    """Readings for a transform, asked of the node. Answers come back as columns."""

    def __init__(self, channel: Channel) -> None:
        self._channel = channel

    def roles(self) -> dict[str, list[str]]:
        return self._channel.call("reader.roles")

    def channels(self, role: str) -> list[str]:
        return list(self.roles().get(role, ()))

    def readings(
        self, channels: Sequence[str], start: datetime, end: datetime
    ) -> dict[str, list[Any]]:
        """``{"ts": [...], "channel": [...], "value": [...]}`` for the span, oldest first."""
        got = self._channel.call(
            "reader.readings",
            {"channels": list(channels), "start": start.isoformat(), "end": end.isoformat()},
        )
        got["ts"] = [datetime.fromisoformat(t) for t in got.get("ts", ())]
        return got

    def buckets(
        self, channel: str, start: datetime, end: datetime, *, seconds: float = 1.0
    ) -> list[list[Any]]:
        """``[bucket_start, n, min, max, mean, first, last]`` per ``seconds``, oldest first.

        The node computes these, so a transform over a fast feed reads a row a second
        and not every sample.
        """
        got = self._channel.call(
            "reader.buckets",
            {
                "channel": channel,
                "start": start.isoformat(),
                "end": end.isoformat(),
                "seconds": seconds,
            },
        )
        return [[datetime.fromisoformat(row[0]), *row[1:]] for row in got]

    def units(self) -> dict[str, Any]:
        """The feed's channels and the unit each is declared in."""
        return self._channel.call("reader.units")


class Deposit:
    """One deposited file, as a deposit normalizer sees it: its record and its bytes.

    ``path`` is the file, readable and never writable. ``folder`` holds the files
    deposited beside it, reached through :meth:`companion`.
    """

    def __init__(self, wire: dict[str, Any], folder: Sequence[Deposit] = ()) -> None:
        self.record: dict[str, Any] = dict(wire.get("record") or {})
        self.path = Path(str(wire.get("path", "")))
        self.connector = str(wire.get("connector", ""))
        self.folder: tuple[Deposit, ...] = tuple(folder)

    @property
    def name(self) -> str:
        return str(self.record.get("display_name", ""))

    @property
    def source_path(self) -> str:
        return str(self.record.get("source_path", ""))

    @property
    def source_url(self) -> str | None:
        return self.record.get("source_url") or None

    @property
    def content_type(self) -> str:
        return str(self.record.get("content_type", ""))

    @property
    def sha256(self) -> str:
        return str(self.record.get("content_sha256", ""))

    @property
    def suffix(self) -> str:
        return Path(self.name or self.source_path).suffix.lower()

    def companion(self, predicate: Callable[[Deposit], bool]) -> Deposit | None:
        """The one file deposited beside this one that matches, or ``None``. Several is an error."""
        hits = [d for d in self.folder if predicate(d)]
        if len(hits) > 1:
            raise ValueError(
                f"{self.name}: {len(hits)} companion deposits match "
                f"({', '.join(d.name for d in hits)}); the predicate must name one"
            )
        return hits[0] if hits else None


def _row_value(value: Any) -> Any:
    # A reading's time is the one value that is not plain JSON; it is marked so the node
    # gets back the same instant, zone or no zone, that the normalizer returned.
    if isinstance(value, datetime):
        return {"$datetime": value.isoformat()}
    raise TypeError(f"{type(value).__name__} is not a plain value")


def _rows_safe(rows: Any, what: str) -> Any:
    try:
        return json.loads(json.dumps([dict(r) for r in rows], default=_row_value))
    except (TypeError, ValueError) as exc:
        raise GuestError(f"{what} must be dicts of plain values and datetimes: {exc}") from exc


def _json_safe(value: Any, what: str) -> Any:
    try:
        return json.loads(json.dumps(value))
    except (TypeError, ValueError) as exc:
        raise GuestError(f"{what} must be plain JSON values: {exc}") from exc


def offered(channel_of: Any, reg: Registry) -> dict[str, Any]:
    """The functions a guest answers. ``channel_of()`` returns the channel, for the reader."""

    def describe() -> dict[str, Any]:
        return reg.describe()

    def normalize(ref: str, records: list[Any]) -> dict[str, Any]:
        fn = reg.normalizers.get(ref)
        if fn is None:
            raise Refuse(f"no normalizer is registered for {ref!r}")
        results: list[dict[str, Any]] = []
        for record in records:
            # One slot per record, so one bad record does not sink the batch.
            try:
                rows = list(fn(record) or ())
                results.append({"rows": _rows_safe(rows, "a normalizer's rows")})
            except Exception as exc:  # noqa: BLE001 - reported in the record's slot
                results.append({"error": f"{type(exc).__name__}: {exc}"})
        return {"results": results}

    streams: dict[int, Iterator[Any]] = {}

    def deposit_open(ref: str, deposit: dict[str, Any]) -> dict[str, Any]:
        fn = reg.deposits.get(ref)
        if fn is None:
            raise Refuse(f"no deposit normalizer is registered for {ref!r}")
        beside = [Deposit(w) for w in deposit.get("folder") or ()]
        one = Deposit(deposit, beside)

        def rows() -> Iterator[Any]:
            # Nothing of the normalizer runs until the first ``deposit.next``, so whatever
            # it raises, at any point, is reported in an answer and never lost here.
            yield from fn(one) or ()

        number = max(streams, default=0) + 1
        streams[number] = rows()
        return {"stream": number}

    def deposit_next(stream: int, limit: int = DEPOSIT_BATCH) -> dict[str, Any]:
        it = streams.get(stream)
        if it is None:
            raise Refuse(f"no deposit is open as {stream!r}")
        rows: list[Any] = []
        out: dict[str, Any] = {"done": False}
        try:
            while len(rows) < max(1, int(limit)):
                rows.append(next(it))
        except StopIteration:
            out["done"] = True
        except Declined as declined:
            out.update(done=True, declined=declined.reason)
        except Exception as exc:  # noqa: BLE001 - reported with the rows before it
            out.update(done=True, error=f"{type(exc).__name__}: {exc}")
        try:
            out["rows"] = _rows_safe(rows, "a deposit normalizer's rows")
        except GuestError as exc:
            out.update(done=True, rows=[], error=f"GuestError: {exc}")
        if out["done"]:
            streams.pop(stream, None)
        return out

    def deposit_close(stream: int) -> dict[str, Any]:
        it = streams.pop(stream, None)
        if it is not None:
            it.close()  # type: ignore[attr-defined]
        return {"closed": it is not None}

    def derive(
        name: str, start: str, end: str, state: Any = None, params: Any = None
    ) -> dict[str, Any]:
        t = reg.transforms.get(name)
        if t is None:
            raise Refuse(f"no transform is registered as {name!r}")
        try:
            out = t.derive(
                Reader(channel_of()),
                datetime.fromisoformat(start),
                datetime.fromisoformat(end),
                state if state is not None else {},
                params if params is not None else {},
            )
        except NotNow as wait:
            return {"not_now": str(wait)}
        except RemoteError:
            # The node refused something the transform asked for: the node hears its own
            # refusal back as the failure of this call.
            raise
        except Exception as exc:  # noqa: BLE001 - reported, and the guest goes on
            return {"error": f"{type(exc).__name__}: {exc}"}
        events, state_out = out if isinstance(out, tuple) and len(out) == 2 else (out, state)
        wire = []
        for ev in events or ():
            if not isinstance(ev, DerivedEvent):
                raise GuestError(
                    f"transform {name!r} returned {type(ev).__name__}, not a DerivedEvent"
                )
            wire.append(ev.to_wire())
        return {"events": _json_safe(wire, "an event"), "state": _json_safe(state_out, "the state")}

    def probe(**params: Any) -> dict[str, Any]:
        from . import probe as guest_probe

        return guest_probe.observe(params)

    return {
        "guest.describe": describe,
        "guest.probe": probe,
        "normalize": normalize,
        "deposit.open": deposit_open,
        "deposit.next": deposit_next,
        "deposit.close": deposit_close,
        "derive": derive,
    }


class _Registering:
    """What a kit file written the first way calls: ``registry.register(ref, fn)``."""

    def __init__(self, add: Callable[[str], Callable[[Any], Any]]) -> None:
        self._add = add

    def register(self, ref: str, fn: Callable[..., Any]) -> None:
        self._add(ref)(fn)


def _said(fn: Any) -> dict[str, Any]:
    """What a normalizer says of itself, for the version stamped on the rows it makes."""
    module = sys.modules.get(getattr(fn, "__module__", "") or "")
    declared = getattr(fn, "conform_version", None)
    version = getattr(module, "__version__", None)
    return {
        "name": str(getattr(fn, "__qualname__", "") or ""),
        "conform_version": None if declared is None else str(declared),
        "module_version": None if version is None else str(version),
    }


def load(paths: Sequence[str], reg: Registry = registry) -> None:
    """Import each kit file by path, so it fills the registry.

    A file registers with the decorators, or by defining ``register_all(registry)`` (row
    normalizers) or ``register_deposits(registry)`` (deposit normalizers). A file that
    cannot be imported is recorded with its error and the rest still load: the node reads
    the record and decides.
    """
    for i, path in enumerate(paths):
        before = (set(reg.normalizers), set(reg.deposits), set(reg.transforms))
        error: str | None = None
        try:
            spec = importlib.util.spec_from_file_location(f"_kit_{i}_{Path(path).stem}", path)
            if spec is None or spec.loader is None:
                raise GuestError("it cannot be loaded as Python")
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            for attr, add in (
                ("register_all", reg.normalizer),
                ("register_deposits", reg.deposit_normalizer),
            ):
                fn = getattr(module, attr, None)
                if callable(fn):
                    fn(_Registering(add))
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - recorded with the file named
            error = f"{type(exc).__name__}: {exc}"
        rows = sorted(set(reg.normalizers) - before[0])
        files = sorted(set(reg.deposits) - before[1])
        reg.files.append(
            {
                "file": Path(path).name,
                "normalizers": rows,
                "deposits": files,
                "transforms": sorted(set(reg.transforms) - before[2]),
                "functions": {
                    **{ref: _said(reg.normalizers[ref]) for ref in rows},
                    **{ref: _said(reg.deposits[ref]) for ref in files},
                },
                "error": error,
            }
        )


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="axiom_guest")
    ap.add_argument("--fd-in", type=int, required=True)
    ap.add_argument("--fd-out", type=int, required=True)
    ap.add_argument("--handles", action="store_true")
    ap.add_argument("files", nargs="*")
    args = ap.parse_args(argv)
    fd_in, fd_out = args.fd_in, args.fd_out
    if args.handles:
        # Windows hands a child handles, not descriptors.
        import msvcrt
        import os

        fd_in = msvcrt.open_osfhandle(fd_in, os.O_RDONLY | os.O_BINARY)
        fd_out = msvcrt.open_osfhandle(fd_out, os.O_BINARY)
    holder: dict[str, Channel] = {}
    channel = Channel(fd_in, fd_out, offered=offered(lambda: holder["c"], registry))
    holder["c"] = channel
    load(args.files)
    channel.serve()
    return 0
