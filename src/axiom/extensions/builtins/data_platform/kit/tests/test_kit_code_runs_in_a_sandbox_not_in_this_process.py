# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-20261207-1637 slice 2: a kit's ``conform/`` files run in a sandbox.

``kit-try`` and ``kit-check`` used to import them into the calling process, where they
could read whatever the caller could. They now run in a session of the one sandbox
primitive, so an author sees on their own machine the limits the node will apply. What the
callers see is unchanged: the same registries, the same rows, the same error text.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from axiom.extensions.builtins.data_platform import kit
from axiom.extensions.builtins.data_platform.conformance.deposits import (
    Deposit,
    DepositDeclined,
)
from axiom.extensions.builtins.data_platform.kit import sandboxed
from axiom.extensions.builtins.data_platform.kit.check import normalizer_findings
from axiom.extensions.builtins.data_platform.kit.project import KitError
from axiom.extensions.builtins.data_platform.kit.sandboxed import open_normalizers
from axiom.infra.sandbox import Refusal, SandboxRefused, runtimes

_REAL = any(r.unavailable() is None for r in runtimes.known_runtimes())
_REQUIRED = os.environ.get("AXIOM_SANDBOX_REQUIRE_RUNTIME") == "1"
confined = pytest.mark.skipif(
    not _REAL and not _REQUIRED, reason="no sandbox runtime on this machine"
)

SPY = """
import os
import sys
from datetime import datetime, timezone

SCHEMA_REF = "example/spy-v1"

def spy(record):
    sys.modules["kit_code_was_here"] = sys
    if record.get("raise"):
        raise ValueError("this frame has no time")
    yield {"channel": "pid", "ts": datetime(2026, 1, 1, tzinfo=timezone.utc),
           "value": float(os.getpid())}
    yield {"channel": "naive", "ts": datetime(2026, 1, 1), "value": 0.0}

def register_all(registry):
    registry.register(SCHEMA_REF, spy)
"""

ARCHIVE = """
from axiom_guest import Declined, deposit_normalizer

@deposit_normalizer("example/archive-v1")
def archive(deposit):
    if deposit.suffix == ".txt":
        raise Declined("a text file, not an archive")
    for line in deposit.path.read_text(encoding="utf-8").splitlines():
        yield {"channel": "level", "ts": "2026-01-01T00:00:00+00:00", "value": float(line)}
"""

READS_OUTSIDE = """
from pathlib import Path

def nosy(record):
    data = Path(__file__).resolve().parent.parent
    if record["read"] == "samples":
        found = len(list((data / "samples" / "bronze").iterdir()))
    else:
        found = len((data / "kit.toml").read_text())
    yield {"channel": record["read"], "ts": "t", "value": float(found)}

def register_all(registry):
    registry.register("example/nosy-v1", nosy)
"""


@pytest.fixture
def project(tmp_path: Path):
    kit.init(tmp_path, "rig-site")
    return kit.load(tmp_path)


def _add(project, name: str, text: str) -> None:
    (project.root / "conform" / name).write_text(text, encoding="utf-8")


def test_a_normalizer_runs_in_another_process_and_leaves_nothing_in_this_one(project):
    _add(project, "spy.py", SPY)
    with open_normalizers(project) as (registry, _deposits, loaded):
        assert "spy.py" in loaded and "example/spy-v1" in registry.refs()
        rows = list(registry.get("example/spy-v1")({}))
    assert rows[0]["value"] != float(os.getpid())
    assert "kit_code_was_here" not in sys.modules
    assert not [m for m in sys.modules if m.startswith("kit_conform_")]


def test_a_readings_time_comes_back_as_the_instant_the_normalizer_returned(project):
    _add(project, "spy.py", SPY)
    with open_normalizers(project) as (registry, _deposits, _loaded):
        rows = list(registry.get("example/spy-v1")({}))
    assert rows[0]["ts"] == datetime(2026, 1, 1, tzinfo=UTC)
    assert rows[1]["ts"] == datetime(2026, 1, 1) and rows[1]["ts"].tzinfo is None


