# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""ADR-20261207-1637 slice 2, on a real Postgres: a bundle with a normalizer through the node.

Submitted with its code, checked (the code is loaded in a sandbox and what it registers is
recorded for the reviewer), approved, and then read by conform for its own site. A bundle
that is only checked is not run: approval is what puts code in a pass.

Needs Docker (or AXIOM_KIT_DSN); marked ``integration``.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil

import pytest

from axiom.extensions.builtins.data_platform import kit
from axiom.extensions.builtins.data_platform.conformance import NormalizerRegistry, conform_rows
from axiom.extensions.builtins.data_platform.kit import host, node_code, sandboxed
from axiom.extensions.builtins.data_platform.kit.bundle import pack
from axiom.extensions.builtins.data_platform.kit.medallion import connect, dsn

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (shutil.which("docker") or os.environ.get("AXIOM_KIT_DSN")),
        reason="needs Docker or AXIOM_KIT_DSN",
    ),
]

OP = "@operator:home"


@pytest.fixture(scope="module")
def d(tmp_path_factory):
    repo = tmp_path_factory.mktemp("code-node")
    kit.init(repo, "code-node")
    p = kit.load(repo)
    kit.up(p)
    kit.try_kit(p)
    out = dsn(p)
    host.setup(out)
    yield out
    kit.down(p)


@pytest.fixture(autouse=True)
def _a_node_that_runs_kit_code(monkeypatch):
    monkeypatch.setattr(node_code, "enabled", lambda: True)
    monkeypatch.setattr(
        node_code, "open_guest", lambda p, m, offered=None: sandboxed.open_guest(p, m, offered)
    )


def test_a_bundle_with_a_normalizer_is_checked_approved_and_read_for_its_site(d, tmp_path):
    root = tmp_path / "site"
    kit.init(root, "code-node")
    project = kit.load(root)
    sent = host.submit(
        d,
        pack(project, include_code=True).data,
        caller_site=None,
        principal="@a:contrib",
        home=True,
    )
    assert sent["state"] == "checked", sent["problems"]
    (listed,) = [b for b in host.review(d, state="checked") if b["id"] == sent["id"]]
    assert listed["manifest"]["code"]["normalizers"] == ["example/rig-frame-v1"]

    with connect(d) as conn, conn.cursor() as cur:
        assert node_code.applied(cur) == [], "a checked bundle's code is not run"

    host.approve(d, sent["id"], approver=OP)

    bronze = tmp_path / "bronze"
    day = bronze / "rig-a" / "_rows" / "2026-01-01"
    day.mkdir(parents=True)
    record = {
        "schema_ref": "example/rig-frame-v1",
        "row_hash": "h1",
        "row": {"ts": "2026-01-01T00:00:00+00:00", "t_in": 20.0},
    }
    (day / "a.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    out: list[dict] = []
    with connect(d) as conn, conn.cursor() as cur:
        with node_code.for_conform(cur, NormalizerRegistry()) as (registry, report):
            stats = conform_rows(
                bronze, registry, {"rig-a": "code-node", "rig-b": "other"}, upsert=out.append
            )
    assert [(r["site"], r["channel"], r["value"]) for r in out] == [
        ("code-node", "temperature.inlet", 20.0)
    ]
    assert stats["unknown_schema"] == {}
    assert report["sites"]["code-node"][0]["normalizers"] == ["example/rig-frame-v1"]


ARCHIVE = """
from datetime import datetime, timezone

def archive(deposit):
    for n, line in enumerate(deposit.path.read_text(encoding="utf-8").splitlines()):
        yield {"feed": "rig", "channel": "level", "value": float(line), "unit": "m",
               "source_class": "measured",
               "ts": datetime(2026, 1, 1, 0, 0, n, tzinfo=timezone.utc)}

def register_deposits(registry):
    registry.register("code-node-files/archive-v1", archive)
"""


def test_a_bundle_with_a_deposit_normalizer_reads_its_sites_files_in_a_pass(d, tmp_path):
    from axiom.extensions.builtins.data_platform.conformance.deposits import (
        DepositRegistry,
        conform_deposits,
    )

    ref = "code-node-files/archive-v1"
    root = tmp_path / "site"
    kit.init(root, "code-node")
    project = kit.load(root)
    (project.folder("conform") / "archive.py").write_text(ARCHIVE, encoding="utf-8")
    sent = host.submit(
        d,
        pack(project, include_code=True).data,
        caller_site=None,
        principal="@a:contrib",
        home=True,
    )
    assert sent["state"] == "checked", sent["problems"]
    (listed,) = [b for b in host.review(d, state="checked") if b["id"] == sent["id"]]
    assert listed["manifest"]["code"]["deposits"] == [ref], "the reviewer approves named refs"
    host.approve(d, sent["id"], approver=OP)

    bronze = tmp_path / "bronze"
    for connector, text in (("share-a", "1\n2\n"), ("share-b", "9\n")):
        sha = hashlib.sha256(text.encode()).hexdigest()
        (bronze / "_content" / sha[:2]).mkdir(parents=True, exist_ok=True)
        (bronze / "_content" / sha[:2] / sha).write_text(text, encoding="utf-8")
        day = bronze / connector / "_records" / "2026-01-01"
        day.mkdir(parents=True)
        record = {
            "item_id": "day.csv",
            "display_name": "day.csv",
            "source_path": "day/day.csv",
            "content_sha256": sha,
            "fetched_at": "2026-01-01T00:00:00+00:00",
        }
        (day / "day.json").write_text(json.dumps(record), encoding="utf-8")
    out: list[dict] = []
    sites = {"share-a": "code-node", "share-b": "other"}
    with connect(d) as conn, conn.cursor() as cur:
        with node_code.for_conform(cur, NormalizerRegistry()) as (registry, report):
            stats = conform_deposits(
                bronze,
                registry.deposits(DepositRegistry()),
                dict.fromkeys(sites, ref),
                sites,
                upsert=out.append,
            )
    assert stats["errors"] == []
    assert [(r["site"], r["value"]) for r in out] == [("code-node", 1.0), ("code-node", 2.0)]
    assert stats["unknown_schema"] == {ref: 1}, "the other site has no reader for it"
    assert ref in [r for b in report["sites"]["code-node"] for r in b.get("deposits", ())]
