# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Each tool declares the tier of what it returns, by rule (ADR-20261202-2240 D4, D5).

- TT-1: a declared tool's result adds no unknown source; pure computation is public.
- TT-2: labels found in any tool's result are sources: an export-control tier or classification, a library
  hold or label. A controlled one taints the session.
- TT-3: on an export-control node an undeclared tool's result is unknown, so the call stays local, and the
  gap is logged once per tool; off the tier an undeclared tool changes nothing.
- TT-4: a ToolDef may declare its own tier; every built-in chat tool is declared.
- TT-5: ``execute_tool`` notes every result.
- TT-6: a delegated turn's sources belong to the turn that asked.
"""

from __future__ import annotations

import json

import pytest

from axiom.llm import enclave, local_only, provenance, tool_tiers

EC = "export_controlled"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("AXIOM_ENCLAVE_CONFIG", raising=False)
    monkeypatch.setattr(local_only, "workspace_declared", lambda: False)
    monkeypatch.setattr(provenance, "_prove_public_setting", lambda: False)
    local_only.clear_process()
    provenance.reset_for_tests()
    enclave.reset_for_tests()
    tool_tiers.reset_for_tests()
    yield
    provenance.reset_for_tests()
    enclave.reset_for_tests()


@pytest.fixture
def tier(tmp_path, monkeypatch):
    cfg = tmp_path / "enclave.toml"
    cfg.write_text(f'[[paths]]\npath = "{tmp_path / "enclave"}"\n')
    monkeypatch.setenv("AXIOM_ENCLAVE_CONFIG", str(cfg))
    enclave.reset_for_tests()


class TestDeclared:
    def test_tt_1a_a_declared_public_tool_adds_nothing_unknown(self, tier):
        with provenance.turn("s1") as t:
            provenance.note_verdict("tripwire")
            tool_tiers.note_result("discover_verbs", {"verbs": ["a", "b"]})
            assert local_only.effective_tier("public") == "public"
        assert all(s.label == "public" for s in t.sources)

    def test_tt_1b_rules_cover_namespaces(self):
        assert tool_tiers.declared_tier("ui_set_view") == "public"
        assert tool_tiers.declared_tier("data__latest") == "passthrough"
        assert tool_tiers.declared_tier("never_heard_of_it") is None


class TestLabelsInResults:
    @pytest.mark.parametrize("result", [
        {"chunks": [{"text": "x", "access_tier": EC}]},
        {"rows": [{"classification": "controlled"}]},
        {"items": [{"id": "1", "ec": {"verdict": "held"}}]},
        {"item": {"ec_label": {"value": "controlled", "state": "confirmed"}}},
    ])
    def test_tt_2a_a_label_in_a_result_is_a_source_and_taints(self, result):
        with provenance.turn("s1"):
            tool_tiers.note_result("discover_verbs", result)
            assert local_only.effective_tier("any") == EC
        assert provenance.taint_store().is_tainted("s1")

    def test_tt_2b_public_labels_in_a_result_change_nothing(self, tier):
        with provenance.turn("s1"):
            provenance.note_verdict("tripwire")
            tool_tiers.note_result("data__latest", {"rows": [{"access_tier": "public"}]})
            assert local_only.effective_tier("public") == "public"

    def test_tt_2c_no_text_or_value_reaches_the_evidence(self):
        with provenance.turn("s1") as t:
            tool_tiers.note_result("data__latest", {"rows": [{"access_tier": EC, "text": "the passage"}]})
        assert "the passage" not in json.dumps([s.evidence() for s in t.sources])


class TestUndeclared:
    def test_tt_3a_on_the_tier_an_undeclared_tool_keeps_the_call_local(self, tier):
        with provenance.turn("s1") as t:
            provenance.note_verdict("tripwire")
            tool_tiers.note_result("mystery_tool", {"ok": True})
            assert local_only.effective_tier("public") == EC
        assert [(s.kind, s.label, s.by) for s in t.sources] == [("tool", "unknown", "undeclared")]

    def test_tt_3b_the_gap_is_logged_once_per_tool(self, tier, caplog):
        import logging

        with caplog.at_level(logging.WARNING, logger="axiom.llm.tool_tiers"):
            for _ in range(3):
                with provenance.turn("s1"):
                    tool_tiers.note_result("mystery_tool", {})
        assert sum("mystery_tool" in r.getMessage() for r in caplog.records) == 1
        gaps = [json.loads(x) for x in tool_tiers.gap_file().read_text().splitlines()]
        assert [g["tool"] for g in gaps] == ["mystery_tool"]

    def test_tt_3c_off_the_tier_an_undeclared_tool_changes_nothing(self):
        with provenance.turn("s1") as t:
            tool_tiers.note_result("mystery_tool", {"ok": True})
        assert t.sources == []
        assert local_only.effective_tier("any") == "any"


class TestDeclarations:
    def test_tt_4a_a_tooldef_may_declare_its_tier(self, tier):
        with provenance.turn("s1") as t:
            tool_tiers.note_result("mystery_tool", {}, declared="public")
        assert all(s.label == "public" for s in t.sources)

    def test_tt_4b_every_builtin_chat_tool_is_declared(self):
        from axiom.extensions.builtins.chat import tools as chat_tools

        defs = {**chat_tools._build_tool_defs(), **chat_tools._scan_extensions()}
        undeclared = sorted(
            n for n, d in defs.items() if tool_tiers.declared_tier(n, getattr(d, "returns_tier", "") or None) is None
        )
        assert undeclared == []


class TestExecuteTool:
    def test_tt_5_execute_tool_notes_every_result(self, tier, monkeypatch):
        from axiom.extensions.builtins.chat import tools as chat_tools

        monkeypatch.setattr(chat_tools, "_execute_tool", lambda name, params: {"ok": True})
        with provenance.turn("s1") as t:
            chat_tools.execute_tool("mystery_tool", {})
        assert [s.label for s in t.sources] == ["unknown"]


class TestDelegation:
    def test_tt_6_a_delegates_sources_belong_to_the_asker(self):
        with provenance.turn("asker") as outer:
            with provenance.turn("delegate"):
                tool_tiers.note_result("data__latest", {"rows": [{"access_tier": EC}]})
            assert any(s.label == EC for s in outer.sources)
            assert local_only.effective_tier("any") == EC
        assert provenance.taint_store().is_tainted("asker")