def test_what_kit_code_raises_is_reported_under_the_name_it_raised(project):
    _add(project, "spy.py", SPY)
    with open_normalizers(project) as (registry, _deposits, _loaded):
        with pytest.raises(Exception, match="this frame has no time") as caught:
            list(registry.get("example/spy-v1")({"raise": True}))
        assert type(caught.value).__name__ == "ValueError"
        assert list(registry.get("example/spy-v1")({})), "one bad record does not end the session"


def test_the_check_reads_the_same_as_before(project):
    blocking, _notes = normalizer_findings(project)
    assert blocking == []
    bronze = next((project.root / "samples" / "bronze").rglob("*.jsonl"))
    first = json.loads(bronze.read_text(encoding="utf-8").splitlines()[0])
    first["row"].pop("ts")
    bronze.write_text(json.dumps(first) + "\n", encoding="utf-8")
    blocking, _notes = normalizer_findings(project)
    assert any("the normalizer raised KeyError: 'ts'" in b for b in blocking), blocking


def test_a_file_that_cannot_be_imported_is_refused_by_name(project):
    _add(project, "broken.py", "1 / 0\n")
    with pytest.raises(KitError, match=r"broken\.py: importing it failed: ZeroDivisionError"):
        with open_normalizers(project):
            pass


def test_a_file_that_registers_nothing_is_refused_by_name(project):
    _add(project, "idle.py", "X = 1\n")
    with pytest.raises(KitError, match=r"idle\.py: .*register"):
        with open_normalizers(project):
            pass


def _deposit(folder: Path, name: str, text: str) -> Deposit:
    path = folder / name
    path.write_text(text, encoding="utf-8")
    return Deposit(
        record={"display_name": name, "content_sha256": "0" * 64}, path=path, connector="share"
    )


def test_a_deposit_streams_in_batches_and_stops_when_the_caller_stops(project, monkeypatch):
    _add(project, "archive.py", ARCHIVE)
    monkeypatch.setattr(sandboxed, "DEPOSIT_BATCH", 3)
    bronze = project.root / "samples" / "bronze"
    with open_normalizers(project) as (_registry, deposits, _loaded):
        read = deposits.get("example/archive-v1")
        whole = _deposit(bronze, "day.csv", "".join(f"{n}\n" for n in range(10)))
        assert [r["value"] for r in read(whole)] == [float(n) for n in range(10)]
        some = read(whole)
        assert next(some)["value"] == 0.0
        some.close()
        assert [r["value"] for r in read(whole)][:2] == [0.0, 1.0], "the session is still good"


def test_a_decline_in_kit_code_is_the_decline_conform_already_knows(project):
    _add(project, "archive.py", ARCHIVE)
    bronze = project.root / "samples" / "bronze"
    with open_normalizers(project) as (_registry, deposits, _loaded):
        with pytest.raises(DepositDeclined) as declined:
            list(deposits.get("example/archive-v1")(_deposit(bronze, "notes.txt", "x")))
    assert declined.value.reason == "a text file, not an archive"


def test_a_normalizer_used_after_its_sandbox_closed_says_so(project):
    with open_normalizers(project) as (registry, _deposits, _loaded):
        fn = registry.get(registry.refs()[0])
    with pytest.raises(KitError, match="closed"):
        list(fn({"row": {}}))


def test_a_machine_with_no_sandbox_is_told_what_to_install(project, monkeypatch):
    def none(policy, modules, offered=None):
        raise SandboxRefused(
            [
                Refusal(
                    "sandbox.no_runtime",
                    "this machine has no sandbox runtime",
                    "install bubblewrap",
                )
            ]
        )

    monkeypatch.setattr(sandboxed, "open_guest", none)
    with pytest.raises(KitError, match="no sandbox runtime.*install bubblewrap"):
        with open_normalizers(project):
            pass


@confined
def test_kit_code_reads_its_samples_and_nothing_else_of_the_kit(project):
    _add(project, "nosy.py", READS_OUTSIDE)
    with open_normalizers(project) as (registry, _deposits, _loaded):
        nosy = registry.get("example/nosy-v1")
        assert nosy({"read": "samples"})[0]["value"] >= 1.0
        with pytest.raises(Exception, match="kit.toml") as caught:
            nosy({"read": "manifest"})
    assert type(caught.value).__name__ in {"PermissionError", "FileNotFoundError"}
