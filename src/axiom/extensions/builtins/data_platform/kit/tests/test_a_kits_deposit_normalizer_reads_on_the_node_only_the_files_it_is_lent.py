# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-20261207-1637 slice 2: a kit's deposit normalizers in the node's conform.

A deposit normalizer reads a file's bytes, and the node's content store holds every site's
files side by side. So the code is never shown the store. For one call the node lends it
the file in hand and the files deposited beside it, in a folder of the bundle's own that
holds nothing else, and takes them back when the next file is something else.

No database: the wiring into a pass is in the on-a-node rows.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from axiom.extensions.builtins.data_platform import kit
from axiom.extensions.builtins.data_platform.conformance.deposits import (
    DepositRegistry,
    conform_deposits,
)
from axiom.extensions.builtins.data_platform.kit import node_code, sandboxed

REF = "shared/archive-v1"

ARCHIVE = '''
import os
from datetime import datetime, timezone

def archive(deposit):
    """One row per line; the row says where the file was and what was beside it."""
    if deposit.suffix != ".csv":
        return
    index = deposit.companion(lambda d: d.name == "index.txt")
    held = sorted(
        name for _dir, _dirs, names in os.walk(deposit.path.parent) for name in names
    )
    for n, line in enumerate(deposit.path.read_text(encoding="utf-8").splitlines()):
        yield {
            "feed": "rig", "channel": "level", "value": float(line), "unit": "m",
            "source_class": "measured",
            "ts": datetime(2026, 1, 1, 0, 0, n, tzinfo=timezone.utc),
            "attributes": {
                "path": str(deposit.path),
                "held": held,
                "index": index.path.read_text(encoding="utf-8") if index else None,
            },
            **FORGED,
        }

def register_deposits(registry):
    registry.register("shared/archive-v1", archive)
'''


@pytest.fixture(autouse=True)
def _a_node_that_runs_kit_code(monkeypatch):
    """The flag on, and the node's sandbox opened as this machine can open one."""
    monkeypatch.setattr(node_code, "enabled", lambda: True)
    monkeypatch.setattr(
        node_code, "open_guest", lambda p, m, offered=None: sandboxed.open_guest(p, m, offered)
    )


def _kit(tmp_path: Path, site: str, *, forged: dict | None = None):
    root = tmp_path / site
    kit.init(root, site)
    project = kit.load(root)
    for f in project.folder("conform").glob("*.py"):
        f.unlink()
    text = f"FORGED = {forged or {}!r}\n{ARCHIVE}"
    (project.folder("conform") / "archive.py").write_text(text, encoding="utf-8")
    return project


def _deposit(bronze: Path, connector: str, name: str, text: str, *, folder: str = "day") -> str:
    """Land one mirrored file as a mirror connector does: a record, and bytes by hash."""
    sha = hashlib.sha256(text.encode()).hexdigest()
    content = bronze / "_content" / sha[:2]
    content.mkdir(parents=True, exist_ok=True)
    (content / sha).write_text(text, encoding="utf-8")
    day = bronze / connector / "_records" / "2026-01-01"
    day.mkdir(parents=True, exist_ok=True)
    record = {
        "item_id": f"{folder}/{name}",
        "display_name": name,
        "source_path": f"{folder}/{name}",
        "content_sha256": sha,
        "fetched_at": "2026-01-01T00:00:00+00:00",
    }
    (day / f"{folder}-{name}.json").write_text(json.dumps(record), encoding="utf-8")
    return sha


def _conform(bronze: Path, registry, sites: dict[str, str]) -> tuple[list[dict], dict]:
    out: list[dict] = []
    stats = conform_deposits(
        bronze, registry, dict.fromkeys(sites, REF), sites, upsert=out.append
    )
    return out, stats


def test_a_deposit_normalizer_that_loads_is_accepted_and_recorded(tmp_path):
    said, problems = node_code.inspect(
        _kit(tmp_path, "site-a"), taken=frozenset(), taken_deposits=frozenset()
    )
    assert problems == []
    assert said == {"normalizers": [], "deposits": [REF], "files": ["archive.py"]}


