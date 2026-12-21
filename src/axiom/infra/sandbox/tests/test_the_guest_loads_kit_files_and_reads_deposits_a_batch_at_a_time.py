# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-20261207-1637 slice 2: what a kit's ``conform/`` files need from the guest side.

A kit file written before the decorators registers through ``register_all`` or
``register_deposits``; it loads unchanged. A file that cannot be imported is reported by
name and the others still load. A reading's time crosses the wire as the same instant. One
deposit can be millions of rows, so the node pulls them a batch at a time.

The child is a plain process: these rows prove the library and the wire, not confinement.
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys

import pytest

import axiom_guest
from axiom.infra.sandbox import channel as ch

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="descriptors by number")

OLD_WAY = """
from datetime import datetime, timezone

def frame(record):
    yield {"channel": "level", "ts": datetime(2026, 1, 1, tzinfo=timezone.utc), "value": 1.0}
    yield {"channel": "naive", "ts": datetime(2026, 1, 1), "value": 2.0}
    yield {"channel": "text", "ts": "2026-01-01T00:00:00+00:00", "value": 3.0}

def register_all(registry):
    registry.register("example/frame-v1", frame)
"""

DEPOSITS = """
from axiom_guest import Declined, deposit_normalizer

@deposit_normalizer("example/archive-v1")
def archive(deposit):
    if deposit.suffix == ".txt":
        raise Declined("a text file, not an archive")
    if deposit.suffix != ".csv":
        return
    index = deposit.companion(lambda d: d.name == "index.json")
    lines = deposit.path.read_text(encoding="utf-8").splitlines()
    for n, line in enumerate(lines):
        if line == "boom":
            raise ValueError(f"line {n} is not a reading")
        yield {"channel": index.name if index else "none", "ts": "t", "value": float(line)}
"""

BROKEN = "1 / 0\n"


@pytest.fixture
def guest(tmp_path):
    files = []
    for name, text in (("old_way.py", OLD_WAY), ("broken.py", BROKEN), ("deposits.py", DEPOSITS)):
        (tmp_path / name).write_text(text)
        files.append(str(tmp_path / name))
    g_in, n_out = os.pipe()
    n_in, g_out = os.pipe()
    src = str(pathlib.Path(axiom_guest.__file__).parent.parent)
    argv = ["--fd-in", str(g_in), "--fd-out", str(g_out), *files]
    proc = subprocess.Popen(  # noqa: S603 - our own interpreter and our own module
        [
            sys.executable,
            "-I",
            "-c",
            f"import sys; sys.path.insert(0, {src!r}); from axiom_guest.worker import main; "
            f"raise SystemExit(main({argv!r}))",
        ],
        pass_fds=(g_in, g_out),
        env={},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    os.close(g_in)
    os.close(g_out)
    node = ch.Channel(n_in, n_out, offered={}, max_calls=10)
    node.hello(timeout=20)
    yield node, tmp_path
    os.close(n_out)
    proc.wait(timeout=10)
    os.close(n_in)


def _deposit(folder, name, text, beside=()):
    path = folder / name
    path.write_text(text)
    return {
        "record": {"display_name": name, "content_sha256": "0" * 64},
        "path": str(path),
        "connector": "share",
        "folder": list(beside),
    }


def test_a_file_that_registers_the_first_way_loads_unchanged(guest):
    node, _ = guest
    said = node.call("guest.describe", timeout=10)
    assert said["normalizers"] == ["example/frame-v1"]
    assert said["deposits"] == ["example/archive-v1"]
    by_file = {f["file"]: f for f in said["files"]}
    assert by_file["old_way.py"]["normalizers"] == ["example/frame-v1"]
    assert by_file["deposits.py"]["deposits"] == ["example/archive-v1"]


def test_a_file_that_cannot_be_imported_is_named_and_the_rest_still_load(guest):
    node, _ = guest
    by_file = {f["file"]: f for f in node.call("guest.describe", timeout=10)["files"]}
    assert by_file["broken.py"]["error"].startswith("ZeroDivisionError")
    assert by_file["old_way.py"]["error"] is None


def test_a_readings_time_crosses_as_the_instant_the_normalizer_returned(guest):
    node, _ = guest
    got = node.call("normalize", {"ref": "example/frame-v1", "records": [{}]}, timeout=10)
    rows = got["results"][0]["rows"]
    assert rows[0]["ts"] == {"$datetime": "2026-01-01T00:00:00+00:00"}
    assert rows[1]["ts"] == {"$datetime": "2026-01-01T00:00:00"}, "no zone stays no zone"
    assert rows[2]["ts"] == "2026-01-01T00:00:00+00:00", "text stays text"


def test_a_deposit_is_read_a_batch_at_a_time_with_the_files_beside_it(guest):
    node, folder = guest
    index = _deposit(folder, "index.json", "{}")
    one = _deposit(folder, "day.csv", "1\n2\n3\n4\n5\n", beside=[index])
    stream = node.call("deposit.open", {"ref": "example/archive-v1", "deposit": one}, timeout=10)[
        "stream"
    ]
    first = node.call("deposit.next", {"stream": stream, "limit": 2}, timeout=10)
    assert [r["value"] for r in first["rows"]] == [1.0, 2.0] and first["done"] is False
    assert first["rows"][0]["channel"] == "index.json"
    rest = node.call("deposit.next", {"stream": stream, "limit": 100}, timeout=10)
    assert [r["value"] for r in rest["rows"]] == [3.0, 4.0, 5.0] and rest["done"] is True
    with pytest.raises(ch.RemoteError, match="no deposit is open"):
        node.call("deposit.next", {"stream": stream}, timeout=10)


def test_a_decline_carries_its_reason_and_returning_nothing_is_a_quiet_one(guest):
    node, folder = guest

    def read(name):
        stream = node.call(
            "deposit.open",
            {"ref": "example/archive-v1", "deposit": _deposit(folder, name, "x")},
            timeout=10,
        )["stream"]
        return node.call("deposit.next", {"stream": stream}, timeout=10)

    assert read("notes.txt") == {
        "done": True,
        "declined": "a text file, not an archive",
        "rows": [],
    }
    assert read("picture.png") == {"done": True, "rows": []}


def test_a_normalizer_that_raises_part_way_reports_the_rows_before_it_and_the_guest_goes_on(guest):
    node, folder = guest
    stream = node.call(
        "deposit.open",
        {"ref": "example/archive-v1", "deposit": _deposit(folder, "bad.csv", "1\nboom\n3\n")},
        timeout=10,
    )["stream"]
    got = node.call("deposit.next", {"stream": stream}, timeout=10)
    assert [r["value"] for r in got["rows"]] == [1.0]
    assert got["error"] == "ValueError: line 1 is not a reading" and got["done"] is True
    assert node.call("guest.describe", timeout=10)["deposits"] == ["example/archive-v1"]


def test_a_deposit_can_be_closed_before_its_last_row(guest):
    node, folder = guest
    stream = node.call(
        "deposit.open",
        {"ref": "example/archive-v1", "deposit": _deposit(folder, "long.csv", "1\n" * 50)},
        timeout=10,
    )["stream"]
    node.call("deposit.next", {"stream": stream, "limit": 5}, timeout=10)
    assert node.call("deposit.close", {"stream": stream}, timeout=10) == {"closed": True}
    assert node.call("deposit.close", {"stream": stream}, timeout=10) == {"closed": False}
