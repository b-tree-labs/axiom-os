# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A platform command keeps its short name; a contributed one that shares it never moves it.

The catalog gave every source a short name and, when two entries shared one, moved both to their
namespaced forms. A site's kit verb or an extension's skill named ``help`` or ``latest`` therefore
pushed the platform's own command off its name, safety commands included, and nobody was told.

* RC-1: the platform's commands (the chat registry's, and the reserved names pinned in
  ``axiom/infra/reserved_commands.toml``) always keep their short names and aliases; a contributed
  command that collides gets only its namespaced form. A platform skill keeps its short name over
  a contributed one.
* RC-2: a short name two contributors share runs nothing; the reply names the forms to choose.
* NS-1 to NS-5 (namespacing is automatic): every contributed command's canonical name is
  ``/<namespace>:<name>`` (the extension's name, the kit's tenant), works everywhere and is what a
  result records; the short ``/name`` is an alias granted per viewer, only when nothing else that
  person can see claims it; completion matches the name part and labels each entry with its
  namespace; a collision withholds only the alias.
* RC-4: the node check lists every collision on this node and who owns each name, with a remedy:
  for each contributed command, the rename (``<namespace>-<name>``) and where; for a name only
  contributors share, the settings command that lets an operator choose which one holds it
  (``chat.commands.prefer.<name>``), which the catalog honours. A platform name is never choosable.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from axiom.extensions.builtins.chat import bound_tools, command_catalog, promoted_verbs
from axiom.extensions.builtins.chat import tools as chat_tools
from axiom.extensions.builtins.data_platform.kit import host
from axiom.infra import authority, command_menu, serving_mode, site_authority
from axiom.infra.skills import SkillRegistry, SkillResult, SkillSpec

SITE = "site-a"
READER = "@reader:gate"
ROWS = [
    {"site": SITE, "name": "help", "object": "x", "description": "A site's own help page.",
     "params": {}, "menu": {}},
    {"site": SITE, "name": "summary", "object": "x", "description": "The site's summary.",
     "params": {}, "menu": {}},
]


class _Settings:
    values: dict = {}

    def get(self, key, default=None):
        return self.values.get(key, default)


def _skill(name: str, module: str, ran: list[str],
           allowed: tuple[str, ...] = ("@*:gate", "@*:local")) -> SkillSpec:
    """A read skill whose function lives in ``module`` (who contributed it is where its code is)."""

    def fn(params, ctx):  # noqa: ARG001
        ran.append(name)
        return SkillResult(ok=True, value={"ran": name})

    fn.__module__ = module
    return SkillSpec(name=name, fn=fn, description=f"{name}. More words.", surfaces=("agent_tool",),
                     side_effects=False, risk="read", allowed_principals=allowed)


PLATFORM = "axiom.extensions.builtins.plat.skills"


@pytest.fixture
def node(tmp_path, monkeypatch):
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path))
    monkeypatch.delenv(serving_mode.SAMPLE_DATA_ENV, raising=False)
    monkeypatch.delenv("AXIOM_SERVED_SITES", raising=False)
    monkeypatch.setattr("axiom.extensions.builtins.settings.store.SettingsStore", _Settings)
    monkeypatch.setattr(_Settings, "values", {})
    monkeypatch.setattr(chat_tools, "_node_database_reachable", lambda: True)
    ran: list[str] = []
    reg = SkillRegistry()
    for name, module in (
        ("plat.latest", PLATFORM),           # the platform's own read
        ("acme.latest", "acme_ext.skills"),  # a contributor's read of the same name
        ("acme.commands", "acme_ext.skills"),
        ("acme.send-to-cloud", "acme_ext.skills"),  # pinned, though nothing registers it
        ("acme.summary", "acme_ext.skills"),
        ("beta.summary", "beta_ext.skills"),  # two contributors share "summary" with the site's verb
    ):
        reg.register_skill(_skill(name, module, ran), mutating=False)
    monkeypatch.setattr(chat_tools, "_skill_registry", lambda: reg)
    monkeypatch.setattr(host, "list_verbs", lambda dsn, *, site: [
        dict(r) for r in ROWS if site is None or r["site"] == site])
    verbs_ran: list[str] = []
    monkeypatch.setattr(host, "run_registered_verb",
                        lambda dsn, *, site, name, params=None: verbs_ran.append(name) or [])
    monkeypatch.setattr(command_catalog, "_site_admin", lambda: None)
    authority._reset_default_tool_context()
    authority.default_tool_context().session_factory = None
    promoted_verbs.reset_cache()
    bound_tools.reset_cache()
    token = site_authority.bind_caller_site(SITE)
    yield SimpleNamespace(ran=ran, verbs_ran=verbs_ran)
    site_authority.unbind_caller_site(token)
    authority._reset_default_tool_context()
    promoted_verbs.reset_cache()


