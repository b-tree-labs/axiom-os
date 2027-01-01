# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Work repositories in more than one GitHub account.

One GitHub App, one installation per account. The tracker's installation is
``github_app.installation_id``; any other account's comes from
``github_app.installations[<account>]`` or is looked up on the account. An
account the App is not installed on is an ``org_not_installed`` finding, and
the rest of the sync goes on. Every name is invented; no network.
"""

from __future__ import annotations

import copy
import json
import logging

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from axiom.extensions.builtins.program.model import validate_program
from axiom.extensions.builtins.program.skills import sync
from axiom.extensions.builtins.program.skills._github_app import (
    AppNotInstalledError,
    GitHubAppConfig,
    GitHubAppTokenProvider,
    GitHubRestClient,
    HttpResponse,
)
from axiom.extensions.builtins.program.skills.sources import GitHubSource
from axiom.extensions.builtins.program.tests.conftest import GENERIC_PROGRAM
from axiom.infra.skills import SkillContext, SkillRegistry

TRACKER = "home-org/program-tracker"


@pytest.fixture(scope="module")
def pem():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


class Transport:
    """Mints a token named after the installation, and answers reads only
    for the account that installation covers."""

    def __init__(self, installed: dict[str, str]):
        self.installed = installed  # account -> installation id
        self.calls: list[tuple[str, str, str]] = []

    def __call__(self, method, url, headers, body):
        path = url.split("://", 1)[1].split("/", 1)[1]
        token = headers.get("Authorization", "")
        self.calls.append((method, path, token))
        if method == "POST" and path.startswith("app/installations/"):
            install = path.split("/")[2]
            return HttpResponse(
                201,
                {},
                json.dumps(
                    {"token": f"tok-{install}", "expires_at": "2099-01-01T00:00:00Z"}
                ).encode(),
            )
        for prefix in ("orgs/", "users/"):
            if method == "GET" and path.startswith(prefix) and path.endswith("/installation"):
                account = path.split("/")[1]
                if account in self.installed:
                    return HttpResponse(
                        200, {}, json.dumps({"id": int(self.installed[account])}).encode()
                    )
                return HttpResponse(404)
        if path.startswith("installation/repositories"):
            install = token.rsplit("tok-", 1)[-1]
            account = next(a for a, i in self.installed.items() if i == install)
            repos = [{"full_name": f"{account}/svc", "owner": {"login": account}}]
            return HttpResponse(200, {}, json.dumps({"repositories": repos}).encode())
        if path.startswith("repos/"):
            account = path.split("/")[1]
            if token.endswith(f"tok-{self.installed.get(account, '-')}"):
                return HttpResponse(200, {}, b"[]")
            return HttpResponse(404)
        return HttpResponse(404)


def _client(pem, transport, **app):
    config = GitHubAppConfig.from_raw(
        {"app_id": 1, "installation_id": 100, "credential": "k", **app}
    )
    tokens = GitHubAppTokenProvider(config, key_loader=lambda: pem, transport=transport)
    return GitHubRestClient(repo=TRACKER, tokens=tokens, transport=transport)


class TestPerAccountInstallations:
    def test_a_declared_installation_reads_its_account(self, pem):
        t = Transport({"home-org": "100", "second-org": "200"})
        client = _client(pem, t, installations={"second-org": 200})
        assert client.work_items("second-org/svc", None) == []
        assert any(p == "app/installations/200/access_tokens" for _, p, _ in t.calls)
        assert not any(p.endswith("/installation") for _, p, _ in t.calls)  # no lookup needed

    def test_an_undeclared_account_is_looked_up(self, pem):
        t = Transport({"home-org": "100", "second-org": "300"})
        client = _client(pem, t)
        assert [r["full_name"] for r in client.org_repos("second-org")] == ["second-org/svc"]
        assert ("GET", "orgs/second-org/installation") in {(m, p) for m, p, _ in t.calls}

    def test_the_tracker_account_uses_the_tracker_installation(self, pem):
        t = Transport({"home-org": "100"})
        client = _client(pem, t)
        assert [r["full_name"] for r in client.org_repos("home-org")] == ["home-org/svc"]
        assert not any(p.endswith("/installation") for _, p, _ in t.calls)

    def test_an_account_without_the_app_says_so(self, pem):
        t = Transport({"home-org": "100"})
        client = _client(pem, t)
        with pytest.raises(AppNotInstalledError) as raised:
            client.org_repos("absent-org")
        assert raised.value.account == "absent-org"
        with pytest.raises(AppNotInstalledError):
            client.work_items("absent-org/svc", None)

    def test_installations_shape_is_checked(self):
        raw = copy.deepcopy(GENERIC_PROGRAM)
        raw["program"]["github_app"] = {
            "app_id": 1,
            "installation_id": 2,
            "credential": "k",
            "installations": {"second-org": "not-a-number"},
        }
        assert any("github_app.installations" in e for e in validate_program(raw))
        raw["program"]["github_app"]["installations"] = {"second-org": 200}
        assert validate_program(raw) == []


# ---------------------------------------------------------------------------
# The feeder degrades: one account missing never stops the sync
# ---------------------------------------------------------------------------


class TwoOrgClient:
    def __init__(self):
        self.read = []

    def ping(self):
        return True

    def whoami(self):
        return "app:1"

    def project_readable(self):
        return True

    def issues(self, since):
        return []

    def merge_requests(self, since):
        return []

    def commits(self, host, repo):
        return None

    def issue_readable(self, ref):
        return True

    def org_repos(self, org):
        if org == "absent-org":
            raise AppNotInstalledError(org)
        return [{"full_name": f"{org}/svc", "archived": False, "topics": []}]

    def work_items(self, repo, since):
        if repo.startswith("absent-org/"):
            raise AppNotInstalledError("absent-org")
        self.read.append(repo)
        return []


@pytest.fixture
def node(tmp_path):
    state = tmp_path / "state"
    (state / "program").mkdir(parents=True)
    raw = copy.deepcopy(GENERIC_PROGRAM)
    raw["program"].pop("children", None)
    raw["program"].update(
        {
            "tracker": {"kind": "github", "host": "github.com", "repo": TRACKER},
            "feeders": ["github"],
            "work_repos": [{"org": "home-org"}, {"org": "absent-org"}, "absent-org/named"],
        }
    )
    (state / "program" / "data.json").write_text(json.dumps(raw), encoding="utf-8")
    return SkillContext(
        registry=SkillRegistry(),
        state_dir=state,
        logger=logging.getLogger("t"),
        user_prompt=None,
        surface="cli",
    )


def test_an_uninstalled_account_is_a_finding_and_the_rest_is_read(node):
    client = TwoOrgClient()
    source = GitHubSource(
        node.state_dir / "program" / "data.json",
        client=client,
        state_dir=node.state_dir,
        link_checker=type(
            "LC", (), {"issue_readable": lambda s, r: True, "url_resolves": lambda s, u: True}
        )(),
        lineage=lambda params: None,
    )
    result = sync.run({"_sources": [source]}, node)
    assert result.ok, result.errors
    assert client.read == ["home-org/svc"]
    raw = json.loads((node.state_dir / "program" / "data.json").read_text())
    missing = [f for f in raw["capture"]["findings"] if f["kind"] == "org_not_installed"]
    assert [f["subject"] for f in missing] == ["absent-org"]
    assert "installations" in missing[0]["detail"]
