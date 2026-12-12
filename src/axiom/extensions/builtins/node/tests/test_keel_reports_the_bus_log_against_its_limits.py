# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``node.bus_log`` and ``axi node bus-log``: the bus log's limits, where each came from, its use.

The owner asked for proof that the node's bus log cannot run the disk out (2026-12-09): a read-only
report of the effective limits and their sources, the current use, the files, the oldest event
kept and whether the low-disk guard is engaged, and the same in the node's health report.
"""

from __future__ import annotations

import json
import logging
from collections import namedtuple

import pytest

from axiom.infra.bus import Event, durable_log, log_files, log_limits

Usage = namedtuple("Usage", "total used free")
GiB = 1024**3


@pytest.fixture
def node(tmp_path, monkeypatch):
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path))
    for name in ("AXIOM_BUS_LOG", "AXIOM_BUS_LOG_MAX_BYTES", "AXIOM_BUS_LOG_FILE_BYTES",
                 "AXIOM_BUS_LOG_RETENTION_DAYS", "AXIOM_BUS_LOG_MIN_FREE_BYTES",
                 "AXIOM_ENVIRONMENT", "ENVIRONMENT"):  # fmt: skip
        monkeypatch.delenv(name, raising=False)
    disk = {"free": 40 * GiB}

    def usage(path):
        return Usage(100 * GiB, 100 * GiB - disk["free"], disk["free"])

    monkeypatch.setattr(log_limits, "disk_usage", usage)
    monkeypatch.setattr(log_files, "disk_usage", usage)
    monkeypatch.setattr(log_limits, "_settings", lambda: {})
    t = durable_log.DailyLogTransport(tmp_path / "bus")
    for n in range(20):
        t.accept(Event(subject="schedule.job.tick", payload={"n": n},
                       timestamp=f"2026-12-09T01:00:{n:02d}+00:00"))  # fmt: skip
    t.close()
    return {"dir": tmp_path, "disk": disk}


def _ctx(state_dir):
    from axiom.extensions.builtins.node.skills import bind_default
    from axiom.infra.skills import SkillContext

    return SkillContext(registry=bind_default(), state_dir=state_dir,
                        logger=logging.getLogger("test.bus_log"))  # fmt: skip


def test_the_skill_reports_limits_sources_usage_files_and_guard(node):
    from axiom.infra.skill_dispatch import CLI_SURFACE, invoke_capability

    ctx = _ctx(node["dir"])
    result = invoke_capability(ctx.registry, "node.bus_log", {}, ctx, surface=CLI_SURFACE)
    assert result.ok, result.errors
    v = result.value
    assert v["limits"]["max_bytes"]["value"] == GiB  # 1% of a 100 GiB filesystem
    assert v["limits"]["max_bytes"]["source"].startswith("derived")
    assert v["limits"]["retention_days"]["value"] == 3
    assert v["usage"]["files"] == 1 and v["usage"]["total_bytes"] > 0
    assert v["oldest_event"] == "2026-12-09T01:00:00+00:00"
    assert v["guard"]["engaged"] is False
    from axiom.extensions.builtins.node.skills import SPECS

    spec = {s.name: s for s in SPECS}["node.bus_log"]
    assert spec.side_effects is False and spec.risk == "read"
    assert not ctx.registry.is_mutating("node.bus_log")


def test_the_cli_verb_is_a_thin_wrapper_over_the_skill(node, capsys):
    from axiom.extensions.builtins.node.commands import cli

    assert cli.skill_for("bus-log") == "node.bus_log"
    assert cli.main(["--json", "bus-log"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["usage"]["files"] == 1
    assert cli.main(["bus-log"]) == 0
    text = capsys.readouterr().out
    assert "max_bytes" in text and "derived" in text and "guard" in text


def test_the_health_report_shows_the_bus_log_and_warns_when_the_guard_engages(node):
    from axiom.cli.doctor import CheckStatus, check_bus_log, default_checks

    assert "Bus log within its disk limits" in [c.name for c in default_checks()]
    ok = check_bus_log()
    assert ok.status is CheckStatus.OK
    assert "of" in ok.summary and ok.detail["usage"]["files"] == 1
    node["disk"]["free"] = 1
    low = check_bus_log()
    assert low.status is CheckStatus.WARNING
    assert "guard" in low.summary and low.fix_hint
