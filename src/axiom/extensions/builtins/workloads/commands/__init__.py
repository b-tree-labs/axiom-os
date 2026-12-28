# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The ``workloads`` command. ``main`` is loaded on first use, so importing the package is cheap."""

from __future__ import annotations

import importlib
from typing import Any

__all__ = ["main"]


def __getattr__(name: str) -> Any:
    if name == "main":
        module = importlib.import_module("axiom.extensions.builtins.workloads.commands.cli")
        return module.main
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
