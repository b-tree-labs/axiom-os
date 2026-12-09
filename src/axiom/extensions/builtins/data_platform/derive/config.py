# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A site's configuration of a transform (ADR-20261207-1924 D4, D5, D6).

The platform ships no thresholds. A site declares them, as data, under
``<state_dir>/transforms/``, one TOML file per site and transform::

    site = "site-a"
    transform = "threshold_run"
    id = "site-a/level-thresholds"
    version = 3
    approved_by = "the site's operations lead, 2026-12-01"

    [params]
    above = 5.0

``approved_by`` is what makes its events final. Without it the configuration
is a proposal, and every event derived from it is **provisional** and shown
as such. ``id`` and ``version`` are recorded on every event, so an event says
which configuration found it.

A file that cannot be read contributes nothing and is reported by path: one
site's typo must not stop another site's transforms, and must not pass
quietly either.
"""

from __future__ import annotations

import logging
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("axi.data_platform.derive")

TRANSFORMS_DIR = "transforms"


@dataclass(frozen=True)
class SiteConfig:
    site: str
    transform: str
    id: str
    version: str
    approved_by: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    source: str = ""

    @property
    def approved(self) -> bool:
        return bool(self.approved_by.strip())


def declarations_dir(state_dir: Path | str | None) -> Path:
    from axiom.infra.paths import get_user_state_dir

    root = Path(state_dir).expanduser() if state_dir else get_user_state_dir()
    return root / TRANSFORMS_DIR


def config_from(doc: dict[str, Any], *, source: str = "") -> SiteConfig:
    for key in ("site", "transform", "id", "version"):
        if not str(doc.get(key, "")).strip():
            raise ValueError(f"{key}: required")
    params = doc.get("params") or {}
    if not isinstance(params, dict):
        raise ValueError("params: a table")
    return SiteConfig(
        site=str(doc["site"]).strip(),
        transform=str(doc["transform"]).strip(),
        id=str(doc["id"]).strip(),
        version=str(doc["version"]).strip(),
        approved_by=str(doc.get("approved_by") or ""),
        params=dict(params),
        source=source,
    )


def load_declared(
    state_dir: Path | str | None,
) -> tuple[dict[tuple[str, str], SiteConfig], dict[str, str]]:
    """Every configuration declared, by ``(site, transform)``, and the unreadable files."""
    root = declarations_dir(state_dir)
    try:
        paths = sorted(p for p in root.iterdir() if p.suffix == ".toml")
    except OSError:
        return {}, {}
    out: dict[tuple[str, str], SiteConfig] = {}
    unreadable: dict[str, str] = {}
    for path in paths:
        try:
            cfg = config_from(tomllib.loads(path.read_text(encoding="utf-8")), source=str(path))
        except (OSError, tomllib.TOMLDecodeError, ValueError) as exc:
            unreadable[str(path)] = str(exc)
            log.warning("transforms: %s refused: %s", path, exc)
            continue
        key = (cfg.site, cfg.transform)
        if key in out:
            unreadable[str(path)] = (
                f"{cfg.site}/{cfg.transform} is already declared in {out[key].source}"
            )
            continue
        out[key] = cfg
    return out, unreadable


__all__ = ["TRANSFORMS_DIR", "SiteConfig", "config_from", "declarations_dir", "load_declared"]
