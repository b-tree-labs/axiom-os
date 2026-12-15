# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Program reads on a bound install go to the node (prd-program R34, ADR-207, ADR-248).

An install bound to a node holds no program of its own: the node is the one writer. Its reads
follow the binding the way the data reads do (``data_platform.read_target``): the same one
serving mode, the same key, sent only to the bound node. The answer is the node's, and it says
which node it came from. When the node cannot answer, the read is refused and says why; it never
falls back to this machine's own, empty, data file and reports that as the program.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from axiom.infra.skills import SkillResult

#: What each route accepts (the node's own ``/program`` router refuses anything else with a 422).
STATUS_PARAMS = ("scope", "key", "fmt")
CHANGES_PARAMS = ("principal", "since")


def bound_target():
    """The current binding when this install is bound and holds no program, else ``None``."""
    from axiom.extensions.builtins.data_platform import read_target

    target = read_target.resolve_read_target()
    if target.where != "binding" or not target.face_url:
        return None
    return target


def forward(target, route: str, params: dict[str, Any], allowed: tuple[str, ...]) -> SkillResult:
    """GET ``route`` on the bound node with the binding's key and answer as the node did."""
    from axiom.extensions.builtins.data_platform import read_target

    query = {k: str(v) for k, v in params.items() if k in allowed and v is not None}
    url = f"{target.face_url}{route}"
    if query:
        url += "?" + urllib.parse.urlencode(query)
    headers = {"accept": "application/json"}
    key = read_target._key(target.face_url)
    if key:
        headers["authorization"] = f"Bearer {key}"
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=read_target.read_timeout()) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return _refused(target, _http_reason(exc))
    except TimeoutError:
        return _refused(target, "the node did not answer in time")
    except urllib.error.URLError as exc:
        return _refused(target, f"the node could not be reached ({exc.reason})")
    try:
        value = json.loads(raw)
    except ValueError:
        return _refused(target, "the node did not return JSON")
    if not isinstance(value, dict):
        return _refused(target, "the node did not return a result")
    value["served_by"] = {"site": target.site, "node": target.face_url, "via": "binding"}
    return SkillResult(ok=True, value=value)


def _http_reason(exc: urllib.error.HTTPError) -> str:
    if exc.code == 404:
        return "that node does not serve the program yet"
    detail = ""
    try:
        body = json.loads(exc.read().decode("utf-8"))
        detail = str(body.get("detail") or "") if isinstance(body, dict) else ""
    except (ValueError, OSError):
        pass
    return f"the node answered HTTP {exc.code}" + (f": {detail}" if detail else "")


def _refused(target, reason: str) -> SkillResult:
    return SkillResult(
        ok=False,
        errors=[
            f"this install is bound to {target.site} at {target.face_url}, and the program is read "
            f"there, so it was not answered from this machine: {reason}."
        ],
    )
