# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``data.history_plan`` — what the history policy would do with one channel's samples.

A dry run. It reads a policy document and a file of samples, prints what would be
archived, which rollup tiers would be built (with their declared error bounds and
provenance), and which windows would stay at full resolution. It writes nothing and
touches no database. ``validate`` also runs the synthetic-transient harness against the
policy.

The samples file is JSON: ``{"channel": "sensor_a", "unit": "V", "native_interval_s": 1,
"samples": [[t_seconds, value], ...]}``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from axiom.infra.skills import SkillContext, SkillResult

from ..history.events import ChannelMeta
from ..history.planner import plan_retention
from ..history.policy import PolicyError, load_policy
from ..history.validation import validate_policy_on_shapes

MAX_SAMPLES_BYTES = 200 * 1024 * 1024


def run(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    policy_path, samples_path = params.get("policy"), params.get("samples")
    if not policy_path or not samples_path:
        return SkillResult(ok=False, errors=["history-plan needs --policy FILE and --samples FILE"])
    try:
        policy = load_policy(policy_path)
    except PolicyError as exc:
        return SkillResult(ok=False, errors=exc.problems)
    sp = Path(samples_path)
    try:
        if sp.stat().st_size > MAX_SAMPLES_BYTES:
            return SkillResult(ok=False, errors=[f"{sp} is larger than {MAX_SAMPLES_BYTES >> 20} MB"])
        doc = json.loads(sp.read_text(encoding="utf-8"))
        samples = [(float(t), float(v)) for t, v in doc["samples"]]
        name = params.get("channel") or doc["channel"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return SkillResult(ok=False, errors=[f"cannot read samples from {sp}: {type(exc).__name__}: {exc}"])
    samples.sort(key=lambda s: s[0])
    meta = ChannelMeta(str(name), doc.get("unit"), doc.get("native_interval_s"))
    try:
        plan = plan_retention(samples, meta, policy)
    except LookupError as exc:
        return SkillResult(ok=False, errors=[str(exc)])
    value: dict[str, Any] = {"plan": plan.to_dict(), "text": plan.render_text()}
    if params.get("validate"):
        rep = validate_policy_on_shapes(policy, channel=str(name))
        value["validation"] = {"ok": rep.ok, "text": rep.render_text()}
        value["text"] += "\n\n" + rep.render_text()
    return SkillResult(ok=True, value=value)
