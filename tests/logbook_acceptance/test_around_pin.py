# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
# ruff: noqa: F811

"""Keep as evidence (ADR-292 D1): pinning rows from "what was happening" to an entry.

The rows become one hashed attachment on a supplement, naming the source, the query and the time
fetched. Nothing else is copied: the entry itself is untouched and the rows are in no other store.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("fastapi")

from axiom.attest import verify as verify_lib  # noqa: E402
from axiom.extensions.builtins.attest import attachments, roles, service  # noqa: E402
from axiom.extensions.builtins.attest.skills import around, bind_default  # noqa: E402
from axiom.extensions.builtins.attest.tests.test_signing import SITE  # noqa: E402
from axiom.extensions.builtins.log import sources  # noqa: E402
from axiom.infra.principal import PrincipalContext  # noqa: E402
from axiom.infra.skills import SkillContext  # noqa: E402

from .test_around_remember import Fake, row  # noqa: E402
from .test_plain import PLAIN, SIGNED, logs, world, write  # noqa: E402,F401

ME = "@op1:site-a"


@pytest.fixture
def seam():
    held = sources.snapshot()
    sources.clear()
    yield
    sources.restore(held)


def ctx(state):
    return SkillContext(
        registry=bind_default(), state_dir=state, logger=logging.getLogger("test.pin"),
        principal=PrincipalContext(handle=ME, posture="sso", assured=True), surface="cli",
    )  # fmt: skip


def entry_time(rec):
    at = datetime.fromisoformat(str(rec["occurred_at"]).replace("Z", "+00:00"))
    return at if at.tzinfo else at.replace(tzinfo=UTC)


@pytest.fixture
def pinned(world, logs, seam, tmp_path):  # noqa: F811
    roles.grant(ME, SITE, "operator", by=ME, state_dir=tmp_path)
    entry = write()
    at = entry_time(entry)
    sources.register(Fake("a", rows=[row(at + timedelta(minutes=1), "valve stuck", source="a"),
                                     row(at + timedelta(minutes=2), "valve freed", source="a")]))
    result = around.pin({"attestation_id": entry["attestation_id"], "source": "a"}, ctx(tmp_path))
    return entry, result


def test_lar_c1_pinned_rows_are_one_hashed_attachment_naming_source_query_and_fetch_time(pinned):
    """LOG-AR-C1: the supplement's sealed record names the blob by hash; the blob says the rest."""
    entry, result = pinned
    assert result.ok, result.errors
    rec = result.value["record"]
    [ref] = attachments.refs_of(rec)
    assert rec["kind"] == "supplement" and rec["target"] == entry["attestation_id"]
    assert ref["media_type"] == "application/json"
    doc = json.loads(attachments.read(SITE, ref["sha256"]))
    assert doc["source"] == "a" and doc["fetched_at"] and doc["query"]["window"]["start"]
    assert [r["line"] for r in doc["rows"]] == ["valve stuck", "valve freed"]
    assert verify_lib.chain(SITE, PLAIN).ok


def test_lar_c2_nothing_else_is_copied(pinned):
    """LOG-AR-C2: the rows are in the blob only; not in either record, and the entry is untouched."""
    entry, result = pinned
    assert "valve stuck" not in json.dumps(result.value["record"], default=str)
    stored = service.record(entry["attestation_id"])
    assert "valve stuck" not in json.dumps(stored, default=str) and "evidence" not in stored


def test_lar_c3_a_reader_with_no_rows_to_keep_pins_nothing(world, logs, seam, tmp_path):  # noqa: F811
    """LOG-AR-C3: an empty window is refused in words; no supplement is written."""
    roles.grant(ME, SITE, "operator", by=ME, state_dir=tmp_path)
    entry = write()
    sources.register(Fake("a"))
    before = len(service.records(SITE, PLAIN))
    result = around.pin({"attestation_id": entry["attestation_id"], "source": "a"}, ctx(tmp_path))
    assert not result.ok and "no rows" in result.errors[0]
    assert len(service.records(SITE, PLAIN)) == before


def test_lar_c4_pinning_chosen_rows_keeps_only_those_rows(world, logs, seam, tmp_path):  # noqa: F811
    """LOG-AR-C4: rows are numbered from 1; the blob holds the chosen ones and a bad number is refused."""
    roles.grant(ME, SITE, "operator", by=ME, state_dir=tmp_path)
    entry = write()
    at = entry_time(entry)
    sources.register(Fake("a", rows=[row(at + timedelta(minutes=1), "first", source="a"),
                                     row(at + timedelta(minutes=2), "second", source="a")]))
    before = len(service.records(SITE, PLAIN))
    bad = around.pin({"attestation_id": entry["attestation_id"], "source": "a", "rows": [3]}, ctx(tmp_path))
    assert not bad.ok and "numbered 1 to 2" in bad.errors[0]
    assert len(service.records(SITE, PLAIN)) == before
    result = around.pin({"attestation_id": entry["attestation_id"], "source": "a", "rows": [2]}, ctx(tmp_path))
    assert result.ok, result.errors
    [ref] = attachments.refs_of(result.value["record"])
    assert [r["line"] for r in json.loads(attachments.read(SITE, ref["sha256"]))["rows"]] == ["second"]


def test_lar_c5_on_a_signed_log_pinning_leaves_a_draft_for_the_person_to_sign(world, logs, seam, tmp_path):  # noqa: F811
    """LOG-AR-C5: a signed log takes no write from pin itself; the rows ride a supplement draft."""
    roles.grant(ME, SITE, "operator", by=ME, state_dir=tmp_path)
    c = SkillContext(
        registry=bind_default(), state_dir=tmp_path, logger=logging.getLogger("test.pin"),
        principal=PrincipalContext(handle=ME, posture="sso", assured=True), surface="cli",
        user_prompt=lambda _text: "sign",
    )  # fmt: skip
    made = c.registry.invoke("attest.new", {
        "site": SITE, "logbook": SIGNED, "type": "NOTE", "meaning": "authored", "title": "walk",
        "fields": ["text=pump room walked down"]}, c)  # fmt: skip
    assert made.ok, made.errors
    entry = service.records(SITE, SIGNED)[0]
    at = entry_time(entry)
    sources.register(Fake("a", rows=[row(at + timedelta(minutes=1), "valve stuck", source="a")]))
    before = len(service.records(SITE, SIGNED))
    result = around.pin({"attestation_id": entry["attestation_id"], "source": "a"}, ctx(tmp_path))
    assert result.ok, result.errors
    assert result.value["signed"] is False and result.value["draft_id"]
    assert len(service.records(SITE, SIGNED)) == before
    assert result.value["attachment"]["name"] == "around-a.json"
