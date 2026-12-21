# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The public write call and platform events (ADR-292 D4, build step 4).

``axiom.log.write`` goes through the skill chokepoint, writes a plain entry in one step as the
calling software's own identity, signed for by the human accountable for it (ADR-290 D8), and
records the operation's ids. A signed log refuses it; software never signs.
"""

from __future__ import annotations

import logging

import pytest

pytest.importorskip("fastapi")

from axiom import log as axlog  # noqa: E402
from axiom.attest import verify as verify_lib  # noqa: E402
from axiom.extensions.builtins.attest import roles as roles_mod  # noqa: E402
from axiom.extensions.builtins.attest import service  # noqa: E402
from axiom.extensions.builtins.attest.tests.test_signing import SITE  # noqa: E402
from axiom.infra import trace  # noqa: E402

from .test_plain import PLAIN, SIGNED, logs, world  # noqa: E402,F401

EXT = "@field-ext:site-a"
HUMAN = "@lee:site-a"
CONTENT = {"title": "Pump checked", "fields": {"text": "seal dry"}}


@pytest.fixture
def software(world, logs, monkeypatch):  # noqa: F811
    """The extension's identity holds the operator role; the site names @lee accountable for it."""
    from axiom.agents import activation

    monkeypatch.setattr(activation, "accountable_map", lambda: {"*": HUMAN})
    roles_mod.grant(EXT, SITE, "operator", by="@admin:site-a", state_dir=world["state"])
    yield world
    trace.set_trace("")


@pytest.mark.acceptance("LOG-WS-A1")
def test_ws_a1_write_goes_through_the_chokepoint_and_writes_in_one_step(software, monkeypatch):
    from axiom.infra import skill_dispatch

    seen = []
    real = skill_dispatch.invoke_capability

    def spy(registry, capability, params, ctx, **kw):
        seen.append((capability, kw.get("surface")))
        return real(registry, capability, params, ctx, **kw)

    monkeypatch.setattr(skill_dispatch, "invoke_capability", spy)
    rec = axlog.write(PLAIN, "NOTE", CONTENT, actor=EXT, actor_kind="machine")
    assert seen == [("attest.write", "agent_tool")]
    assert rec["logbook"] == PLAIN and rec["seq"] == 1 and rec["kind"] == "statement"
    assert rec["content"]["fields"]["text"] == "seal dry"
    assert verify_lib.chain(SITE, PLAIN).ok


@pytest.mark.acceptance("LOG-WS-A2")
def test_ws_a2_the_entry_is_signed_for_by_the_accountable_human(software):
    rec = axlog.write(PLAIN, "NOTE", CONTENT, actor=EXT, actor_kind="machine")
    signer = rec["signer"]
    assert signer["principal"] == HUMAN and signer["kind"] == "accountable"
    assert signer["performed_by"] == EXT and signer["accountable_source"] == "site-default"
    assert service.records(SITE, PLAIN)[0]["signer"]["principal"] == HUMAN


@pytest.mark.acceptance("LOG-WS-A3")
def test_ws_a3_with_no_human_traced_it_is_the_software_itself(software, monkeypatch):
    from axiom.agents import activation

    monkeypatch.setattr(activation, "accountable_map", lambda: {})
    rec = axlog.write(PLAIN, "NOTE", CONTENT, actor=EXT, actor_kind="agent")
    assert rec["signer"]["principal"] == EXT and rec["signer"]["kind"] == "actor"
    assert rec["origin"] == "agent"


@pytest.mark.acceptance("LOG-WS-A4")
def test_ws_a4_it_records_the_operations_ids(software):
    trace.set_trace("t-0123456789abcdef")
    with trace.session_scope("sess-7"):
        rec = axlog.write(PLAIN, "NOTE", CONTENT, actor=EXT, actor_kind="machine")
    assert rec["operation"] == {"trace_id": "t-0123456789abcdef", "session_id": "sess-7"}


@pytest.mark.acceptance("LOG-WS-A5")
def test_ws_a5_a_signed_log_refuses_it(software):
    with pytest.raises(axlog.LogWriteRefused, match="signed log"):
        axlog.write(SIGNED, "NOTE", CONTENT, actor=EXT, actor_kind="machine")
    assert service.records(SITE, SIGNED) == []


