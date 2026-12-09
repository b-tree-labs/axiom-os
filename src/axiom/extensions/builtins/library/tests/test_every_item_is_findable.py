# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Every filed item can be found, and an index that cannot run says so.

A collection of a slide deck, a write-up, two tables and five plots was filed and
a chat question about its subject cited none of them. The text items sat
"pending" forever because the retrieval store's role could not change its schema
and that was swallowed as "no store"; the plots were "not a text format" and were
never indexed at all, not even by name.

Acceptance rows (tagged in each test):

- IDX-A1: every item is indexed with its title, file name, collection, folder
  labels and description as text, even when its body has none: a picture with
  nothing else is still found by its name and its collection.
- IDX-A2: a picture's reason never says "not a text format": when nothing read
  words from it, the reason the image reader gives (or "no visual parser") is kept.
- IDX-A3: what a visual parser reads from a picture (its text sections) is indexed
  as chunks of the item.
- IDX-A4: pictures inside a slide deck are extracted as members, so a visual parser
  reads them; when none was read the item says how many, and why.
- IDX-A5: a confirmed label is carried onto the chunks of an item indexed by name.
- BLK-A1: no store configured: the item is ``blocked`` (not "pending", which the
  web app shows as "Reading…"), the reason says no store is configured.
- BLK-A2: a store that refuses a schema change (a read-only role): ``blocked``,
  the reason names the read-only role and carries the remedy the refusal names.
- BLK-A3: the indexed stage of a blocked item is ``blocked`` and the job is done.
- BLK-A4: once the store works, blocked items are indexed by the next upload, and
  by the periodic pass, with no restart.
- SITE-A1: a handle whose context is not a configured site (a sign-in authority)
  files on the home site, into the corpus chat reads, and the access words name
  the site, never the authority.
- SITE-A2: a handle naming a configured tenant still files as that tenant.
- SITE-A3: items filed under an authority as if it were a site are moved to the
  home site and its corpus by the repair pass (dry run first), and re-indexed there.
