# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-20261207-1637 slice 2: a kit's normalizers in the node's conform, behind ``kit_code``.

The node refused every bundle that carried code (ADR-203 decision 6). With the flag on and
a runtime that passed the probe, it accepts one after loading it in a sandbox, and conform
runs its normalizers in a sandbox too. Three things must hold on a node that serves several
sites: the code of one site never reads another site's records, it never replaces a
normalizer the node's own packages supply, and a row it returns cannot name another site.

No database: the registry query and the wiring into a pass are in the on-a-node rows.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from axiom.extensions.builtins.data_platform import kit
from axiom.extensions.builtins.data_platform.conformance import NormalizerRegistry, conform_rows
from axiom.extensions.builtins.data_platform.kit import host, node_code, sandboxed

FRAME = """
def frame(record):
    row = record["row"]
    yield {"feed": "rig", "channel": "level", "ts": row["ts"], "value": float(row["v"]),
           "unit": "m", "source_class": "measured", **row.get("extra", {})}

def register_all(registry):
    registry.register("{ref}", frame)
"""

@pytest.fixture(autouse=True)
def _a_node_that_runs_kit_code(monkeypatch):
    """The flag on, and the node's sandbox opened as this machine can open one.

    A node accepts only a production-grade runtime; a laptop's is development grade. The
    per-system lane has the real grade and the rows that prove it.
    """
    monkeypatch.setattr(node_code, "enabled", lambda: True)
    monkeypatch.setattr(node_code, "open_guest", lambda p, m, offered=None: sandboxed.open_guest(p, m, offered))


def _kit(tmp_path: Path, site: str, files: dict[str, str]):
    root = tmp_path / site
    kit.init(root, site)
    project = kit.load(root)
    for f in project.folder("conform").glob("*.py"):
        f.unlink()
    for name, text in files.items():
        (project.folder("conform") / name).write_text(text, encoding="utf-8")
    return project


