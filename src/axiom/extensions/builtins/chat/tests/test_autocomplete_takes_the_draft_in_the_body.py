# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Autocomplete takes the draft in the request body, and never rejects or logs it.

What a person is typing is not theirs to lose to a URL log, and a long message is not an error
(spec-chat-command-catalog-and-predicted-cards.md, "Ghost text"):

- SG-1 ``POST /chat/suggest`` takes ``{prefix, conversation_id?, view?}`` in the body and answers
  what the ``GET`` answers, under the same reader and site rules.
- SG-2 A draft up to ``command_catalog.GHOST_DRAFT_MAX_CHARS`` is accepted on both verbs; the node
  reads only the bounded tail (``GHOST_TAIL_CHARS``) and never walks the rest. Beyond the cap it is
  a 413 that never repeats the draft.
- SG-3 The ``GET`` stays for older web apps, deprecated, without a length error, ``no-store``.
- SG-4 No log line, trace or error message carries the draft: on success, on a refusal, on a
  malformed body, or when the engine fails.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI

from axiom.extensions.builtins.chat import command_catalog, completion

# The node, the gated client and the two fixtures a follow-up needs are the catalog's own.
from .test_a_promoted_verb_is_a_named_tool_and_a_slash_command import (  # noqa: F401 - fixtures
    SITE,
    _client,
    _send,
    no_model,
    node,
    web_command,
)

URL = "/api/v1/chat/suggest"
MARKER = "zqxMARKERqxz"


@pytest.fixture
def client(node, monkeypatch):  # noqa: F811 - the fixture, by its name
    monkeypatch.setenv("AXIOM_SITE_TZ", "Pacific/Auckland")
    monkeypatch.setattr(command_catalog, "_now", lambda: datetime(2026, 12, 4, 15, 0, tzinfo=UTC))
    return _client("@reader:gate", SITE)


def _ask(client, verb, prefix, **extra):
    if verb == "GET":
        return client.get(URL, params={"prefix": prefix, **extra})
    return client.post(URL, json={"prefix": prefix, **extra})


# ---- SG-1 ------------------------------------------------------------------------------------


@pytest.mark.parametrize("prefix", ["/ri", "/rise_by_day ", "/their", "hello there", ""])
def test_SG_1_the_post_answers_what_the_get_answers(client, prefix):
    posted = client.post(URL, json={"prefix": prefix})
    assert posted.status_code == 200, posted.text
    assert posted.json() == client.get(URL, params={"prefix": prefix}).json()


def test_SG_1_the_post_completes_a_command_and_its_next_argument(client):
    named = client.post(URL, json={"prefix": "/ri"}).json()
    assert (named["ghost"], named["completion"]) == ("se_by_day", "/rise_by_day")
    assert client.post(URL, json={"prefix": "/rise_by_day "}).json()["ghost"] == "2026-12-05"


def test_SG_1_the_post_holds_the_gets_reader_and_site_rules(node, no_model, web_command):  # noqa: F811
    mine = _client("@reader:gate", SITE)
    cid, _frames = _send(mine, "/ping")
    body = {"prefix": "", "conversation_id": cid}
    after = mine.post(URL, json=body).json()
    assert after["completion"] == "/rise_by_day 2026-11-01" and after["source"] == "follow-up"
    other = _client("@someone:gate", SITE).post(URL, json=body).json()
    assert other["completion"] == "", "another reader's conversation offers nothing"
    elsewhere = _client("@reader:gate", "site-b").post(URL, json=body).json()
    assert elsewhere["completion"] == "", "a conversation of another site offers nothing"
    assert mine.post(URL, json={"prefix": "/their"}).json()["ghost"] == "", "nor another site's verb"


def test_SG_1_the_post_takes_the_view_as_an_object(client, monkeypatch):
    seen = []
    real = command_catalog.ghost

    def spy(prefix, principal, **kw):
        seen.append(kw.get("view"))
        return real(prefix, principal, **kw)

    monkeypatch.setattr(command_catalog, "ghost", spy)
    assert client.post(URL, json={"prefix": "/ri", "view": {"surface": "chart"}}).status_code == 200
    assert seen == [{"surface": "chart"}]


# ---- SG-2 ------------------------------------------------------------------------------------


@pytest.fixture
def work(monkeypatch):
    """What the engine was handed, and how often the reader's catalog was built."""
    lines, catalogs = [], []
    real_suggest, real_commands = completion.suggest, command_catalog.commands_for

    def suggest(line, *a, **kw):
        lines.append(line)
        return real_suggest(line, *a, **kw)

    def commands_for(*a, **kw):
        catalogs.append(1)
        return real_commands(*a, **kw)

    monkeypatch.setattr(completion, "suggest", suggest)
    monkeypatch.setattr(command_catalog, "commands_for", commands_for)
    return lines, catalogs


