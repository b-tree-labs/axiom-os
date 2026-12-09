# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A person signed in on the web is decided for, not refused as an unreadable name.

The web session's identifier is often an email address. The tool authority put
``@`` in front of it, the handle grammar refused the result, and on a node with
a site policy every verb that person called from a page was denied as
"authority decision failed". An email-shaped identifier now resolves to the
handle the session layer gives that same person, so the policy decides.
"""

from __future__ import annotations

import logging

import pytest

from axiom.extensions.builtins.http.authz_hook import session_handle
from axiom.infra import authority

EMAIL = "user@example.org"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AXIOM_AUTHORITY_RECEIPTS", "off")
    monkeypatch.setenv("AXIOM_AUTHORITY_SITE_RULES", str(tmp_path / "absent.toml"))
    authority._reset_default_tool_context()
    yield
    authority._reset_default_tool_context()


def _site_policy(tmp_path, monkeypatch, body: str) -> None:
    f = tmp_path / "site_rules.toml"
    f.write_text(body, encoding="utf-8")
    monkeypatch.setenv("AXIOM_AUTHORITY_SITE_RULES", str(f))
    authority._reset_default_tool_context()


def _payload(tool: str) -> dict:
    return {"tool_name": tool, "args": {}, "principal": EMAIL, "surface": "web"}


def test_an_email_identifier_is_the_session_handle_of_that_person():
    actor = authority._principal_from_handle(EMAIL)
    assert actor.handle == session_handle(EMAIL)
    assert actor.handle.count("@") == 1


def test_a_handle_is_left_as_it_is():
    assert authority._principal_from_handle("@alice:axiom").handle == "@alice:axiom"
    assert authority._principal_from_handle("alice").handle == "@alice"


def test_an_email_principal_is_allowed_where_the_policy_allows(tmp_path, monkeypatch, caplog):
    _site_policy(tmp_path, monkeypatch, '[[rule]]\ntool="press.publish"\ndisposition="deny"\n')
    with caplog.at_level(logging.WARNING, logger="axiom.infra.authority"):
        result = authority.authority_pre_invoke_hook(_payload("charts.prebuilt_groups"))
    assert result is None
    assert not any("could not decide" in r.getMessage() for r in caplog.records)


def test_an_email_principal_is_denied_by_the_policy_not_by_an_error(tmp_path, monkeypatch, caplog):
    _site_policy(tmp_path, monkeypatch, '[[rule]]\ntool="charts.saved"\ndisposition="deny"\n')
    with caplog.at_level(logging.WARNING, logger="axiom.infra.authority"):
        result = authority.authority_pre_invoke_hook(_payload("charts.saved"))
    assert result is not None and result.decision == "deny"
    assert "authority decision failed" not in (result.reason or "")
    assert not any("could not decide" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("bad", ["@user@example.org", "a@b@c", "user name@example.org"])
def test_a_malformed_name_is_still_refused_under_a_site_policy(tmp_path, monkeypatch, bad):
    _site_policy(tmp_path, monkeypatch, '[[rule]]\ntool="press.publish"\ndisposition="deny"\n')
    payload = {**_payload("charts.saved"), "principal": bad}
    result = authority.authority_pre_invoke_hook(payload)
    assert result is not None and result.decision == "deny"
    assert "fail-closed" in result.reason


def test_a_verb_called_for_an_email_principal_runs_through_the_chokepoint(tmp_path, monkeypatch):
    """The web path end to end: ``invoke_capability`` with the session's email as the principal."""
    from axiom.infra.hooks import HookBus, set_default_hookbus
    from axiom.infra.principal import PrincipalContext
    from axiom.infra.skill_dispatch import invoke_capability
    from axiom.infra.skills import SkillContext, SkillRegistry, SkillResult

    _site_policy(tmp_path, monkeypatch, '[[rule]]\ntool="example.refused"\ndisposition="deny"\n')
    monkeypatch.setenv("AXIOM_ACTION_LEDGER_BACKEND", "jsonl")
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path))
    set_default_hookbus(HookBus())
    try:
        registry = SkillRegistry()
        seen: list[str] = []

        def listed(params, ctx=None):
            seen.append(ctx.principal.handle)
            return SkillResult(ok=True, value={"items": []})

        registry.register("example.listed", listed, mutating=False)
        registry.register("example.refused", listed, mutating=False)
        ctx = SkillContext(registry=registry, state_dir=tmp_path, logger=logging.getLogger("t"),
                           principal=PrincipalContext(handle=EMAIL))
        ok = invoke_capability(registry, "example.listed", {}, ctx, surface="web")
        assert ok.ok, ok.errors
        # The skill still sees the identifier it was called with: what it owns is keyed on it.
        assert seen == [EMAIL]
        refused = invoke_capability(registry, "example.refused", {}, ctx, surface="web")
        assert not refused.ok
        assert not any("authority decision failed" in e for e in refused.errors)
    finally:
        set_default_hookbus(None)