"""

from __future__ import annotations

import io

import pytest

from axiom.extensions.builtins.library import contrib, pipeline, resite
from axiom.extensions.builtins.library import store as lib_store
from axiom.extensions.builtins.library.extract import registry
from axiom.extensions.builtins.library.extract.contract import ExtractionResult, TextSection, manifest_from_dict
from axiom.extensions.builtins.library.extract.routes import clear_routes
from axiom.extensions.builtins.library.tests.test_library_upload import ALICE, _up, item_id_path

API = "/api/v1/library"
#: A person signed in through a web gate: the handle's context is the sign-in authority.
GATED = {"x-test-principal": "@carol:signin-authority"}


@pytest.fixture(autouse=True)
def _pipeline(monkeypatch):
    monkeypatch.setenv("AXIOM_LIBRARY_PIPELINE_INLINE", "1")
    contrib.reset(rediscover=False)
    registry.clear_local()
    clear_routes()
    yield
    registry.clear_local()
    clear_routes()
    contrib.reset()


def _png(size=(64, 48)) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(buf, format="PNG")
    return buf.getvalue()


def _search(client, q, headers=ALICE):
    return [h["id"] for h in client.get(f"{API}/search", params={"q": q}, headers=headers).json()["results"]]


def _stages(client, item, headers=ALICE):
    job = client.get(f"{API}/items/{item['id']}/pipeline", headers=headers).json()["job"]
    return job, {s["stage"]: s for s in job["stages"]}


def _item(client, item_id, headers=ALICE):
    return client.get(f"{API}/items/{item_id}", headers=headers).json()


# --- IDX: titles, names and pictures --------------------------------------------------


def test_idx_a1_a_picture_with_nothing_else_is_found_by_name_and_collection(client, library):
    item = _up(client, "quokkaplot.png", _png(), collection="Marsupial survey").json()["items"][0]
    assert item["index_status"] == "indexed", item
    assert item["chunk_count"] >= 1
    assert _search(client, "quokkaplot") == [item["id"]]
    assert _search(client, "marsupial") == [item["id"]]


def test_idx_a1_a_text_document_is_also_found_by_its_collection(client, library):
    item = _up(client, "notes.md", b"# Notes\n\nthe pump was serviced on tuesday\n",
               collection="Wombatry").json()["items"][0]
    assert item["index_status"] == "indexed"
    assert _search(client, "wombatry") == [item["id"]]
    assert _search(client, "serviced") == [item["id"]]


def test_idx_a2_a_picture_never_reads_not_a_text_format(client, library):
    item = _up(client, "plot.png", _png()).json()["items"][0]
    # The test install turns OCR off (conftest), so the image reader says why it read nothing.
    assert "not a text format" not in item["index_reason"]
    assert "indexed by its name only" in item["index_reason"], item["index_reason"]
    assert "AXIOM_OCR_ENGINE=off" in item["index_reason"], item["index_reason"]
    _, by = _stages(client, item)
    assert "AXIOM_OCR_ENGINE=off" in by["indexed"]["detail"], by["indexed"]


def test_idx_a3_what_a_visual_parser_reads_is_indexed(client, library):
    def reader(ctx):
        return ExtractionResult(metadata={"format": "PNG"},
                                text=[TextSection("axis: zygomorph density; legend: run seven", "words in it")],
                                summary="read")

    registry.register(manifest_from_dict({
        "name": "pack.extract.picture_reader", "version": "1.0.0", "summary": "reads pictures",
        "outputs": ["metadata", "text"], "tags": ["rag"], "priority": 1,
        "match": {"extensions": [".png"], "mime": ["image/*"]}}, scope="pack"), reader)
    item = _up(client, "figure.png", _png()).json()["items"][0]
    assert item["index_status"] == "indexed", item
    assert _search(client, "zygomorph") == [item["id"]]
    assert "no visual parser" not in item["index_reason"]


def _deck_with_picture() -> bytes:
    import pptx
    from pptx.util import Inches

    deck = pptx.Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "Echidna results"
    slide.shapes.add_picture(io.BytesIO(_png((400, 300))), Inches(1), Inches(1))
    buf = io.BytesIO()
    deck.save(buf)
    return buf.getvalue()


def test_idx_a4_pictures_in_a_deck_are_extracted_as_members(client, library):
    item = _up(client, "results.pptx", _deck_with_picture()).json()["items"][0]
    status = client.get(f"{API}/items/{item['id']}/pipeline", headers=ALICE).json()
    members = [e for e in status["extractions"] if e["member"] and e["extractor"] == "core.extract.image"]
    assert members, status["extractions"]
    assert item["index_status"] == "indexed"
    assert _search(client, "echidna") == [item["id"]]
    assert "1 picture" in item["index_reason"] and "AXIOM_OCR_ENGINE=off" in item["index_reason"], item["index_reason"]


def test_idx_a5_a_confirmed_label_reaches_the_chunks_of_a_picture(client, library, monkeypatch):
    from axiom.extensions.builtins.library.tests.test_labels_and_retention import _classifications

    monkeypatch.setenv("AXIOM_FLAG_LIBRARY_LABELS", "on")
    item = _up(client, "plot.png", _png()).json()["items"][0]
    assert _classifications(library, item["id"]) == []
    r = client.post(f"{API}/items/{item['id']}/label", json={"label": "internal"}, headers=ALICE)
    assert r.status_code == 200, r.text
    assert set(_classifications(library, item["id"])) == {"internal"}


# --- BLK: an index that cannot run says so --------------------------------------------


def test_blk_a1_no_store_configured_is_blocked_and_says_so(client, library, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("AXIOM_RAG_DSN", raising=False)
    monkeypatch.setattr("axiom.rag.store_factory.resolve_store_url",
                        lambda **kw: __import__("types").SimpleNamespace(url="", source="unset"))
    lib_store.set_rag_store(None)
    item = _up(client, "notes.md", b"# Notes\n\nthe pump was serviced\n").json()["items"][0]
    assert item["index_status"] == "blocked", item
    assert item["index_reason"].startswith("no retrieval store configured"), item["index_reason"]


def _refusing():
    from axiom.rag.store import _schema_refused

    raise _schema_refused(PermissionError("permission denied for table chunks"))


def test_blk_a2_a_read_only_role_is_blocked_with_the_remedy(client, library):
    lib_store.set_rag_store(_refusing)
    item = _up(client, "notes.md", b"# Notes\n\nthe pump was serviced\n").json()["items"][0]
    assert item["index_status"] == "blocked", item
    assert "read-only role" in item["index_reason"], item["index_reason"]
    assert "rag.write_database_vault" in item["index_reason"]


def test_blk_a3_the_indexed_stage_of_a_blocked_item_is_blocked_and_the_job_done(client, library):
    lib_store.set_rag_store(_refusing)
    item = _up(client, "notes.md", b"# Notes\n\nthe pump was serviced\n").json()["items"][0]
    job, by = _stages(client, item)
    assert by["indexed"]["status"] == "blocked", by["indexed"]
    assert "read-only role" in by["indexed"]["detail"]
    assert job["state"] == "done" and job["progress"] == 1.0


def test_blk_a4_blocked_items_are_indexed_once_the_store_works(client, library):
    lib_store.set_rag_store(_refusing)
    first = _up(client, "first.md", b"# First\n\nplatypus anatomy\n").json()["items"][0]
    second = _up(client, "second.md", b"# Second\n\nnumbat diet\n").json()["items"][0]
    assert first["index_status"] == second["index_status"] == "blocked"
    lib_store.set_rag_store(library["open_rag"])
    # the next upload picks up what was blocked
    _up(client, "third.md", b"# Third\n\nbilby range\n")
    assert _item(client, first["id"])["index_status"] == "indexed"
    assert _search(client, "platypus") == [first["id"]]
    # and the periodic pass does too, with no upload at all
    lib_store.set_rag_store(_refusing)
    fourth = _up(client, "fourth.md", b"# Fourth\n\nkowari burrow\n").json()["items"][0]
    assert fourth["index_status"] == "blocked"
    lib_store.set_rag_store(library["open_rag"])
    out = pipeline.index_blocked()
    assert out["indexed"] >= 1, out
    assert _item(client, fourth["id"])["index_status"] == "indexed"


# --- SITE: a sign-in authority is not a site ------------------------------------------


def test_site_a1_a_gated_handle_files_on_the_home_site_into_the_chat_corpus(client, library):
    item = _up(client, "notes.md", b"# Notes\n\nthe pump was serviced\n", headers=GATED).json()["items"][0]
    assert item["site"] == "alpha", item
    assert item["corpus"] == "rag-org"
    rows = {i["id"]: i for i in client.get(f"{API}/items", headers=GATED).json()["items"]}
    words = rows[item["id"]]["access"]["words"]
    assert "signin-authority" not in words and words == "Everyone at alpha", words


def test_site_a1_the_access_words_use_the_sites_display_name(client, library, tmp_path, monkeypatch):
    from axiom.infra import tenants

    f = tmp_path / "tenants.toml"
    f.write_text('[[tenant]]\nid = "alpha"\nname = "Alpha Works"\n')
    monkeypatch.setenv("AXIOM_TENANTS_FILE", str(f))
    tenants._reset_for_tests()
    try:
        item = _up(client, "notes.md", b"# Notes\n\nthe pump was serviced\n", headers=GATED).json()["items"][0]
        rows = {i["id"]: i for i in client.get(f"{API}/items", headers=GATED).json()["items"]}
        assert rows[item["id"]]["access"]["words"] == "Everyone at Alpha Works"
    finally:
        tenants._reset_for_tests()


def test_site_a2_a_handle_naming_a_configured_tenant_files_as_that_tenant(client, library, tmp_path, monkeypatch):
    from axiom.infra import tenants

    f = tmp_path / "tenants.toml"
    f.write_text('[[tenant]]\nid = "gamma"\nname = "Gamma"\n')
    monkeypatch.setenv("AXIOM_TENANTS_FILE", str(f))
    tenants._reset_for_tests()
    try:
        item = _up(client, "notes.md", b"# Notes\n\nthe pump was serviced\n",
                   headers={"x-test-principal": "@dee:gamma"}).json()["items"][0]
        assert item["site"] == "gamma" and item["corpus"] == "rag-tenant:gamma", item
    finally:
        tenants._reset_for_tests()


def test_site_a3_items_filed_under_an_authority_move_to_the_home_site(client, library, monkeypatch):
    # Filed before the fix: the authority was read as a tenant site.
    with monkeypatch.context() as before_the_fix:
        before_the_fix.setattr("axiom.extensions.builtins.library.scope._configured", lambda site: True)
        old = _up(client, "notes.md", b"# Notes\n\nquoll sightings\n", headers=GATED).json()["items"][0]
    assert old["site"] == "signin-authority" and old["corpus"] == "rag-tenant:signin-authority"

    plan = resite.resite_unconfigured(apply=False)
    assert plan["dry_run"] and [i["id"] for i in plan["items"]] == [old["id"]]
    assert plan["items"][0]["to_site"] == "alpha" and plan["items"][0]["to_corpus"] == "rag-org"
    assert _item(client, old["id"], headers=GATED).get("site") != "alpha"  # nothing moved on a dry run

    done = resite.resite_unconfigured(apply=True)
    assert [i["id"] for i in done["moved"]] == [old["id"]], done
    moved = _item(client, old["id"], headers=GATED)
    assert moved["site"] == "alpha" and moved["corpus"] == "rag-org" and moved["index_status"] == "indexed", moved
    assert _search(client, "quoll", headers=GATED) == [old["id"]]
    rag = library["open_rag"]()
    assert rag.get_document(item_id_path(old), corpus="rag-tenant:signin-authority") is None
    assert rag.get_document(item_id_path(moved), corpus="rag-org") is not None