LONG = ("A paragraph about the rig, with a /path in it.\n\n" * 500)[:20_000]


@pytest.mark.parametrize("verb", ["GET", "POST"])
@pytest.mark.parametrize("draft", [LONG, LONG[:-3] + "/ri", "/ri" + "x" * 19_997],
                         ids=["prose", "ends-like-a-command", "one-long-line"])
def test_SG_2_a_20000_character_draft_is_answered_not_refused_and_costs_no_more(client, work, verb, draft):
    lines, catalogs = work
    assert len(draft) == 20_000
    r = _ask(client, verb, draft)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["ghost"], body["completion"], body["suggestions"]) == ("", "", [])
    assert len(body["prefix"]) <= command_catalog.GHOST_TAIL_CHARS, "the answer echoes the tail it kept"
    assert lines == [] and catalogs == [], "a draft too long to be a command line is never walked"


@pytest.mark.parametrize("verb", ["GET", "POST"])
def test_SG_2_the_bound_is_the_longest_line_that_was_ever_answered(client, work, verb):
    lines, _catalogs = work
    longest = "/rise_by_day " + "x" * (command_catalog.GHOST_LINE_MAX - len("/rise_by_day "))
    assert _ask(client, verb, longest).status_code == 200
    assert lines == [longest], "a line of the old limit is still read whole"
    assert _ask(client, verb, longest + "y").status_code == 200
    assert lines == [longest], "one character more is too long to complete, and is not an error"
    assert command_catalog.GHOST_TAIL_CHARS == command_catalog.GHOST_LINE_MAX + 1
    assert command_catalog.ghost_tail("a" * 9_000 + "tail") == ("a" * 9_000 + "tail")[-command_catalog.GHOST_TAIL_CHARS:]
    assert command_catalog.ghost_tail("/short") == "/short"


# ---- SG-3 ------------------------------------------------------------------------------------


