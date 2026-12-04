# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Which provider is in use: the ``agents.a2a_provider`` setting, nothing else.

A provider is found by name from, in order: providers registered in this
process (tests, hosts), the ``axiom.agent_providers`` entry-point group, and
``agent_provider`` blocks in installed extension manifests. Callers never name
one; skills ask :func:`resolve_provider`.
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import Callable
from typing import Any

from .provider import AgentProvider, ProviderError

log = logging.getLogger("axiom.agents.a2a")

SETTING = "agents.a2a_provider"
ENTRY_POINT_GROUP = "axiom.agent_providers"
KIND = "agent_provider"

Factory = Callable[..., AgentProvider]
_registered: dict[str, Factory] = {}


def register_provider(name: str, factory: Factory) -> None:
    _registered[name] = factory


def unregister_provider(name: str) -> None:
    _registered.pop(name, None)


def selected_name() -> str:
    try:
        from axiom.extensions.builtins.settings.store import SettingsStore

        return str(SettingsStore().get(SETTING, "") or "").strip()
    except Exception:  # noqa: BLE001 - no settings store means nothing selected
        return ""


def _load(entry: str) -> Factory:
    mod, _, attr = entry.partition(":")
    return getattr(importlib.import_module(mod), attr)


def _entry_point(name: str) -> Factory | None:
    from importlib.metadata import entry_points

    for ep in entry_points(group=ENTRY_POINT_GROUP):
        if ep.name == name:
            return ep.load()
    return None


def _manifest_declared(name: str) -> Factory | None:
    try:
        import tomllib

        from axiom.extensions.discovery import discover_extensions

        for ext in discover_extensions():
            toml = ext.root / "axiom-extension.toml"
            if not toml.is_file():
                continue
            data = tomllib.loads(toml.read_text(encoding="utf-8"))
            for prov in data.get("extension", {}).get("provides", []):
                if prov.get("kind") == KIND and prov.get("name") == name and prov.get("entry"):
                    return _load(prov["entry"])
    except Exception as exc:  # noqa: BLE001 - a broken sibling extension must not hide others
        log.debug("agent_provider manifest scan failed: %s", exc)
    return None


def resolve_provider(name: str | None = None, **kwargs: Any) -> AgentProvider:
    """The selected provider, constructed. Raises :class:`ProviderError` if none is usable."""
    chosen = (name if name is not None else selected_name()).strip()
    if not chosen:
        raise ProviderError(
            f"no agent provider is selected; set {SETTING} to the name of an installed provider"
        )
    factory = _registered.get(chosen) or _safe(_entry_point, chosen) or _manifest_declared(chosen)
    if factory is None:
        raise ProviderError(f"agent provider {chosen!r} is not installed (setting {SETTING})")
    try:
        provider = factory(**kwargs)
    except ProviderError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ProviderError(f"agent provider {chosen!r} failed to start: {exc}") from exc
    provider.name = chosen
    return provider


def _safe(fn: Callable[[str], Factory | None], name: str) -> Factory | None:
    try:
        return fn(name)
    except Exception as exc:  # noqa: BLE001
        log.debug("agent_provider entry point %s failed: %s", name, exc)
        return None
