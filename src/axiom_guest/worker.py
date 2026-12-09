# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The loop a guest process runs: load the kit's files, answer the node over the channel.

Started by the runtime as ``python -m axiom_guest --fd-in N --fd-out M file.py ...``. The
node calls ``guest.describe``, ``normalize`` and ``derive``; guest code reaches the node only
through the ``reader`` it is handed, and only for the functions the session offers.
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from .channel import Channel, Refuse
from .registry import DerivedEvent, GuestError, NotNow, Registry, registry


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


def _json_safe(value: Any, what: str) -> Any:
    import json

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
                rows = fn(record)
                results.append({"rows": _json_safe(list(rows or ()), "a normalizer's rows")})
            except Exception as exc:  # noqa: BLE001 - reported in the record's slot
                results.append({"error": f"{type(exc).__name__}: {exc}"})
        return {"results": results}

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
        "derive": derive,
    }


def load(paths: Sequence[str]) -> None:
    """Import each kit file by path, so its decorators fill the registry."""
    for i, path in enumerate(paths):
        spec = importlib.util.spec_from_file_location(f"_kit_{i}_{Path(path).stem}", path)
        if spec is None or spec.loader is None:
            raise GuestError(f"{path} cannot be loaded as Python")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)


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