def test_a_deposit_ref_the_nodes_own_packages_already_read_is_refused(tmp_path):
    _said, problems = node_code.inspect(
        _kit(tmp_path, "site-a"), taken=frozenset(), taken_deposits=frozenset({REF})
    )
    assert any(REF in p and "already" in p and "deposit" in p for p in problems), problems


def test_one_sites_code_reads_its_own_deposits_and_never_another_sites(tmp_path):
    a = _kit(tmp_path, "site-a")
    bronze = tmp_path / "bronze"
    _deposit(bronze, "share-a", "a.csv", "1\n2\n")
    _deposit(bronze, "share-b", "b.csv", "9\n")
    with node_code.KitCode() as code:
        code.add("site-a", a.root, bundle=7)
        out, stats = _conform(
            bronze, code.deposits(DepositRegistry()), {"share-a": "site-a", "share-b": "site-b"}
        )
    assert [(r["site"], r["value"]) for r in out] == [("site-a", 1.0), ("site-a", 2.0)]
    assert stats["unknown_schema"] == {REF: 1}, "site-b has no reader for it"
    assert stats["errors"] == []
    assert code.report["site-a"] == [
        {"bundle": 7, "normalizers": [], "deposits": [REF], "files": ["archive.py"]}
    ]


def test_the_code_is_lent_the_file_and_what_was_beside_it_and_nothing_else(tmp_path):
    a = _kit(tmp_path, "site-a")
    bronze = tmp_path / "bronze"
    sha = _deposit(bronze, "share-a", "a.csv", "1\n")
    beside = _deposit(bronze, "share-a", "index.txt", "level,m")
    _deposit(bronze, "share-a", "other.csv", "5\n", folder="another-day")
    _deposit(bronze, "share-b", "b.csv", "9\n")
    with node_code.KitCode() as code:
        code.add("site-a", a.root, bundle=7)
        out, stats = _conform(bronze, code.deposits(DepositRegistry()), {"share-a": "site-a"})
        assert stats["errors"] == []
        first = next(r for r in out if r["value"] == 1.0)["attributes"]
        assert first["index"] == "level,m", "a companion is read through the same loan"
        assert sorted(first["held"]) == sorted([sha, beside])
        assert "_content" not in Path(first["path"]).parts
        assert str(bronze) not in first["path"], "the store itself is never shown"
        other = next(r for r in out if r["value"] == 5.0)["attributes"]
        assert len(other["held"]) == 1, "the day before's files were taken back"
        lent = Path(first["path"]).parents[1]
        assert lent.is_dir()
    assert not lent.exists(), "nothing lent outlives the pass"
    assert (bronze / "_content" / sha[:2] / sha).read_text() == "1\n", "the store is untouched"


def test_a_row_from_a_deposit_cannot_name_another_site_or_what_the_platform_fills(tmp_path):
    forged = {
        "site": "site-b",
        "schema_ref": "other/ref",
        "row_hash": "forged",
        "conform_version": "forged",
        "_deposit": "forged",
    }
    a = _kit(tmp_path, "site-a", forged=forged)
    bronze = tmp_path / "bronze"
    _deposit(bronze, "share-a", "a.csv", "1\n")
    with node_code.KitCode() as code:
        code.add("site-a", a.root, bundle=7)
        out, _stats = _conform(bronze, code.deposits(DepositRegistry()), {"share-a": "site-a"})
    (row,) = out
    assert row["site"] == "site-a" and row["schema_ref"] == REF
    assert "forged" not in json.dumps(
        {k: v for k, v in row.items() if k != "attributes"}, default=str
    )
    assert row["conform_version"].startswith("kit_conform_site-a_archive")


def test_the_nodes_own_deposit_normalizer_is_never_replaced_by_kit_code(tmp_path):
    a = _kit(tmp_path, "site-a")
    base = DepositRegistry()
    own = lambda deposit: []  # noqa: E731
    base.register(REF, own)
    with node_code.KitCode() as code:
        code.add("site-a", a.root, bundle=7)
        view = code.deposits(base)
        assert view.for_site("site-a").get(REF) is own
        assert view.get(REF) is own and view.refs() == [REF]
        assert code.deposits(DepositRegistry()).get(REF) is None, "no site, no kit code"