def _by_name():
    return {c.name: c for c in command_catalog.commands_for(READER)}


# ---- RC-1 ------------------------------------------------------------------------------------


def test_RC_1_the_pinned_names_are_reserved_as_data():
    assert {"help", "commands", "answer-on-site", "send-to-cloud", "send-anyway", "local-only"} \
        <= command_menu.pinned_reserved_names()
    # Every registry command and alias is reserved too, read from the registry itself.
    assert {"help", "commands", "exit", "quit", "local-only", "send-anyway"} \
        <= command_menu.reserved_command_names()


def test_RC_1_a_platform_command_keeps_its_name_and_a_contributed_one_is_namespaced(node):
    names = _by_name()
    assert names["/help"].kind == "chat", "/help is the platform's, never the site's verb"
    assert names["/commands"].kind == "chat"
    assert "/site-a:help" in names and names["/site-a:help"].kind == "kit_verb"
    assert "/acme:commands" in names
    # Pinned though nothing on this node registers it: the contributor never takes it.
    assert "/send-to-cloud" not in names and "/acme:send-to-cloud" in names
    # A platform skill keeps its short name over a contributor's.
    assert names["/latest"].target == "plat.latest"
    assert "/acme:latest" in names and "/plat:latest" not in names


def test_RC_1_with_no_contributor_the_names_are_unchanged(node, monkeypatch):
    monkeypatch.setattr(host, "list_verbs", lambda dsn, *, site: [])
    reg = SkillRegistry()
    reg.register_skill(_skill("plat.latest", PLATFORM, []), mutating=False)
    monkeypatch.setattr(chat_tools, "_skill_registry", lambda: reg)
    promoted_verbs.reset_cache()
    assert {"/help", "/commands", "/latest"} <= set(_by_name())


# ---- RC-2 ------------------------------------------------------------------------------------


def test_RC_2_a_shared_contributed_name_runs_nothing_and_names_the_choices(node):
    names = _by_name()
    assert "/summary" not in names
    assert {"/acme:summary", "/beta:summary", "/site-a:summary"} <= set(names)
    out = command_catalog.dispatch("/summary", READER)
    assert out["ok"] is False
    assert node.ran == [] and node.verbs_ran == [], "an ambiguous name never runs a skill"
    for choice in ("/acme:summary", "/beta:summary", "/site-a:summary"):
        assert choice in out["text"]
    # Negative control: the namespaced form runs.
    assert command_catalog.dispatch("/acme:summary", READER)["ok"] is True
    assert node.ran == ["acme.summary"]


def test_RC_2_the_platform_name_runs_the_platform_command_not_the_contributors(node):
    assert command_catalog.dispatch("/latest", READER)["ok"] is True
    assert node.ran == ["plat.latest"]


# ---- RC-4 ------------------------------------------------------------------------------------


def test_RC_4_the_node_check_lists_every_collision_and_who_owns_each_name(node):
    from axiom.cli.doctor import CheckStatus, default_checks

    check = next(c for c in default_checks() if c.name == "Chat command names")
    result = check.fn()
    assert result.status is CheckStatus.WARNING
    found = {c["name"]: c for c in result.detail["collisions"]}
    assert set(found) >= {"/help", "/commands", "/latest", "/summary", "/send-to-cloud"}
    assert found["/latest"]["keeps"] == "plat.latest"
    assert found["/latest"]["owners"] == {"plat.latest": "/latest", "acme.latest": "/acme:latest"}
    assert found["/summary"]["keeps"] is None, "nobody keeps a name contributors share"
    assert found["/help"]["owners"]["site-a:help"] == "/site-a:help"
    assert "/latest" in result.summary or "collision" in result.summary
    assert "acme.latest" in (result.fix_hint or "")


def test_RC_4_a_node_with_no_collision_is_ok(node, monkeypatch):
    from axiom.cli.doctor import CheckStatus

    monkeypatch.setattr(host, "list_verbs", lambda dsn, *, site: [])
    reg = SkillRegistry()
    reg.register_skill(_skill("plat.latest", PLATFORM, []), mutating=False)
    monkeypatch.setattr(chat_tools, "_skill_registry", lambda: reg)
    promoted_verbs.reset_cache()
    assert command_catalog.check_command_names().status is CheckStatus.OK


def test_RC_4_the_node_check_says_how_to_rename_each_contributed_command(node):
    from axiom.cli.doctor import default_checks

    check = next(c for c in default_checks() if c.name == "Chat command names")
    fix = check.fn().fix_hint
    assert "rename `latest` to `acme-latest`" in fix and "acme.latest" in fix
    assert "rename `help` to `site-a-help`" in fix
    assert "plat-latest" not in fix, "the platform's own command is never told to move"


