"""Is there room to repair here? KEEL answers on a node.

A hosted runner is ours alone and gone afterwards; the daily caps bound it. A node or a laptop
is shared, so RIVET asks KEEL first and leaves the work for a later run when it says no.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping


def _keel() -> dict:
    from axiom.extensions.builtins.node.skills.vitals import gather

    return gather(None)


def room(environ: Mapping[str, str], keel: Callable[[], dict] = _keel, cores: int | None = None) -> str:
    """Why not, or empty when there is room."""
    if environ.get("RUNNER_ENVIRONMENT") == "github-hosted":
        return ""
    try:
        seen = keel()
    except Exception as exc:  # noqa: BLE001 - no answer is not a yes
        return f"KEEL could not be asked ({type(exc).__name__})"
    bad = [f["message"] for f in seen.get("findings") or [] if f.get("severity") in {"critical", "warning", "blind"}]
    if bad:
        return f"KEEL: {bad[0]}"
    load = seen.get("load") or ()
    cores = cores or os.cpu_count() or 1
    if load and float(load[0]) > cores:
        return f"KEEL: the load is {float(load[0]):.0f} on {cores} cores"
    return ""
