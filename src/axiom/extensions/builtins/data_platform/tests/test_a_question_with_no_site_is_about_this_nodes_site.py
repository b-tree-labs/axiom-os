# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A question that names no site is about the site this node serves; a site is named as people say it.

Two refusals a chat answer abstained on (chat trace study 2026-12-04, item 6):

- ``data.channels`` and ``data.show`` with no ``site`` answered "which site? pass --site" on a
  node that serves one site of several it holds. Only the binding and "the only site there is"
  were tried, never the site the node itself serves.
- A site named by its display name, or as an id with other punctuation or case, was refused
  ("no site 'Example-Loop'") although the node's configuration says which site that is.
"""

from __future__ import annotations

import logging

import pytest

from axiom.extensions.builtins.data_platform import read_target as rt
from axiom.extensions.builtins.data_platform.skills import friendly, gold
from axiom.infra import tenants
from axiom.infra.skills import SkillContext, SkillRegistry

from .fake_node import OTHER, SITE, FakeNode


@pytest.fixture
def node(monkeypatch):
    """A node holding two sites' gold, with no binding: its reads are answered here."""
    fake = FakeNode.standard()
    monkeypatch.setattr(gold, "_GUARD", None)
    monkeypatch.setattr(rt, "ask", fake.ask)
    monkeypatch.setattr(
        rt, "resolve_read_target",
        lambda: rt.ReadTarget("binding", site=SITE, face_url="https://node.example"),
    )
    monkeypatch.setattr(rt, "current_binding", lambda: None)
    monkeypatch.delenv("AXIOM_SITE", raising=False)
    monkeypatch.delenv(tenants.TENANTS_FILE_ENV, raising=False)
    tenants._reset_for_tests()
    yield fake
    tenants._reset_for_tests()


@pytest.fixture
def ctx(tmp_path):
    return SkillContext(registry=SkillRegistry(), state_dir=tmp_path,
                        logger=logging.getLogger("test"), surface="cli")


def _ok(result):
    assert result.ok, result.errors
    return result.value["data"]


def test_with_no_site_named_the_nodes_own_site_is_the_one(node, ctx, monkeypatch):
    monkeypatch.setenv("AXIOM_SITE", OTHER)
    assert _ok(friendly.channels({}, ctx))["site"] == OTHER
    assert _ok(friendly.show({"target": "T1"}, ctx))["site"] == OTHER


def test_negative_control_a_node_that_serves_no_site_of_several_still_asks(node, ctx):
    result = friendly.channels({}, ctx)
    assert not result.ok
    assert f"which site? pass --site; sites here: {SITE}, {OTHER}" in result.errors[0]


@pytest.mark.parametrize("said", ["Example-Loop", "EXAMPLE_LOOP", "example loop", "exampleloop"])
def test_a_site_id_in_other_case_or_punctuation_is_the_site(node, ctx, said):
    assert _ok(friendly.channels({"site": said}, ctx))["site"] == SITE


def test_a_sites_display_name_and_former_names_are_the_site(node, ctx, monkeypatch, tmp_path):
    path = tmp_path / "tenants.toml"
    path.write_text(
        f'[[tenant]]\nid = "{SITE}"\nname = "Loop Rig A"\nalso_known_as = ["RIG-A"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv(tenants.TENANTS_FILE_ENV, str(path))
    assert _ok(friendly.channels({"site": "Loop Rig A"}, ctx))["site"] == SITE
    assert _ok(friendly.channels({"site": "loop-rig-a"}, ctx))["site"] == SITE
    assert _ok(friendly.show({"target": "T1", "site": "rig a"}, ctx))["site"] == SITE


def test_a_name_that_is_no_site_is_still_refused_with_the_nearest(node, ctx):
    result = friendly.channels({"site": "exmple-loop"}, ctx)
    assert not result.ok
    assert result.errors == ["no site 'exmple-loop'; did you mean example-loop?"]