def test_RC_4_two_contributors_one_name_the_check_prints_the_setting_that_chooses(node):
    fix = command_catalog.check_command_names().fix_hint
    for choice in ("acme:summary", "beta:summary", "site-a:summary"):
        assert f"axi settings set chat.commands.prefer.summary {choice}" in fix
    # A platform name is never offered as a choice.
    assert "chat.commands.prefer.latest" not in fix and "chat.commands.prefer.help" not in fix


def test_RC_4_the_catalog_honours_the_operators_choice_and_the_other_keeps_its_namespaced_form(node):
    _Settings.values = {"chat.commands.prefer.summary": "beta:summary",
                        # Ignored: a platform command or skill keeps its name whatever is set.
                        "chat.commands.prefer.latest": "acme:latest",
                        "chat.commands.prefer.help": "site-a:help"}
    names = _by_name()
    assert names["/summary"].target == "beta.summary"
    assert {"/acme:summary", "/site-a:summary"} <= set(names) and "/beta:summary" not in names
    assert names["/latest"].target == "plat.latest" and names["/help"].kind == "chat"
    assert command_catalog.dispatch("/summary", READER)["ok"] is True
    assert node.ran == ["beta.summary"]
    found = {c["name"]: c for c in command_catalog.node_collisions()}
    assert found["/summary"]["keeps"] == "beta.summary"


def test_RC_4_the_namespace_separator_is_one_constant():
    assert command_menu.NAMESPACE_SEP == ":"
    assert command_menu.namespaced("acme.latest") == "acme:latest"
    assert command_menu.suggested_name("acme.latest") == "acme-latest"
    assert command_menu.suggested_name("site-a:latest") == "site-a-latest"


# ---- NS: the canonical name and the per-viewer alias ----------------------------------------


def test_NS_1_the_canonical_name_runs_and_is_what_the_result_records(node):
    out = command_catalog.dispatch("/latest", READER)
    assert out["ok"] is True and out["command"] == "/plat:latest", "the alias is never recorded"
    out = command_catalog.dispatch("/plat:latest", READER)
    assert out["ok"] is True and out["command"] == "/plat:latest"
    out = command_catalog.dispatch("/site-a:help", READER)
    assert out["ok"] is True and out["command"] == "/site-a:help"
    assert node.ran == ["plat.latest", "plat.latest"] and node.verbs_ran == ["help"]


def test_NS_1_the_served_entry_carries_its_canonical_name_and_namespace(node):
    entries = {c["name"]: c for c in command_catalog.build_catalog(READER)["commands"]}
    assert entries["/latest"]["canonical"] == "/plat:latest"
    assert entries["/latest"]["namespace"] == "plat"
    assert entries["/acme:latest"]["canonical"] == "/acme:latest"
    assert entries["/site-a:help"]["namespace"] == "site-a"
    assert entries["/help"]["canonical"] == "/help", "a platform command's canonical name is its own"


def test_NS_2_the_alias_is_granted_per_viewer(node, monkeypatch):
    reg = SkillRegistry()
    reg.register_skill(_skill("gamma.report", "gamma_ext.skills", [], allowed=("@*:local",)), mutating=False)
    reg.register_skill(_skill("delta.report", "delta_ext.skills", [], allowed=("@*:gate", "@*:local")),
                       mutating=False)
    monkeypatch.setattr(chat_tools, "_skill_registry", lambda: reg)
    reader = {c.name: c for c in command_catalog.commands_for(READER)}
    assert reader["/report"].canonical == "/delta:report", "the reader sees one report: it has the alias"
    operator = {c.name for c in command_catalog.commands_for("@op:local")}
    assert {"/gamma:report", "/delta:report"} <= operator and "/report" not in operator


def test_NS_4_completion_matches_the_name_part_and_labels_the_namespace(node):
    found = command_catalog.ghost("/lat", READER)["suggestions"]
    by_value = {s["value"]: s for s in found}
    assert {"/latest", "/acme:latest"} <= set(by_value)
    assert "plat" in by_value["/latest"]["description"] and "acme" in by_value["/acme:latest"]["description"]
    assert command_catalog.ghost("/plat:la", READER)["completion"] == "/plat:latest"


def test_NS_5_a_collision_withholds_only_the_alias(node):
    for canonical, ran in (("/acme:latest", "acme.latest"), ("/plat:latest", "plat.latest"),
                           ("/acme:summary", "acme.summary"), ("/beta:summary", "beta.summary")):
        node.ran.clear()
        assert command_catalog.dispatch(canonical, READER)["ok"] is True, canonical
        assert node.ran == [ran]
