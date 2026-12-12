# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A work_repos org entry can name a read-only token FILE.

For an account the program's GitHub App is not (and must not be) installed
on, ``{"org": "...", "token_file": "<path>"}`` reads that account with a
fine-grained personal access token kept in a 0600 file. The settings carry
the path, never the token. Every name is invented; no network.
"""

from __future__ import annotations

import copy
import json
import logging
import os

import pytest

from axiom.extensions.builtins.program.model import validate_program
from axiom.extensions.builtins.program.skills import sync
from axiom.extensions.builtins.program.skills._github_app import (
    GitHubAppConfig,
    GitHubAppTokenProvider,
    GitHubRestClient,
    HttpResponse,
    TokenFileError,
    build_github_client,
)
from axiom.extensions.builtins.program.skills.sources import GitHubSource
from axiom.extensions.builtins.program.tests.conftest import GENERIC_PROGRAM
from axiom.infra.skills import SkillContext, SkillRegistry

TRACKER = "home-org/program-tracker"
SECRET = "github_pat_INVENTED_SECRET_VALUE"


class Transport:
    def __init__(self):
        self.calls: list[tuple[str, str, str]] = []

    def __call__(self, method, url, headers, body):
        path = url.split("://", 1)[1].split("/", 1)[1]
        self.calls.append((method, path, headers.get("Authorization", "")))
        if path.startswith("orgs/other-org/repos"):
            repos = [
                {"full_name": "other-org/svc", "owner": {"login": "other-org"}},
                {"full_name": "other-org/old", "owner": {"login": "other-org"}, "archived": True},
            ]
            return HttpResponse(200, {}, json.dumps(repos).encode())
        if path.startswith("repos/other-org/"):
            return HttpResponse(200, {}, b"[]")
        return HttpResponse(404)


def _token_file(tmp_path, mode=0o600, text=SECRET + "\n"):
    f = tmp_path / "tok"
    f.write_text(text, encoding="utf-8")
    os.chmod(f, mode)
    return f


def _client(transport, files):
    config = GitHubAppConfig.from_raw({"app_id": 1, "installation_id": 100, "credential": "k"})
    tokens = GitHubAppTokenProvider(config, key_loader=lambda: "unused", transport=transport)
    return GitHubRestClient(repo=TRACKER, tokens=tokens, transport=transport, token_files=files)


class TestReadingWithATokenFile:
    def test_work_items_use_the_file_token_and_never_the_app(self, tmp_path):
        t = Transport()
        client = _client(t, {"other-org": str(_token_file(tmp_path))})
        assert client.work_items("other-org/svc", None) == []
        assert [a for _, _, a in t.calls] == [f"Bearer {SECRET}"]
        assert not any(p.startswith("app/") for _, p, _ in t.calls)

    def test_org_repos_list_the_org_with_the_token(self, tmp_path):
        t = Transport()
        client = _client(t, {"other-org": str(_token_file(tmp_path))})
        names = [r["full_name"] for r in client.org_repos("other-org")]
        assert names == ["other-org/svc", "other-org/old"]
        assert all(m == "GET" for m, _, _ in t.calls)  # read-only use

    def test_the_account_name_match_ignores_case(self, tmp_path):
        t = Transport()
        client = _client(t, {"Other-Org": str(_token_file(tmp_path))})
        client.work_items("other-org/svc", None)
        assert t.calls[0][2] == f"Bearer {SECRET}"

    def test_the_file_is_reread_each_time(self, tmp_path):
        t = Transport()
        f = _token_file(tmp_path)
        client = _client(t, {"other-org": str(f)})
        client.work_items("other-org/svc", None)
        f.write_text("rotated\n")
        client.work_items("other-org/svc", None)
        assert [a for _, _, a in t.calls] == [f"Bearer {SECRET}", "Bearer rotated"]

    def test_home_account_still_uses_the_app(self, tmp_path):
        t = Transport()
        client = _client(t, {"other-org": str(_token_file(tmp_path))})
        client._tokens_for("home-org")
        assert client._tokens_for("home-org") is client._tokens


class TestRefusals:
    def test_a_file_others_can_read_is_refused(self, tmp_path):
        client = _client(Transport(), {"other-org": str(_token_file(tmp_path, mode=0o644))})
        with pytest.raises(TokenFileError) as raised:
            client.work_items("other-org/svc", None)
        assert "0600" in str(raised.value)
        assert SECRET not in str(raised.value)

    def test_a_missing_file_says_which_path(self, tmp_path):
        missing = tmp_path / "nope"
        client = _client(Transport(), {"other-org": str(missing)})
        with pytest.raises(TokenFileError) as raised:
            client.org_repos("other-org")
        assert str(missing) in str(raised.value)

    def test_an_empty_file_is_refused(self, tmp_path):
        client = _client(Transport(), {"other-org": str(_token_file(tmp_path, text="\n"))})
        with pytest.raises(TokenFileError, match="empty"):
            client.work_items("other-org/svc", None)

    def test_tilde_expands(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        _token_file(tmp_path)
        t = Transport()
        client = _client(t, {"other-org": "~/tok"})
        client.work_items("other-org/svc", None)
        assert t.calls[0][2] == f"Bearer {SECRET}"


class TestSettingsShape:
    def _program(self, entry):
        raw = copy.deepcopy(GENERIC_PROGRAM)
        raw["program"]["work_repos"] = [entry]
        return raw

    def test_a_path_is_valid(self):
        assert validate_program(self._program({"org": "o", "token_file": "~/.config/axiom/t"})) == []

    def test_a_non_string_is_invalid(self):
        errors = validate_program(self._program({"org": "o", "token_file": 5}))
        assert any("work_repos[0].token_file" in e for e in errors)

    def test_a_token_value_is_refused_and_not_echoed(self):
        errors = validate_program(self._program({"org": "o", "token_file": SECRET}))
        assert any("path" in e and "work_repos[0].token_file" in e for e in errors)
        assert not any(SECRET in e for e in errors)

    def test_a_string_entry_cannot_carry_one(self):
        errors = validate_program(self._program({"org": "o", "token_file": ""}))
        assert any("token_file" in e for e in errors)


class TestWiring:
    def test_the_client_is_built_with_the_declared_files(self, tmp_path):
        program = {
            "github_app": {"app_id": 1, "installation_id": 100, "credential": "k"},
            "work_repos": [{"org": "other-org", "token_file": str(_token_file(tmp_path))}, "x/y"],
        }
        t = Transport()
        client = build_github_client(program, tmp_path, repo=TRACKER, transport=t)
        client.work_items("other-org/svc", None)
        assert t.calls[0][2] == f"Bearer {SECRET}"


class Client:
    def __init__(self):
        self.read = []

    ping = whoami = project_readable = lambda self: True  # noqa: E731

    def issues(self, since):
        return []

    def merge_requests(self, since):
        return []

    def commits(self, host, repo):
        return None

    def issue_readable(self, ref):
        return True

    def org_repos(self, org):
        raise TokenFileError("the token file /x/y must be mode 0600")

    def work_items(self, repo, since):
        self.read.append(repo)
        return []


def test_an_unusable_token_file_is_a_finding_and_the_sync_goes_on(tmp_path):
    state = tmp_path / "state"
    (state / "program").mkdir(parents=True)
    raw = copy.deepcopy(GENERIC_PROGRAM)
    raw["program"].pop("children", None)
    raw["program"].update(
        {
            "tracker": {"kind": "github", "host": "github.com", "repo": TRACKER},
            "feeders": ["github"],
            "work_repos": [{"org": "other-org", "token_file": "/x/y"}],
        }
    )
    (state / "program" / "data.json").write_text(json.dumps(raw), encoding="utf-8")
    ctx = SkillContext(
        registry=SkillRegistry(), state_dir=state, logger=logging.getLogger("t"), user_prompt=None, surface="cli"
    )
    source = GitHubSource(
        state / "program" / "data.json",
        client=Client(),
        state_dir=state,
        link_checker=type("LC", (), {"issue_readable": lambda s, r: True, "url_resolves": lambda s, u: True})(),
        lineage=lambda params: None,
    )
    result = sync.run({"_sources": [source]}, ctx)
    assert result.ok, result.errors
    saved = json.loads((state / "program" / "data.json").read_text())
    found = [f for f in saved["capture"]["findings"] if f["kind"] == "org_token_unusable"]
    assert [f["subject"] for f in found] == ["other-org"]
    assert "0600" in found[0]["detail"]