def _bronze(root: Path, records: dict[str, list[dict]]) -> Path:
    for connector, rows in records.items():
        day = root / connector / "_rows" / "2026-01-01"
        day.mkdir(parents=True)
        (day / "a.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return root


def _record(ref: str, v: float, **extra) -> dict:
    row = {"ts": "2026-01-01T00:00:00+00:00", "v": v}
    if extra:
        row["extra"] = extra
    return {"schema_ref": ref, "row_hash": f"h{v}", "row": row}


def test_with_the_flag_off_a_bundle_with_code_is_refused_and_told_why(tmp_path, monkeypatch):
    monkeypatch.setattr(node_code, "enabled", lambda: False)
    project = _kit(tmp_path, "site-a", {"frame.py": FRAME.replace("{ref}", "site-a/frame-v1")})
    problems = host.static_problems(project, bundle_has_code=True)
    assert any("kit_code" in p and "off" in p for p in problems), problems


def test_with_the_flag_on_code_that_loads_is_accepted_and_what_it_registers_is_recorded(tmp_path):
    project = _kit(tmp_path, "site-a", {"frame.py": FRAME.replace("{ref}", "site-a/frame-v1")})
    said, problems = node_code.inspect(project)
    assert problems == []
    assert said == {"normalizers": ["site-a/frame-v1"], "files": ["frame.py"]}
    assert not [p for p in host.static_problems(project, bundle_has_code=True) if "code" in p]


def test_code_that_does_not_load_is_refused_naming_the_file(tmp_path):
    project = _kit(tmp_path, "site-a", {"broken.py": "1 / 0\n"})
    _said, problems = node_code.inspect(project)
    assert any("broken.py" in p and "ZeroDivisionError" in p for p in problems), problems


def test_a_ref_the_nodes_own_packages_already_read_is_refused(tmp_path):
    project = _kit(tmp_path, "site-a", {"frame.py": FRAME.replace("{ref}", "vendor/frame-v1")})
    _said, problems = node_code.inspect(project, taken=frozenset({"vendor/frame-v1"}))
    assert any("vendor/frame-v1" in p and "already" in p for p in problems), problems


def test_a_machine_whose_sandbox_cannot_start_refuses_the_bundle(tmp_path, monkeypatch):
    from axiom.infra.sandbox import Refusal, SandboxRefused

    def none(policy, modules, offered=None):
        raise SandboxRefused([Refusal("sandbox.no_runtime", "no runtime passed", "install one")])

    monkeypatch.setattr(node_code, "open_guest", none)
    project = _kit(tmp_path, "site-a", {"frame.py": FRAME.replace("{ref}", "site-a/frame-v1")})
    _said, problems = node_code.inspect(project)
    assert any("no runtime passed" in p for p in problems), problems


def test_one_sites_code_reads_its_own_records_and_never_another_sites(tmp_path):
    a = _kit(tmp_path, "site-a", {"frame.py": FRAME.replace("{ref}", "shared/frame-v1")})
    bronze = _bronze(
        tmp_path / "bronze",
        {"rig-a": [_record("shared/frame-v1", 1.0)], "rig-b": [_record("shared/frame-v1", 2.0)]},
    )
    out: list[dict] = []
    with node_code.KitCode(NormalizerRegistry()) as code:
        code.add("site-a", a.root, bundle=7)
        stats = conform_rows(
            bronze, code, {"rig-a": "site-a", "rig-b": "site-b"}, upsert=out.append
        )
    assert [(r["site"], r["value"]) for r in out] == [("site-a", 1.0)]
    assert stats["unknown_schema"] == {"shared/frame-v1": 1}, "site-b has no reader for it"
    assert code.report["site-a"] == [
        {"bundle": 7, "normalizers": ["shared/frame-v1"], "files": ["frame.py"]}
    ]


def test_the_nodes_own_normalizer_is_never_replaced_by_kit_code(tmp_path):
    a = _kit(tmp_path, "site-a", {"frame.py": FRAME.replace("{ref}", "vendor/frame-v1")})
    base = NormalizerRegistry()
    own = lambda record: [{"feed": "own", "channel": "c", "ts": "t", "value": 0.0}]  # noqa: E731
    base.register("vendor/frame-v1", own)
    with node_code.KitCode(base) as code:
        code.add("site-a", a.root, bundle=7)
        assert code.for_site("site-a").get("vendor/frame-v1") is own
    assert code.report["site-a"][0]["shadowed"] == ["vendor/frame-v1"]


def test_a_row_from_kit_code_cannot_name_another_site_or_what_the_platform_fills(tmp_path):
    a = _kit(tmp_path, "site-a", {"frame.py": FRAME.replace("{ref}", "site-a/frame-v1")})
    bronze = _bronze(
        tmp_path / "bronze",
        {
            "rig-a": [
                _record(
                    "site-a/frame-v1",
                    1.0,
                    site="site-b",
                    schema_ref="other/ref",
                    row_hash="forged",
                    conform_version="forged",
                    _deposit="forged",
                )
            ]
        },
    )
    out: list[dict] = []
    with node_code.KitCode(NormalizerRegistry()) as code:
        code.add("site-a", a.root, bundle=7)
        conform_rows(bronze, code, {"rig-a": "site-a"}, upsert=out.append)
    (row,) = out
    assert row["site"] == "site-a" and row["schema_ref"] == "site-a/frame-v1"
    assert row["row_hash"] == "h1.0" and "forged" not in json.dumps(row, default=str)
    assert row["conform_version"].startswith("kit_conform_site-a_frame")


def test_a_site_whose_code_will_not_start_is_reported_and_the_others_still_run(tmp_path):
    a = _kit(tmp_path, "site-a", {"broken.py": "1 / 0\n"})
    b = _kit(tmp_path, "site-b", {"frame.py": FRAME.replace("{ref}", "site-b/frame-v1")})
    with node_code.KitCode(NormalizerRegistry()) as code:
        code.add("site-a", a.root, bundle=1)
        code.add("site-b", b.root, bundle=2)
        assert code.for_site("site-a").get("site-b/frame-v1") is None
        assert code.for_site("site-b").get("site-b/frame-v1") is not None
    assert "ZeroDivisionError" in code.report["site-a"][0]["error"]


def test_code_that_looks_without_a_site_sees_only_the_nodes_own_normalizers(tmp_path):
    a = _kit(tmp_path, "site-a", {"frame.py": FRAME.replace("{ref}", "site-a/frame-v1")})
    with node_code.KitCode(NormalizerRegistry()) as code:
        code.add("site-a", a.root, bundle=7)
        assert code.get("site-a/frame-v1") is None and code.refs() == []
