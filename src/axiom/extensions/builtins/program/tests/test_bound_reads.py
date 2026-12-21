# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A bound install's program reads follow its binding (prd-program R34, ADR-207).

An install bound to a node holds no program of its own. Its ``program status`` used to read its
own empty data file and report "unfed", so a session on that install saw nothing of the node's
program. These tests prove the read goes to the node with the binding's key, answers with the
node's answer and names the node, and never falls back to this machine's file when the node
cannot answer. The node here is a small local HTTP server, so the real request is what is tested.
"""

from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from axiom.extensions.builtins.data_platform import read_target
from axiom.extensions.builtins.program.skills import changes, status
from axiom.infra.skills import SkillContext, SkillRegistry

KEY = "example-site-key"


class _Node:
    """A node's ``/program`` reads: records what it was asked, answers what it was told to."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.reply: tuple[int, dict] = (
            200,
            {"scope": "freshness", "freshness": {"state": "fresh"}},
        )
        node = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - the http.server name
                parts = urlparse(self.path)
                node.requests.append(
                    {
                        "path": parts.path,
                        "query": {k: v[0] for k, v in parse_qs(parts.query).items()},
                        "authorization": self.headers.get("authorization"),
                    }
                )
                code, body = node.reply
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *a):  # keep test output quiet
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def node():
    n = _Node()
    yield n
    n.stop()


@pytest.fixture
def bound(monkeypatch, node):
    """This install is bound to ``example-site`` at the local node, with a key."""
    target = read_target.ReadTarget(
        "binding", site="example-site", face_url=node.url, reason="test"
    )
    monkeypatch.setattr(read_target, "resolve_read_target", lambda: target)
    monkeypatch.setattr(read_target, "_key", lambda face_url: KEY)
    return target


def _ctx(tmp_path: Path, surface: str = "mcp") -> SkillContext:
    state = tmp_path / "state"
    (state / "program").mkdir(parents=True, exist_ok=True)
    return SkillContext(
        registry=SkillRegistry(),
        state_dir=state,
        logger=logging.getLogger("test.program.bound"),
        user_prompt=None,
        surface=surface,
    )


class TestStatusFollowsTheBinding:
    def test_PB1_a_bound_status_is_the_nodes_answer_and_names_the_node(self, bound, node, tmp_path):
        result = status.run({"scope": "freshness"}, _ctx(tmp_path))
        assert result.ok, result.errors
        assert result.value["freshness"]["state"] == "fresh"
        assert result.value["served_by"]["site"] == "example-site"
        assert result.value["served_by"]["via"] == "binding"

    def test_PB2_the_request_carries_the_bindings_key_and_only_the_declared_params(
        self, bound, node, tmp_path
    ):
        status.run({"scope": "person", "key": "@casey:example-org", "fmt": "brief"}, _ctx(tmp_path))
        (req,) = node.requests
        assert req["path"] == "/program/status"
        assert req["query"] == {"scope": "person", "key": "@casey:example-org", "fmt": "brief"}
        assert req["authorization"] == f"Bearer {KEY}"

    def test_PB3_a_node_refusal_is_the_answer_and_never_this_machines_file(
        self, bound, node, tmp_path
    ):
        node.reply = (403, {"detail": "this key may not read the program"})
        result = status.run({"scope": "freshness"}, _ctx(tmp_path))
        assert not result.ok
        assert "example-site" in " ".join(result.errors)
        assert "this key may not read the program" in " ".join(result.errors)

    def test_PB4_an_unreachable_node_is_a_refusal_naming_it_not_a_local_answer(
        self, bound, node, tmp_path
    ):
        node.stop()
        result = status.run({"scope": "freshness"}, _ctx(tmp_path))
        assert not result.ok
        assert "example-site" in " ".join(result.errors)
        assert "unfed" not in json.dumps(result.value or {})

    def test_PB5_a_node_that_does_not_serve_the_program_says_so(self, bound, node, tmp_path):
        node.reply = (404, {"detail": "Not Found"})
        result = status.run({"scope": "freshness"}, _ctx(tmp_path))
        assert not result.ok
        assert "does not serve" in " ".join(result.errors)


class TestChangesFollowTheBinding:
    def test_PB6_bound_changes_ask_the_node_for_the_principal_and_since(
        self, bound, node, tmp_path
    ):
        node.reply = (200, {"changes": [], "since": {"mode": "seq", "seq": 5}})
        result = changes.run({"principal": "@casey:example-org", "since": "5"}, _ctx(tmp_path))
        assert result.ok, result.errors
        (req,) = node.requests
        assert req["path"] == "/program/changes"
        assert req["query"] == {"principal": "@casey:example-org", "since": "5"}
        assert result.value["served_by"]["site"] == "example-site"

    def test_PB7_a_bound_read_never_advances_the_nodes_watermark(self, bound, node, tmp_path):
        result = changes.run(
            {"principal": "@casey:example-org", "advance": True}, _ctx(tmp_path, surface="cli")
        )
        assert not result.ok
        assert "watermark" in " ".join(result.errors)
        assert node.requests == []


class TestWhenNotToForward:
    def test_PB8_an_install_with_no_binding_reads_its_own_file_as_before(
        self, monkeypatch, node, tmp_path
    ):
        monkeypatch.setattr(
            read_target, "resolve_read_target", lambda: read_target.ReadTarget("medallion")
        )
        result = status.run({"scope": "freshness"}, _ctx(tmp_path))
        assert node.requests == []
        assert "served_by" not in (result.value or {})

    def test_PB9_a_file_named_on_the_cli_is_read_here_even_when_bound(self, bound, node, tmp_path):
        ctx = _ctx(tmp_path, surface="cli")
        named = tmp_path / "named.json"
        named.write_text("{}", encoding="utf-8")
        status.run({"scope": "freshness", "data": str(named)}, ctx)
        assert node.requests == []
