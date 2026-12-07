# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``channels`` lists from the catalogue and does not wait on the readings.

On a current node the catalogue carries each channel's role and no readings are
read at all (#2683; ``test_channel_catalogue_reads_gold_not_readings``). These
tests are a node whose catalogue predates that column, where a channel's role is
read from the readings themselves, over a window of days. On a site with a very large readings table
that read ran until the database stopped it, on every listing, and the listing
waited for it. The role map is now kept for a period set in configuration, a
listing waits for it only as long as configuration allows, and a read that
failed is not repeated until that period has passed.
"""

from __future__ import annotations

import logging
import threading

import pytest

from axiom.extensions.builtins.data_platform import read_target as rt
from axiom.extensions.builtins.data_platform.skills import friendly, gold
from axiom.infra.skills import SkillContext, SkillRegistry, SkillResult

from .fake_node import SITE, FakeNode


@pytest.fixture
def node(monkeypatch):
    fake = FakeNode.standard(catalogue_roles=False)
    monkeypatch.setattr(gold, "_GUARD", None)
    monkeypatch.setattr(rt, "ask", fake.ask)
    monkeypatch.setattr(
        rt, "resolve_read_target",
        lambda: rt.ReadTarget("binding", site=SITE, face_url="https://node.example"),
    )
    monkeypatch.setattr(rt, "current_binding", lambda: (SITE, "https://node.example"))
    friendly.reset_role_cache()
    yield fake
    friendly.reset_role_cache()


@pytest.fixture
def ctx(tmp_path):
    return SkillContext(registry=SkillRegistry(), state_dir=tmp_path,
                        logger=logging.getLogger("test"), surface="cli")


def _settings(monkeypatch, **values):
    monkeypatch.setattr(friendly, "_role_setting",
                        lambda key, default: values.get(key.rsplit(".", 1)[-1], default))


def _channels(ctx):
    result = friendly.channels({}, ctx)
    assert result.ok, result.errors
    return result.value


def _roles(value):
    return {c["channel"]: c["role"] for c in value["data"]["channels"]}


def test_a_second_listing_reads_no_readings(node, ctx):
    first = _channels(ctx)
    read = len(node.signal_reads())
    assert read >= 1
    second = _channels(ctx)
    assert len(node.signal_reads()) == read
    assert _roles(second) == _roles(first)
    assert _roles(second)["T1"] == "fluid_temperature"


def test_the_period_comes_from_configuration_and_zero_reads_every_time(node, ctx, monkeypatch):
    _settings(monkeypatch, channel_roles_cache_seconds=0)
    _channels(ctx)
    read = len(node.signal_reads())
    _channels(ctx)
    assert len(node.signal_reads()) == 2 * read


def test_a_role_read_that_failed_is_not_repeated_on_the_next_listing(node, ctx, monkeypatch):
    real = node.ask

    def ask(target, *, verb, params=None):
        if (params or {}).get("table") == "signals":
            node.calls.append((verb, dict(params or {})))
            return SkillResult(ok=False, errors=["canceling statement due to statement timeout"])
        return real(target, verb=verb, params=params)

    monkeypatch.setattr(rt, "ask", ask)
    first = _channels(ctx)
    assert len(first["data"]["channels"]) >= 3
    assert all(role is None for role in _roles(first).values())
    assert "roles not read" in first["provenance"]["note"]
    read = len(node.signal_reads())
    second = _channels(ctx)
    assert len(node.signal_reads()) == read
    assert "roles not read" in second["provenance"]["note"]


def test_a_slow_role_read_does_not_hold_the_listing(node, ctx, monkeypatch):
    _settings(monkeypatch, channel_roles_wait_seconds=0.05)
    release = threading.Event()
    real = node.ask

    def ask(target, *, verb, params=None):
        if (params or {}).get("table") == "signals":
            assert release.wait(10), "the test never released the slow read"
        return real(target, verb=verb, params=params)

    monkeypatch.setattr(rt, "ask", ask)
    first = _channels(ctx)
    # Every channel is listed, from the catalogue, with its roles still to come.
    assert {"T1", "T2", "P1"} <= set(_roles(first))
    assert all(role is None for role in _roles(first).values())
    assert "still being read" in first["provenance"]["note"]
    release.set()
    friendly.wait_for_role_reads()
    read = len(node.signal_reads())
    second = _channels(ctx)
    assert _roles(second)["T1"] == "fluid_temperature"
    assert "note" not in second["provenance"]
    assert len(node.signal_reads()) == read


def test_one_sites_roles_are_not_served_for_another(node, ctx):
    from .fake_node import OTHER

    here = friendly.channels({"site": SITE}, ctx).value
    there = friendly.channels({"site": OTHER}, ctx).value
    assert {c["site"] for c in there["data"]["channels"]} == {OTHER}
    assert {c["site"] for c in here["data"]["channels"]} == {SITE}
