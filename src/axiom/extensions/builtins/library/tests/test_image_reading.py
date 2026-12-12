# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Pictures are read into text, so a figure, a scan or a photo of a whiteboard is found by search and by chat.

Before this every image was stored and listed and marked "Not searchable: not a text format". Now the
image extractor reads it three ways, and each part says how it was read:

* IMG-A1  the words in it (OCR), which needs no model and always runs when an engine is installed;
* IMG-A2  with no engine, the image is kept and says why it is not searchable;
* IMG-A3  a short description from a vision model, when one is configured and allowed for the item;
* IMG-A4  an export-controlled image never reaches a provider its tier forbids: OCR only, and it says so;
* IMG-A5  ... and it does reach a cleared local provider;
* IMG-A6  entities come from the platform's one document extractor (``axiom.graph.extractors.deterministic``);
* IMG-A7  an unlabelled image is treated as controlled until a person confirms a label;
* IMG-A8  a control marking read from the image keeps it from a public provider, whatever its label;
* IMG-A9  the filer corrects the description; search follows; nobody else may;
* IMG-A10 images filed before this are read by a backfill that runs dry first.

Catalog and retrieval store are SQLite and bronze a directory, as in ``test_library_upload``. The model
call goes through the real gateway with its HTTP post stood in for, so the gateway's own tier rules are
what is tested.
"""

from __future__ import annotations

import io
import socket

import pytest

from axiom.extensions.builtins.library import contrib
from axiom.extensions.builtins.library.extract import image_reading, registry
from axiom.extensions.builtins.library.tests.test_library_upload import ALICE, ALICE_COLLEAGUE, _up
from axiom.llm import gateway as gw
from axiom.rag import ocr

API = "/api/v1/library"

WORDS = "Pump flow vs time\nFlow (L/min)\nquokka line on 2026-03-14\npeak 42.5 kW at P-7"
DESCRIPTION = "A line chart of a wombat count rising over one afternoon."


@pytest.fixture(autouse=True)
def _pipeline(monkeypatch):
    monkeypatch.setenv("AXIOM_LIBRARY_PIPELINE_INLINE", "1")
    contrib.reset(rediscover=False)
    registry.clear_local()
    ocr.set_image_ocr(lambda path: ocr.ImageWords(text=WORDS, engine="stub-ocr", confidence=0.9))
    yield
    ocr.set_image_ocr(None)
    image_reading.set_gateway_factory(None)
    registry.clear_local()
    contrib.reset()


def _png() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (64, 32), "white").save(buf, format="PNG")
    return buf.getvalue()


CLOUD = ('[[gateway.providers]]\nname = "cloud-vision"\nendpoint = "https://llm.example/v1"\nmodel = "cloud-v1"\n'
         'api_key_env = "TEST_VISION_KEY"\nrouting_tier = "public"\nuse_for = ["vision"]\npriority = 1\n')
LOCAL = ('[[gateway.providers]]\nname = "local-vision"\nendpoint = "http://localhost:11434/v1"\nmodel = "local-v1"\n'
         'routing_tier = "export_controlled"\nuse_for = ["vision"]\npriority = 5\n')


@pytest.fixture
def vision(tmp_path, monkeypatch):
    """A gateway with the providers a test names; every post it makes is recorded and answered."""
    real = socket.create_connection
    monkeypatch.setattr(socket, "create_connection",
                        lambda addr, *a, **k: (_ for _ in ()).throw(OSError("no local model in tests"))
                        if tuple(addr)[1] == 8080 else real(addr, *a, **k))
    monkeypatch.setenv("TEST_VISION_KEY", "k")
    posts: list[str] = []

    class _Response:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": DESCRIPTION}}]}

    def post(requests_mod, url, payload, headers, timeout=60, **kwargs):
        parts = [p for m in payload["messages"] if m["role"] == "user" for p in m["content"]]
        assert any(p.get("type") == "image_url" for p in parts), "the image itself is sent"
        posts.append(url)
        return _Response()

    monkeypatch.setattr(gw, "_post_with_rate_limit_retry", post)

    def configure(*providers: str):
        d = tmp_path / f"llm-{len(list(tmp_path.glob('llm-*')))}"
        d.mkdir()
        (d / "llm-providers.toml").write_text("".join(providers), encoding="utf-8")
        image_reading.set_gateway_factory(lambda: gw.Gateway(config_dir=d))
        return posts

    return configure


def _reading(client, item_id):
    detail = client.get(f"{API}/items/{item_id}/pipeline", headers=ALICE).json()
    [row] = [e for e in detail["extractions"] if e["extractor"] == "core.extract.image" and e["current"]]
    return row["result"]["metadata"]["reading"]


def _hits(client, q, headers=ALICE):
    return [r["id"] for r in client.get(f"{API}/search", params={"q": q}, headers=headers).json()["results"]]


def test_img_a1_the_words_in_an_image_make_it_searchable(client, library):
    item = _up(client, "chart.png", _png()).json()["items"][0]
    after = client.get(f"{API}/items/{item['id']}", headers=ALICE).json()
    assert after["index_status"] == "indexed", after["index_reason"]
    assert _hits(client, "quokka") == [item["id"]]
    words = _reading(client, item["id"])["words"]
    assert words["engine"] == "stub-ocr" and words["method"] == "ocr" and words["machine_read"] is True


def test_img_a2_with_no_ocr_engine_the_image_is_kept_and_says_why(client, library):
    ocr.set_image_ocr(lambda path: ocr.ImageWords(text="", engine="", reason="no OCR engine on this node"))
    item = _up(client, "chart.png", _png()).json()["items"][0]
    after = client.get(f"{API}/items/{item['id']}", headers=ALICE).json()
    # Every item is findable by its name (IDX-A1); the reason no words were read is kept.
    assert after["index_status"] == "indexed"
    assert "no OCR engine" in after["index_reason"]
    assert "not a text format" not in after["index_reason"]


def test_img_a3_a_vision_model_describes_an_image_it_is_allowed_to_see(client, library, vision):
    posts = vision(CLOUD)
    item = _up(client, "chart.png", _png(), ec_label="internal").json()["items"][0]
    assert posts == ["https://llm.example/v1/chat/completions"]
    assert _hits(client, "wombat") == [item["id"]]
    desc = _reading(client, item["id"])["description"]
    assert desc["status"] == "machine-read"
    assert (desc["provider"], desc["model"], desc["routing_tier"]) == ("cloud-vision", "cloud-v1", "public")
    assert desc["text"] == DESCRIPTION


def test_img_a4_an_export_controlled_image_never_reaches_a_provider_its_tier_forbids(client, library, vision):
    posts = vision(CLOUD)
    item = _up(client, "chart.png", _png(), ec_label="controlled").json()["items"][0]
    assert posts == []
    desc = _reading(client, item["id"])["description"]
    assert desc["status"] == "withheld" and desc["routing_tier"] == "export_controlled"
    assert "no vision model is cleared" in desc["reason"]
    # The words are still read and indexed (search then shows it only to people cleared for its label).
    after = client.get(f"{API}/items/{item['id']}", headers=ALICE).json()
    assert after["index_status"] == "indexed" and after["chunk_count"] > 0, after["index_reason"]
    assert _reading(client, item["id"])["words"]["text"].startswith("Pump flow")


def test_img_a5_an_export_controlled_image_goes_to_a_cleared_local_provider(client, library, vision):
    posts = vision(CLOUD, LOCAL)
    item = _up(client, "chart.png", _png(), ec_label="controlled").json()["items"][0]
    assert posts == ["http://localhost:11434/v1/chat/completions"]
    assert _reading(client, item["id"])["description"]["provider"] == "local-vision"


def test_img_a6_entities_come_from_the_shared_document_extractor(client, library, monkeypatch):
    from axiom.graph.extractors import deterministic

    calls = []
    real = deterministic.extract_from_document
    monkeypatch.setattr(deterministic, "extract_from_document", lambda *a, **k: calls.append(a) or real(*a, **k))
    item = _up(client, "chart.png", _png()).json()["items"][0]
    assert calls, "the image's text went through the platform's entity extractor"
    ents = {(e["label"], e["name"]) for e in _reading(client, item["id"])["entities"]}
    assert {("Quantity", "42.5 kW"), ("Date", "2026-03-14"), ("Component", "P-7")} <= ents
    assert ("Quantity", "L/min") in ents  # the unit on an axis


def test_img_a7_an_unlabelled_image_is_treated_as_controlled_until_labelled(client, library, vision):
    posts = vision(CLOUD)
    item = _up(client, "chart.png", _png()).json()["items"][0]
    assert posts == []
    desc = _reading(client, item["id"])["description"]
    assert desc["status"] == "withheld" and "no confirmed label" in desc["reason"]


def test_img_a8_a_control_marking_read_from_the_image_keeps_it_from_a_public_provider(client, library, vision):
    ocr.set_image_ocr(lambda path: ocr.ImageWords(text="EXPORT CONTROLLED\nquokka", engine="stub-ocr", confidence=0.9))
    posts = vision(CLOUD)
    item = _up(client, "chart.png", _png(), ec_label="internal").json()["items"][0]
    assert posts == []
    # The marking holds the item, and a held item's extraction is closed to the person viewing it
    # (owner decision 2026-11-16): read the catalog row as the system does.
    from axiom.extensions.builtins.library.db_models import LibraryExtraction

    with library["factory"]() as s:
        row = s.query(LibraryExtraction).filter(LibraryExtraction.item_id == item["id"],
                                                LibraryExtraction.extractor == "core.extract.image").one()
        desc = row.result["metadata"]["reading"]["description"]
    assert desc["routing_tier"] == "export_controlled" and "control marking" in desc["reason"]


def test_img_a9_the_filer_corrects_the_description_and_search_follows(client, library, vision):
    vision(CLOUD)
    item = _up(client, "chart.png", _png(), ec_label="internal").json()["items"][0]
    r = client.patch(f"{API}/items/{item['id']}", json={"caption": "A bar chart of narwhal sightings by month."},
                     headers=ALICE)
    assert r.status_code == 200, r.text
    caption = r.json()["attributes"]["caption"]
    assert caption["text"].startswith("A bar chart of narwhal") and caption["by"] == "@alice:alpha"
    assert caption["replaces"] == {"provider": "cloud-vision", "model": "cloud-v1"}
    assert _hits(client, "narwhal") == [item["id"]]
    assert _hits(client, "wombat") == []  # the machine's words are replaced, not kept beside the person's
    assert _hits(client, "quokka") == [item["id"]]  # the OCR words stay
    # A colleague who can read it cannot rewrite what it says.
    assert client.patch(f"{API}/items/{item['id']}", json={"caption": "nope"}, headers=ALICE_COLLEAGUE).status_code == 403
    # A re-extract reads the picture again and keeps the person's correction.
    job = client.post(f"{API}/items/{item['id']}/reextract", json={}, headers=ALICE).json()
    assert client.get(f"{API}/jobs/{job['id']}", headers=ALICE).json()["state"] == "done"
    assert _hits(client, "narwhal") == [item["id"]] and _hits(client, "wombat") == []


def test_img_a10_images_filed_before_are_read_by_a_backfill_that_runs_dry_first(client, library, tmp_path):
    import logging

    from axiom.extensions.builtins.library.db_models import LibraryExtraction
    from axiom.extensions.builtins.library.skills import bind_default
    from axiom.infra.principal import PrincipalContext
    from axiom.infra.skills import SkillContext

    ocr.set_image_ocr(lambda path: ocr.ImageWords(text="", engine="", reason="no OCR engine on this node"))
    item = _up(client, "chart.png", _png()).json()["items"][0]
    with library["factory"]() as s:  # as the image extractor before this change left it
        for row in s.query(LibraryExtraction).filter(LibraryExtraction.item_id == item["id"]).all():
            if row.extractor == "core.extract.image":
                row.version = "1.0.0"
        s.commit()
    ocr.set_image_ocr(lambda path: ocr.ImageWords(text=WORDS, engine="stub-ocr", confidence=0.9))
    reg = bind_default()
    ctx = SkillContext(registry=reg, state_dir=tmp_path, logger=logging.getLogger("t"),
                       principal=PrincipalContext(handle="@alice:alpha"), surface="cli")

    dry = reg.invoke("library.read_images", {}, ctx)
    assert dry.ok, dry.errors
    assert dry.value["dry_run"] is True
    assert [i["id"] for i in dry.value["items"]] == [item["id"]]
    assert _hits(client, "quokka") == []  # nothing ran

    done = reg.invoke("library.read_images", {"apply": True}, ctx)
    assert done.ok, done.errors
    assert done.value["dry_run"] is False and [i["id"] for i in done.value["started"]] == [item["id"]]
    assert _hits(client, "quokka") == [item["id"]]
    assert reg.invoke("library.read_images", {}, ctx).value["items"] == []


def test_img_a3b_the_description_asks_for_no_reasoning_and_leaves_room_for_the_answer(tmp_path):
    """Found reading real figures: a thinking model spent a 600-token budget reasoning and answered nothing."""
    from types import SimpleNamespace

    seen = {}

    class _Gateway:
        providers = [SimpleNamespace(name="v", model="m", use_for=["vision"], is_usable=True,
                                     routing_tier="export_controlled", priority=1, endpoint="http://localhost:1/v1",
                                     placement="local")]

        def complete_with_tools(self, **kw):
            seen.update(kw)
            return SimpleNamespace(success=True, text="A chart.", provider="v", model="m", error=None)

    from PIL import Image

    p = tmp_path / "c.png"
    Image.new("RGB", (8, 8), "white").save(p)
    image_reading.set_gateway_factory(lambda: _Gateway())
    out = image_reading.describe(p, tier="export_controlled", why="test", principal="@a:b")
    assert out["status"] == "machine-read"
    assert seen["reasoning_effort"] == "none" and seen["max_tokens"] >= 2048 and seen["principal"] == "@a:b"


@pytest.fixture(autouse=True)
def _a_node_that_serves_controlled_requests_has_its_audit_key(monkeypatch):
    """A controlled request is refused on a node with no audit key (#2115); these tests are about something else."""
    monkeypatch.setenv("AXIOM_AUDIT_HMAC_KEY", "k" * 32)