def test_SG_3_the_get_stays_deprecated_never_422_and_is_not_stored(client):
    assert client.get(URL, params={"prefix": "/ri"}).json()["completion"] == "/rise_by_day"
    long = client.get(URL, params={"prefix": "x" * 501})
    assert long.status_code == 200, "the old 500-character limit refused this with a 422"
    for r in (long, client.get(URL, params={"prefix": "/ri"}), client.post(URL, json={"prefix": "/ri"})):
        assert r.headers["cache-control"] == "no-store"
    paths = client.app.openapi()["paths"][URL]
    assert paths["get"].get("deprecated") is True
    assert not paths["post"].get("deprecated")
    assert "prefix" in paths["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]


# ---- SG-4 ------------------------------------------------------------------------------------


@pytest.fixture
def logs(caplog):
    caplog.set_level(logging.DEBUG)

    def text():
        # Everything the node's process logged. The test client's own request line (its ``http*`` logger) is
        # the caller's log, not the node's.
        return "\n".join(f"{r.name} {r.getMessage()} {r.__dict__}" for r in caplog.records
                         if not r.name.startswith("http"))

    return text


@pytest.mark.parametrize("verb", ["GET", "POST"])
@pytest.mark.parametrize("draft", [f"/{MARKER}", f"/rise_by_day {MARKER}", f"prose {MARKER}", MARKER * 2_000],
                         ids=["command", "argument", "prose", "long"])
def test_SG_4_an_answered_request_logs_no_draft(client, logs, verb, draft):
    assert _ask(client, verb, draft, view='{"note": "x"}' if verb == "GET" else {"note": "x"}).status_code == 200
    assert MARKER not in logs()


@pytest.mark.parametrize("verb", ["GET", "POST"])
@pytest.mark.parametrize("where", ["engine", "catalog"])
def test_SG_4_a_failed_suggestion_says_so_without_the_draft(client, logs, monkeypatch, verb, where):
    def broken(*a, **kw):
        raise RuntimeError(f"could not read {a[0] if a else ''} {MARKER}")

    if where == "engine":
        monkeypatch.setattr(completion, "_from_catalog", broken)
    else:
        monkeypatch.setattr(command_catalog, "commands_for", broken)
    r = _ask(client, verb, f"/{MARKER}")
    assert r.status_code == (200 if where == "engine" else 503)
    assert MARKER not in logs()
    if where == "catalog":
        assert MARKER not in r.text and "RuntimeError" in r.text, "the reason is the error's kind"
        assert "RuntimeError" in logs()


@pytest.mark.parametrize("raw", [
    b'{"prefix": "' + MARKER.encode(),                 # cut off: not JSON
    ('{"prefix": ["%s"]}' % MARKER).encode(),          # a prefix that is not text
    ('["%s"]' % MARKER).encode(),                      # not an object
    ('{"prefix": "/ri", "conversation_id": {"%s": 1}}' % MARKER).encode(),
], ids=["cut-off", "prefix-not-text", "not-an-object", "conversation-not-text"])
def test_SG_4_a_malformed_body_is_refused_without_echoing_it(client, logs, raw):
    r = client.post(URL, content=raw, headers={"content-type": "application/json"})
    assert r.status_code == 422
    assert MARKER not in r.text, "the refusal never repeats the offending value"
    assert MARKER not in logs()


@pytest.mark.parametrize("verb", ["GET", "POST"])
def test_SG_4_a_refused_request_logs_the_route_never_the_draft(logs, verb):
    """The node's own refusal line and request line (``http.middleware``) name the path alone."""
    from fastapi import APIRouter

    from axiom.extensions.builtins.chat import api
    from axiom.extensions.builtins.http.middleware import AuthzDecision, MiddlewareConfig, install_middleware

    router = APIRouter(prefix="/api/v1")
    api.register_routes(router, subpath="/chat")
    app = FastAPI()
    app.include_router(router)
    install_middleware(app, MiddlewareConfig(authz=lambda request: AuthzDecision(False, "no credential")))
    from fastapi.testclient import TestClient

    r = _ask(TestClient(app), verb, f"/{MARKER}")
    assert r.status_code in (401, 403), r.text
    assert MARKER not in r.text
    recorded = logs()
    assert "request refused" in recorded and URL in recorded
    assert MARKER not in recorded


# ---- the cap (owner decision, 2026-12-16) -----------------------------------------------------


@pytest.fixture
def cap(verb, monkeypatch):
    """The cap this verb is tested at: the real one in a body. No client can put 100,000
    characters in a URL (the test client stops at 64 KiB of query), so the ``GET`` is held to the
    same rule at a cap a URL can carry."""
    assert command_catalog.GHOST_DRAFT_MAX_CHARS == 100_000
    if verb == "GET":
        monkeypatch.setattr(command_catalog, "GHOST_DRAFT_MAX_CHARS", 30_000)
    return command_catalog.GHOST_DRAFT_MAX_CHARS


@pytest.mark.parametrize("verb", ["GET", "POST"])
def test_SG_2_a_draft_up_to_the_cap_is_accepted_and_trimmed(client, work, verb, cap):
    lines, catalogs = work
    r = _ask(client, verb, ("x" if verb == "GET" else "é") * cap)  # the body's: two bytes a character
    assert r.status_code == 200, r.text[:200]
    assert r.json()["ghost"] == "" and len(r.json()["prefix"]) == command_catalog.GHOST_TAIL_CHARS
    assert lines == [] and catalogs == []


@pytest.mark.parametrize("verb", ["GET", "POST"])
def test_SG_2_SG_4_a_draft_over_the_cap_is_a_413_that_never_repeats_it(client, work, logs, verb, cap):
    lines, catalogs = work
    over = (MARKER * (cap // len(MARKER) + 1))
    assert len(over) > cap
    r = _ask(client, verb, over)
    assert r.status_code == 413
    assert MARKER not in r.text and str(cap) in r.text, "the refusal names the limit, never the draft"
    assert r.headers["cache-control"] == "no-store"
    assert MARKER not in logs()
    assert lines == [] and catalogs == [], "refused before anything is read"


def test_SG_2_SG_4_a_body_over_the_byte_bound_is_a_413_before_it_is_parsed(client, logs, monkeypatch):
    import json as _json

    api = command_catalog

    assert api.GHOST_BODY_MAX_BYTES >= 4 * command_catalog.GHOST_DRAFT_MAX_CHARS, "the cap's worth of any text fits"
    parsed = []
    real = _json.loads
    monkeypatch.setattr(_json, "loads", lambda *a, **kw: (parsed.append(1), real(*a, **kw))[1])
    raw = ('{"prefix": "/ri", "view": {"note": "%s"}}' % (MARKER * (api.GHOST_BODY_MAX_BYTES // len(MARKER) + 1))).encode()
    r = client.post(URL, content=raw, headers={"content-type": "application/json"})
    assert r.status_code == 413
    assert MARKER not in r.text and MARKER not in logs()
    assert parsed == [], "an oversized body is refused by its size, not parsed"
