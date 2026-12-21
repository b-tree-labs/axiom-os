# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-20261207-1637 D7: ``axiom_guest`` is the whole guest side, and it needs nothing else.

The child here is a plain process, so these rows prove the library and the wire, not
confinement: the runtimes and the probe prove that.
"""

from __future__ import annotations

import ast
import os
import pathlib
import subprocess
import sys
import textwrap

import pytest

import axiom_guest
from axiom.infra.sandbox import channel as ch

KIT = """
import os
from datetime import timedelta
from axiom_guest import DerivedEvent, NotNow, normalizer, transform

@normalizer("example/frame-v1")
def rows(record):
    print("a print in guest code does not reach the channel")
    if record.get("bad"):
        raise ValueError("no value")
    return [{"channel": "level", "ts": record["ts"], "value": record["v"] * 2}]

@transform("high_runs", version="1", roles=("level",))
def derive(reader, start, end, state, params):
    got = reader.readings(reader.channels("level"), start, end)
    over = [t for t, v in zip(got["ts"], got["value"]) if v > params["over"]]
    if not over:
        return [], state
    ev = DerivedEvent(start=over[0], end=over[-1] + timedelta(seconds=1), kind="high",
                      channels=("level",), attributes={"n": len(over)})
    return [ev], {"seen": state.get("seen", 0) + len(over)}

@transform("waits", version="1")
def waits(reader, start, end, state, params):
    raise NotNow("the log for the day is not in yet")

@transform("env", version="1")
def env(reader, start, end, state, params):
    return [], {"keys": sorted(os.environ)}
"""


#: This file hands the child descriptors by number, which Windows cannot do. The same
#: behaviour is proven there by the end-to-end rows, which go through the Windows runtime.
_BY_DESCRIPTOR = pytest.mark.skipif(sys.platform == "win32", reason="descriptors by number")


@pytest.fixture
def guest(tmp_path):
    if sys.platform == "win32":
        pytest.skip("descriptors by number")
    kit = tmp_path / "kit.py"
    kit.write_text(textwrap.dedent(KIT))
    g_in, n_out = os.pipe()
    n_in, g_out = os.pipe()
    src = str(pathlib.Path(axiom_guest.__file__).parent.parent)
    proc = subprocess.Popen(  # noqa: S603 - our own interpreter and our own module
        [
            sys.executable,
            "-I",
            "-c",
            f"import sys; sys.path.insert(0, {src!r}); from axiom_guest.worker import main; "
            f"raise SystemExit(main(['--fd-in', '{g_in}', '--fd-out', '{g_out}', {str(kit)!r}]))",
        ],
        pass_fds=(g_in, g_out),
        env={},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    os.close(g_in)
    os.close(g_out)
    served = {
        "reader.roles": lambda: {"level": ["tank.level"]},
        "reader.readings": lambda channels, start, end: {
            "ts": [
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:01+00:00",
                "2026-01-01T00:00:02+00:00",
            ],
            "channel": channels * 3,
            "value": [1.0, 9.0, 9.5],
        },
    }
    node = ch.Channel(n_in, n_out, offered=served, max_calls=10)
    node.hello(timeout=20)
    yield node, proc
    os.close(n_out)
    proc.wait(timeout=10)
    os.close(n_in)


def test_the_guest_says_what_it_registered(guest):
    node, _ = guest
    assert node.call("guest.describe", timeout=10) == {
        "normalizers": ["example/frame-v1"],
        "deposits": [],
        "files": [
            {
                "file": "kit.py",
                "normalizers": ["example/frame-v1"],
                "deposits": [],
                "transforms": ["env", "high_runs", "waits"],
                "functions": {
                    "example/frame-v1": {
                        "name": "rows",
                        "conform_version": None,
                        "module_version": None,
                    }
                },
                "error": None,
            }
        ],
        "transforms": [
            {"name": "env", "version": "1", "roles": [], "family": "", "chunk_seconds": None},
            {
                "name": "high_runs",
                "version": "1",
                "roles": ["level"],
                "family": "",
                "chunk_seconds": None,
            },
            {"name": "waits", "version": "1", "roles": [], "family": "", "chunk_seconds": None},
        ],
    }


def test_records_travel_in_a_batch_and_one_bad_record_does_not_sink_it(guest):
    node, proc = guest
    got = node.call(
        "normalize",
        {
            "ref": "example/frame-v1",
            "records": [{"ts": "t0", "v": 2}, {"bad": True}, {"ts": "t1", "v": 3}],
        },
        timeout=10,
    )
    assert got["results"][0] == {"rows": [{"channel": "level", "ts": "t0", "value": 4}]}
    assert got["results"][1] == {"error": "ValueError: no value"}
    assert got["results"][2]["rows"][0]["value"] == 6


def test_a_transform_reads_through_the_node_and_returns_events_and_state(guest):
    node, _ = guest
    got = node.call(
        "derive",
        {
            "name": "high_runs",
            "start": "2026-01-01T00:00:00+00:00",
            "end": "2026-01-02T00:00:00+00:00",
            "state": {"seen": 1},
            "params": {"over": 5},
        },
        timeout=10,
    )
    assert got["state"] == {"seen": 3}
    (ev,) = got["events"]
    assert ev["kind"] == "high" and ev["attributes"] == {"n": 2}
    assert ev["start"] == "2026-01-01T00:00:01+00:00" and ev["end"] == "2026-01-01T00:00:03+00:00"


def test_a_transform_that_is_waiting_says_so_and_is_not_an_error(guest):
    node, _ = guest
    got = node.call(
        "derive",
        {"name": "waits", "start": "2026-01-01T00:00:00+00:00", "end": "2026-01-02T00:00:00+00:00"},
        timeout=10,
    )
    assert got == {"not_now": "the log for the day is not in yet"}


def test_an_unknown_name_is_refused(guest):
    node, _ = guest
    with pytest.raises(ch.RemoteError, match="no transform is registered as 'nope'"):
        node.call(
            "derive",
            {
                "name": "nope",
                "start": "2026-01-01T00:00:00+00:00",
                "end": "2026-01-02T00:00:00+00:00",
            },
            timeout=10,
        )


def test_the_guest_library_imports_nothing_outside_the_standard_library():
    allowed = set(sys.stdlib_module_names) | {"axiom_guest"}
    for path in pathlib.Path(axiom_guest.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module or ""]
            for name in names:
                assert name.split(".")[0] in allowed, f"{path.name} imports {name}"
