# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A lane can run its node against its own model: ``.dev/llm-providers.toml`` in the checkout.

The checkout's ``.dev/`` is the lane's own, untracked folder. A providers file there wins over
the config directory's for this run only, so one worktree can point at a small local model while
every other lane, and the person's own config, keep theirs. Nothing is copied into the config
directory, and without the file nothing changes.
"""

from __future__ import annotations

from pathlib import Path

from axiom.extensions.builtins.dev.skills import up
from axiom.llm.gateway import PROVIDERS_FILENAME, PROVIDERS_DIR_VAR, default_providers_dir

_LOCAL = """
[[gateway.providers]]
name = "lane-local"
endpoint = "http://127.0.0.1:11434/v1"
model = "small-local:7b"
routing_tier = "any"
use_for = ["chat"]
"""


def test_a_providers_file_in_the_lanes_dev_folder_is_used_for_the_run(tmp_path: Path):
    (tmp_path / ".dev").mkdir()
    (tmp_path / ".dev" / PROVIDERS_FILENAME).write_text(_LOCAL)

    env, notes = up.lane_model_overlay(tmp_path)

    assert env == {PROVIDERS_DIR_VAR: str((tmp_path / ".dev").resolve())}
    assert any(".dev/llm-providers.toml" in n for n in notes)


def test_a_lane_model_no_export_controlled_turn_can_use_is_said_at_start_up(tmp_path: Path):
    """A local-only turn is routed export-controlled; a provider declared "any" does not take it."""
    (tmp_path / ".dev").mkdir()
    (tmp_path / ".dev" / PROVIDERS_FILENAME).write_text(_LOCAL)

    _env, notes = up.lane_model_overlay(tmp_path)

    assert any("export-controlled" in n and 'routing_tier = "export_controlled"' in n for n in notes), notes


def test_a_lane_model_declared_for_export_controlled_turns_takes_every_turn(tmp_path: Path):
    from axiom.llm.tier_policy import admits

    (tmp_path / ".dev").mkdir()
    (tmp_path / ".dev" / PROVIDERS_FILENAME).write_text(_LOCAL.replace('"any"', '"export_controlled"'))

    _env, notes = up.lane_model_overlay(tmp_path)

    assert notes == [f"model: this lane's own .dev/{PROVIDERS_FILENAME}"]
    assert all(admits("export_controlled", tier) for tier in ("public", "export_controlled", "any"))


def test_without_the_file_nothing_changes(tmp_path: Path):
    (tmp_path / ".dev").mkdir()

    assert up.lane_model_overlay(tmp_path) == ({}, [])


def test_the_gateway_reads_the_named_folder_first(tmp_path: Path, monkeypatch):
    lane = tmp_path / "lane"
    lane.mkdir()
    (lane / PROVIDERS_FILENAME).write_text(_LOCAL)
    config = tmp_path / "config"
    config.mkdir()
    (config / PROVIDERS_FILENAME).write_text("[gateway]\n")
    monkeypatch.setenv("AXIOM_CONFIG_DIR", str(config))
    monkeypatch.setenv(PROVIDERS_DIR_VAR, str(lane))

    assert default_providers_dir() == lane


def test_a_named_folder_without_the_file_is_not_used(tmp_path: Path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    (config / PROVIDERS_FILENAME).write_text("[gateway]\n")
    monkeypatch.setenv("AXIOM_CONFIG_DIR", str(config))
    monkeypatch.setenv(PROVIDERS_DIR_VAR, str(tmp_path / "empty"))

    assert default_providers_dir() == config
