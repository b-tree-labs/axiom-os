# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Builds the seam for one node: the provider the setting names, the gate, the store.

A node is its state directory. Providers are cached per node and per name, so a
second skill call reuses the first call's provider, and a changed setting
constructs the newly selected one on the next call, with nothing else to do.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import gate
from .provider import AgentProvider, Health, ProviderError
from .registry import resolve_provider, selected_name
from .seam import AgentSeam, Result
from .store import A2AStore

_lock = threading.Lock()
_options: dict[str, dict[str, Any]] = {}
_cache: dict[tuple[str, str], AgentProvider] = {}
_decider: Callable[[str, str, str], gate.Decision] | None = None


def configure_node(state_dir: Path | str, **provider_options: Any) -> None:
    """Options the selected provider's factory receives for the node at ``state_dir`` (a host or test hook)."""
    _options[str(state_dir)] = provider_options


def set_decider(fn: Callable[[str, str, str], gate.Decision] | None) -> None:
    """Swap the decider (tests, a host with its own context). Never reachable from skill params."""
    global _decider
    _decider = fn


def reset() -> None:
    with _lock:
        for p in _cache.values():
            try:
                p.close()
            except Exception:  # noqa: BLE001
                pass
        _cache.clear()
        _options.clear()


def provider_for(state_dir: Path | str, sample: bool = False) -> AgentProvider:
    if sample:
        from .sample import SampleSite

        with _lock:
            key = (str(state_dir), "\0sample")
            if key not in _cache:
                _cache[key] = SampleSite()
            return _cache[key]
    name = selected_name()
    key = (str(state_dir), name)
    with _lock:
        for k in [k for k in _cache if k[0] == key[0] and k[1] != name]:
            _cache.pop(k).close()
        if key not in _cache:
            _cache[key] = resolve_provider(name, **_options.get(str(state_dir), {}))
        return _cache[key]


def seam_for(state_dir: Path | str, actor: str = "", sample: bool = False) -> AgentSeam:
    provider = provider_for(state_dir, sample)
    # The sample site keeps its own store, so it is never mixed into the real lists.
    root = Path(state_dir) / ("a2a-sample" if sample else "a2a")
    return AgentSeam(provider, _decider or gate.axiom_decider, A2AStore(root), actor)


def run(
    state_dir: Path | str, actor: str, op: Callable[[AgentSeam], Result], sample: bool = False
) -> Result:
    try:
        res = op(seam_for(state_dir, actor, sample))
    except ProviderError as exc:
        return Result(False, "error", reason=str(exc), sample=sample)
    if sample:
        res.sample = True
        items = res.value.get("messages") if isinstance(res.value, dict) else res.value
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict):
                item["sample"] = True
        if isinstance(res.value, dict):
            res.value["sample"] = True
    return res


def status(state_dir: Path | str) -> Health:
    """What a screen shows before anything works: the first thing that is not ready, with its next step."""
    name = selected_name()
    if not name:
        return Health(
            "no_provider",
            "No agent provider is selected.",
            "Try the sample site (agents.sample_start), or set agents.a2a_provider.",
        )
    try:
        provider = provider_for(state_dir)
    except ProviderError as exc:
        return Health("provider_not_installed", str(exc), f"Install the {name} provider extension.")
    try:
        h = provider.health()
        if h.state != "ready":
            return h
        if not provider.peers():
            return Health(
                "no_peers", "The provider is running and has no peers.", "Pair with another site."
            )
    except ProviderError as exc:
        return Health("not_configured", str(exc), "Finish setting up the provider.")
    return Health("ready")


def remove_sample(state_dir: Path | str) -> dict[str, int]:
    """Remove the sample site and everything it made, in one step."""
    import shutil

    with _lock:
        p = _cache.pop((str(state_dir), "\0sample"), None)
    root = Path(state_dir) / "a2a-sample"
    made = (
        sum(len(A2AStore(root).read(f)) for f in ("outbox", "inbox", "held", "offers", "audit"))
        if root.exists()
        else 0
    )
    if root.exists():
        shutil.rmtree(root)
    return {"records_removed": made, "was_running": int(p is not None)}