@pytest.mark.acceptance("LOG-WS-A6")
def test_ws_a6_an_identity_with_no_role_the_type_lists_is_refused(software):
    with pytest.raises(axlog.LogWriteRefused, match="holds no role"):
        axlog.write(PLAIN, "NOTE", CONTENT, actor="@stranger:site-a", actor_kind="machine")


@pytest.mark.acceptance("LOG-WS-A7")
def test_ws_a7_a_person_does_not_write_through_it(software):
    with pytest.raises(axlog.LogWriteRefused, match="actor_kind"):
        axlog.write(PLAIN, "NOTE", CONTENT, actor=EXT, actor_kind="human")


@pytest.mark.acceptance("LOG-WS-A8")
def test_ws_a8_the_skill_is_on_mcp_and_agent_surfaces_only_and_never_signs():
    from axiom.extensions.builtins.attest.skills import SPECS

    spec = {s.name: s for s in SPECS}["attest.write"]
    assert tuple(spec.surfaces) == ("mcp", "agent_tool") and spec.side_effects is True
    assert "logbook" not in spec.description.lower().replace("`", "")


@pytest.mark.acceptance("LOG-WS-A9")
def test_ws_a9_over_mcp_the_identity_is_the_principal_never_a_parameter(software):
    """A caller cannot write as someone else by naming them: ``actor`` in params is ignored."""
    from axiom.extensions.builtins.attest.skills import bind_default
    from axiom.infra.principal import PrincipalContext
    from axiom.infra.skill_dispatch import invoke_capability
    from axiom.infra.skills import SkillContext

    registry = bind_default()
    ctx = SkillContext(registry=registry, state_dir=software["state"], logger=logging.getLogger("t"),
                       principal=PrincipalContext(handle="@stranger:site-a", posture="open"),
                       actor="@stranger:site-a", surface="mcp")  # fmt: skip
    res = invoke_capability(registry, "attest.write",
                            {"logbook": PLAIN, "type": "NOTE", "content": CONTENT, "actor": EXT, "site": SITE},
                            ctx, surface="mcp")  # fmt: skip
    assert not res.ok and "holds no role" in " ".join(res.errors)


# -- events ---------------------------------------------------------------------------------


@pytest.fixture
def captured():
    records: list[logging.LogRecord] = []

    class H(logging.Handler):
        def emit(self, record):
            records.append(record)

    h = H(level=logging.DEBUG)
    root = logging.getLogger()
    prev = root.level
    root.addHandler(h)
    root.setLevel(logging.DEBUG)
    yield records
    root.removeHandler(h)
    root.setLevel(prev)
    trace.set_trace("")


@pytest.mark.acceptance("LOG-WS-B1")
def test_ws_b1_an_event_carries_the_extension_the_ids_and_the_site(captured, monkeypatch):
    monkeypatch.setenv("AXIOM_SERVED_SITES", SITE)
    trace.set_trace("t-aaaaaaaaaaaaaaaa")
    axlog.event("pump.checked", pump="p1", ok=True)
    (rec,) = [r for r in captured if r.getMessage() == "pump.checked"]
    assert rec.event == "pump.checked" and rec.pump == "p1" and rec.ok is True
    assert rec.trace_id == "t-aaaaaaaaaaaaaaaa" and rec.site == SITE
    assert rec.extension == "tests"  # this module is not an extension: its top-level package


@pytest.mark.acceptance("LOG-WS-B2")
def test_ws_b2_an_extension_module_is_named_by_its_extension():
    assert axlog._extension_of("axiom.extensions.builtins.mo_agent.ci_watcher") == "mo_agent"
    assert axlog._extension_of("their_ext.sub.mod") == "their_ext"


@pytest.mark.acceptance("LOG-WS-B3")
def test_ws_b3_a_field_that_would_hide_a_platform_field_is_refused(captured):
    for bad in ("extension", "trace_id", "name", "message"):
        with pytest.raises(ValueError, match="set by the platform"):
            axlog.event("x", **{bad: 1})


@pytest.mark.acceptance("LOG-WS-B4")
def test_ws_b4_plain_logging_keeps_working_untouched(captured):
    logging.getLogger("their_ext").warning("still here", extra={"k": 1})
    (rec,) = [r for r in captured if r.getMessage() == "still here"]
    assert rec.k == 1 and not hasattr(rec, "extension")
