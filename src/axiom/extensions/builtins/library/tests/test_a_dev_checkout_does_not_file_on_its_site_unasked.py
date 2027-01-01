# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""`library upload` typed in a dev checkout does not file on the site's node unasked.

A machine bound to a site relays the Library to that site's node. A person
trying a change in a checkout that holds a dev lane means the lane's Library,
and a file sent to the site's node by a command typed there is filed where
everyone at the site reads it.

- DC-1: bound, in a checkout that holds a lane, `library upload` refuses,
  names the node the file would have gone to, and says both ways forward.
- DC-2: `--to-site` files it there, and says which node.
- DC-3: not bound, or not in a lane's checkout, nothing changes.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from axiom.extensions.builtins.library import cli, forward
from axiom.infra.skills import SkillResult

NODE = forward.BoundNode(site="alpha", face_url="https://node.example", node="node-1")


@pytest.fixture
def sent(monkeypatch):
    calls: list[dict] = []

    def run(ctx, name, params):
        calls.append({"name": name, **params})
        return SkillResult(ok=True, value={"id": "i1"}, actions_taken=["filed notes.txt"])

    monkeypatch.setattr(cli, "_run", run)
    monkeypatch.setattr(cli, "_ctx", lambda: SimpleNamespace())
    return calls


def _in_lane(monkeypatch, lane, node=NODE):
    monkeypatch.setattr(forward, "bound_node", lambda: node)
    monkeypatch.setattr(forward, "dev_lane_here", lambda: lane)


def test_dc1_a_lane_checkout_refuses_the_sites_node(monkeypatch, sent, capsys):
    _in_lane(monkeypatch, "wt-a")
    assert cli.main(["upload", "notes.txt"]) == 1
    assert sent == []
    err = capsys.readouterr().err
    assert "notes.txt: not filed: this checkout is dev lane wt-a, and the Library here is alpha's" in err
    assert "node.example" in err and "--to-site" in err and "this lane's own Library" in err


def test_dc2_to_site_files_there_and_says_where(monkeypatch, sent, capsys):
    _in_lane(monkeypatch, "wt-a")
    assert cli.main(["upload", "notes.txt", "--to-site"]) == 0
    assert [c["path"] for c in sent] == ["notes.txt"]
    assert "Library: alpha's, on node.example" in capsys.readouterr().err


def test_dc3_outside_a_lane_the_bound_node_is_named_and_used(monkeypatch, sent, capsys):
    _in_lane(monkeypatch, None)
    assert cli.main(["upload", "notes.txt"]) == 0
    assert len(sent) == 1 and "Library: alpha's, on node.example" in capsys.readouterr().err


def test_dc3_a_local_library_is_untouched(monkeypatch, sent, capsys):
    _in_lane(monkeypatch, "wt-a", node=None)
    assert cli.main(["upload", "notes.txt"]) == 0
    assert len(sent) == 1 and capsys.readouterr().err == ""


def test_the_lane_is_the_one_this_checkout_holds(monkeypatch, tmp_path):
    from axiom.extensions.builtins.lane import naming
    from axiom.extensions.builtins.lane.registry import Lane, Registry

    checkout = tmp_path / "wt-a"
    checkout.mkdir()
    reg = tmp_path / "lanes.json"
    monkeypatch.setenv("AXIOM_LANES_FILE", str(reg))
    monkeypatch.setattr(naming, "repo_root", lambda start: checkout)
    assert forward.dev_lane_here() is None  # no registry, no lane
    held = Lane(name=naming.slug("wt-a"), front=8801, api=8802, database="axiom_dev_wt_a", root=str(checkout))
    Registry(reg)._write({"lanes": {held.name: {k: v for k, v in vars(held).items() if v}}})
    assert forward.dev_lane_here() == held.name
    monkeypatch.setattr(naming, "repo_root", lambda start: tmp_path / "elsewhere")
    assert forward.dev_lane_here() is None
