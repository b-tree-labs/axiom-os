# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A breach report to KEEP through ``agents ask`` rotates the key (KR-10).

#2711 gave KEEP a standing approval for ``vault.exposed`` and tested it with a
stand-in for the model turn. The real turn never offered the verb. A delegated
turn's tools were drawn from what *chat* is configured to show
(``chat.tool_namespaces``, empty by default), so KEEP's own capabilities were
not there at all; and ``agents ask`` names no requester, so the turn was
read-only and dropped every write, the pre-approved one included. The one
``vault``-prefixed tool left was a manifest tool whose entry did not exist
(``capability_store:get_capability``). Asked to rotate a leaked sign-in key, the
model called that, got ``module ... has no attribute 'get_capability'``, and
reported that the credential-custody service failed while acquiring a
capability. Run by a person, ``vault exposed`` rotated the key at once.

These tests run the turn the way ``agents ask`` runs it: the CLI entry, the
delegation, a real ``HeadlessChat`` turn and the chat tool loop, with only the
model replaced.
"""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ANSWER = "Rotated webauth-signing-key; the previous key verifies for one browser session."


@pytest.fixture
def node(monkeypatch, tmp_path):
    """A state dir with a test vault holding a test sign-in key pair."""
    from axiom.extensions.builtins.secrets.foreign.store import ForeignCredentialStore
    from axiom.policy import action_ledger
    from axiom.webauth import rotation
    from axiom.webauth.keys import SigningKey

    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("AXIOM_MODE", "dev")
    monkeypatch.setenv("AXIOM_FOREIGN_SECRETS_BACKEND", "file")
    monkeypatch.setenv("AXIOM_FILE_SECRETS_PATH", str(tmp_path / "secrets" / "foreign-values.json"))
    monkeypatch.setenv("AXIOM_ACTION_LEDGER_BACKEND", "jsonl")
    monkeypatch.delenv("AXIOM_AUDIT_HMAC_KEY", raising=False)
    action_ledger._reset_backend_cache()

    store = ForeignCredentialStore(tmp_path)
    store.set(rotation.ACTIVE_NAME, SigningKey.generate().to_pem().encode())
    with store.get(rotation.ACTIVE_NAME) as secret:
        before = secret.as_str()

    # The export-control router is not under test: the request is one a person typed.
    from axiom.infra.router import QueryRouter, RoutingDecision, RoutingTier

    monkeypatch.setattr(
        QueryRouter,
        "classify",
        lambda self, *a, **k: RoutingDecision(tier=RoutingTier.PUBLIC, reason="test", classifier="test"),
    )
    yield tmp_path, store, before
    action_ledger._reset_backend_cache()


class _Model:
    """A model that closes the leak with ``vault.exposed`` when it is offered, as a real one does."""

    def __init__(self) -> None:
        self.offered: list[list[str]] = []
        self.tool_results: list[str] = []

    def __call__(self, *_a, **kwargs):
        from axiom.infra.gateway import CompletionResponse, ToolUseBlock

        tools = kwargs.get("tools") or []
        for message in kwargs.get("messages") or []:
            if isinstance(message, dict) and message.get("role") == "tool":
                self.tool_results.append(str(message.get("content")))
        if not tools or self.tool_results:
            return CompletionResponse(text=ANSWER, provider="test", success=True)
        names = [t["function"]["name"] for t in tools]
        self.offered.append(names)
        name = "vault__exposed" if "vault__exposed" in names else names[0]
        return CompletionResponse(
            text="",
            tool_use=[
                ToolUseBlock(
                    tool_id="t1",
                    name=name,
                    input={
                        "ref": "webauth-signing-key",
                        "where": "transcript",
                        "detail": "partly exposed in an agent transcript",
                    },
                )
            ],
            provider="test",
            success=True,
            stop_reason="tool_use",
        )


@pytest.fixture
def model(monkeypatch):
    from axiom.infra.gateway import Gateway

    scripted = _Model()

    def gateway(*_a, **_k):
        gw = MagicMock(spec=Gateway)
        gw.available = True
        gw.active_provider = MagicMock()
        gw.active_provider.name = "test"
        gw.active_provider.model = "test-model"
        gw.complete_with_tools.side_effect = scripted
        gw.complete.side_effect = scripted
        return gw

    monkeypatch.setattr("axiom.infra.gateway.Gateway", gateway)
    return scripted


def _ask(request: str) -> tuple[int, str]:
    from axiom.extensions.builtins.agents.cli import main

    out = io.StringIO()
    with redirect_stdout(out):
        code = main(["ask", "keep", request])
    return code, out.getvalue()


REPORT = (
    "The web sign-in signing key, webauth-signing-key, was partly exposed in an agent "
    "transcript. Rotate it."
)


def test_kr_10_a_breach_report_through_agents_ask_rotates_the_key(node, model):
    from axiom.webauth import rotation
    from axiom.webauth.keys import SigningKey

    state, store, before = node
    code, printed = _ask(REPORT)

    assert code == 0, printed
    assert model.offered and "vault__exposed" in model.offered[0], model.offered
    assert model.tool_results, "the turn never ran a tool"
    result = json.loads(model.tool_results[0])
    assert result.get("ok") is True, result

    with store.get(rotation.ACTIVE_NAME) as secret:
        after = secret.as_str()
    assert after != before
    with store.get(rotation.RETIRED_NAME) as secret:
        retired = rotation.decode_retired(secret.as_str())
    assert [r.kid for r in retired] == [SigningKey.from_pem(before).kid]
    assert ANSWER in printed


def test_kr_10_the_ledger_names_keep_acting_under_its_standing_approval(node, model):
    from axiom.policy.action_ledger import search_actions

    state, _store, _before = node
    code, printed = _ask(REPORT)
    assert code == 0, printed

    found = search_actions(agent="keep", state_dir=state)["actions"]
    standing = [r for r in found if r["op_class"] == "approval.standing"]
    assert [r["name"] for r in standing] == ["vault.exposed"]
    assert standing[0]["candidate"] == "webauth-signing-key"
    assert "ADR-155" in standing[0]["metadata"]["reason"]
    rotated = [r for r in found if r["op_class"] == "secrets.rotate"]
    assert rotated and rotated[0]["outcome"] == "proceeded"


def test_kr_10_keep_never_sees_or_prints_the_key(node, model):
    state, store, before = node
    code, printed = _ask(REPORT)
    assert code == 0, printed
    from axiom.webauth import rotation

    with store.get(rotation.ACTIVE_NAME) as secret:
        after = secret.as_str()
    seen = printed + "".join(model.tool_results)
    seen += "".join(p.read_text() for p in Path(state).rglob("*.jsonl"))
    assert "PRIVATE KEY" not in seen
    for value in (before, after):
        assert value not in seen


def test_kr_10_no_other_write_is_offered_to_a_turn_nobody_requested(node, model):
    code, printed = _ask(REPORT)
    assert code == 0, printed
    offered = set(model.offered[0])
    # KEEP's reads are there; of its writes, only the pre-approved one.
    assert "vault__list" in offered
    assert not offered & {"vault__rotate", "vault__set", "vault__rm", "secrets__rotate", "secrets__exposed"}


def test_kr_10_every_manifest_tool_entry_resolves():
    """A declared tool whose entry does not exist is offered to a model and fails when called."""
    import importlib
    import tomllib

    import axiom.extensions.builtins as builtins

    dangling = []
    for manifest in sorted(Path(builtins.__path__[0]).glob("*/axiom-extension.toml")):
        data = tomllib.loads(manifest.read_text(encoding="utf-8"))
        for prov in data.get("extension", {}).get("provides") or []:
            if prov.get("kind") != "tool":
                continue
            module, _, attr = str(prov.get("entry", "")).partition(":")
            if not hasattr(importlib.import_module(module), attr):
                dangling.append(f"{manifest.parent.name}: {prov.get('name')} -> {prov.get('entry')}")
    assert not dangling, dangling


def test_kr_10_a_value_pasted_into_the_detail_never_reaches_the_exposure_log(node):
    import logging

    from axiom.extensions.builtins.vault import skills as vault_skills
    from axiom.infra.skills import SkillContext, SkillRegistry

    state, store, _before = node
    token = "glpat" + "-AbCdEfGhIjKlMnOpQrStUv"  # shaped like one, assembled at run time
    registry = SkillRegistry()
    vault_skills.bind(registry)
    ctx = SkillContext(registry=registry, state_dir=state, logger=logging.getLogger("t"), user_prompt=None)
    result = registry.invoke(
        "vault.exposed",
        {"ref": "webauth-signing-key", "where": "transcript", "detail": f"seen next to {token}", "_store": store},
        ctx,
    )
    assert result.ok, result.errors
    log = (Path(state) / "secrets" / "exposures.jsonl").read_text()
    assert token not in log and "seen next to" in log
