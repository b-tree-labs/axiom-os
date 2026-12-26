# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A filed table goes through the data path: bronze deposit, conform into silver, served from gold.

The library's catalog is SQLite (``test_library_upload``'s fixtures); the
medallion is a throwaway Postgres database (``fresh_postgres``), because silver
and gold are Postgres (ADR-174). Nothing touches a developer's database.

- FT-1  filing deposits the file in bronze with the item's provenance and labels
- FT-2  the whole table (beyond the 50-row sample) is conformed and read from gold
- FT-3  units are only ever stated; uncertainty columns pair by convention
- FT-4  ``data.table library:<id>`` answers from gold, with the uncertainty
- FT-5  access is enforced at read from the labels gold carries
- FT-6  a held item, and one above the reader's clearance, is never read
- FT-7  a new version supersedes; delete removes the gold rows; restore re-conforms
- FT-8  sharing and unsharing change who gold answers
- FT-9  the retrieval text is built from gold and breaks on row boundaries
- FT-10 a chart block from the gold read is a scatter with error bars, grouped
- FT-11 a table over the limit is refused with the limit stated
- FT-12 identical bytes filed again with other stated params are extracted again under them
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import pytest

from axiom.extensions.builtins.data_platform.skills import gold
from axiom.extensions.builtins.library import contrib, table_conform, table_deposit
from axiom.extensions.builtins.library.extract import registry
from axiom.extensions.builtins.library.extract.routes import clear_routes
from axiom.extensions.builtins.library.tests.test_library_upload import ALICE, _up
from axiom.infra.principal import PrincipalContext
from axiom.infra.skills import SkillContext, SkillRegistry

API = "/api/v1/library"
DAYS = ("2026-03-02", "2026-03-03", "2026-03-04")


def measurements(rows: int = 120) -> bytes:
    """A neutral table: a day label, two quantities, one with a sigma column."""
    lines = ["day,load_kw,change_cents,change_cents_sigma,temp_delta_c,note"]
    for i in range(rows):
        day = DAYS[i % 3]
        load = 10 + i * 7.5
        lines.append(f"{day},{load},{-0.3 * load + (i % 5):.3f},{0.5 + (i % 4) * 0.25},{load / 40:.2f},"
                     f"{'steady' if i % 2 else ''}")
    return ("\n".join(lines) + "\n").encode()


@pytest.fixture(autouse=True)
def _medallion(monkeypatch, fresh_postgres):
    monkeypatch.setenv("AXIOM_LIBRARY_PIPELINE_INLINE", "1")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DP1_RAG_DSN", raising=False)
    monkeypatch.setattr(gold, "_GUARD", None)
    contrib.reset(rediscover=False)
    registry.clear_local()
    clear_routes()
    yield
    registry.clear_local()
    clear_routes()
    contrib.reset()


def _ctx(tmp_path, handle="@alice:alpha"):
    return SkillContext(
        registry=SkillRegistry(), state_dir=tmp_path / "state", logger=logging.getLogger("test"),
        principal=PrincipalContext(handle=handle, posture="attested", assured=True), surface="web",
    )


def _file(client, data=None, name="measurements.csv", **fields):
    r = _up(client, name, data if data is not None else measurements(), **fields)
    assert r.status_code == 201, r.text
    return r.json()["items"][0]


def _read(tmp_path, item_id, handle="@alice:alpha", **params):
    return gold.table({"dataset": f"library:{item_id}", **params}, _ctx(tmp_path, handle))


def _sql(url: str, statement: str, *args):
    import psycopg2

    from axiom.infra.db import libpq_url

    conn = psycopg2.connect(libpq_url(url))
    try:
        with conn.cursor() as cur:
            cur.execute(statement, args)
            return cur.fetchall()
    finally:
        conn.close()


# --- FT-1 bronze ----------------------------------------------------------------


def test_ft1_filing_deposits_the_file_in_bronze_with_provenance_and_labels(client, library, tmp_path):
    item = _file(client, title="March measurements")
    root = table_deposit.bronze_root()
    assert root == tmp_path / "data-bronze"
    records = list((root / "library" / "_records").glob(f"*/{item['id']}.json"))
    assert len(records) == 1
    rec = json.loads(records[0].read_text())
    assert rec["disposition"] == "allow" and rec["content_sha256"] == item["sha256"]
    assert rec["extra"]["schema_ref"] == "library/filed-table-v1" and rec["extra"]["site"] == "alpha"
    assert rec["extra"]["filed_by"] == "@alice:alpha" and rec["extra"]["version_number"] == 1
    assert rec["access_labels"]["audience"] == "site" and rec["access_labels"]["owner"] == "@alice:alpha"
    blob = root / "_content" / item["sha256"][:2] / item["sha256"]
    assert blob.read_bytes() == measurements()
    route = [r for r in client.get(f"{API}/items/{item['id']}/pipeline", headers=ALICE).json()["routes"]
             if r["route"] == "core.route.filed_table"][0]
    assert route["status"] == "done" and "120 rows" in route["detail"] and "gold" in route["detail"]


# --- FT-2, FT-3, FT-4 conform and read -------------------------------------------


def test_ft2_the_whole_table_is_in_gold_not_the_fifty_row_sample(client, library, tmp_path, fresh_postgres):
    item = _file(client)
    assert _sql(fresh_postgres, "SELECT count(*) FROM gold.filed_table_rows WHERE item_id = %s", item["id"]) == [(120,)]
    assert _sql(fresh_postgres, "SELECT row_count, version_number, site FROM gold.filed_tables") == [(120, 1, "alpha")]
    res = _read(tmp_path, item["id"], limit=1000)
    assert res.ok, res.errors
    table = res.value["data"]["table"]
    assert table["ref"] == f"library:{item['id']}" and table["row_count"] == 120
    assert table["version"] == {"number": 1, "sha256": item["sha256"]} and len(res.value["data"]["rows"]) == 120
    cols = {c["name"]: c for c in res.value["data"]["columns"]}
    assert list(cols) == ["day", "load_kw", "change_cents", "change_cents_sigma", "temp_delta_c", "note"]
    assert cols["load_kw"]["type"] == "float" and cols["day"]["type"] == "datetime" and cols["note"]["type"] == "str"
    assert res.value["provenance"]["tier"] == "gold"
    assert res.value["provenance"]["objects"] == ["gold.filed_tables", "gold.filed_table_rows"]


def test_ft3_units_are_stated_or_absent_and_uncertainty_pairs_by_convention(client, library, tmp_path):
    item = _file(client)
    assert _read(tmp_path, item["id"]).value["units"] == {}  # nothing is read from a column's name
    r = client.post(f"{API}/uploads", headers=ALICE, json={
        "file_name": "stated.csv", "size": len(measurements(30)),
        "extract_params": {"unit.load_kw": "kW", "unit.change_cents": "cents"}})
    assert r.status_code == 201, r.text
    s = r.json()
    assert client.patch(f"{API}/uploads/{s['upload_id']}", content=measurements(30),
                        headers={**ALICE, "Upload-Offset": "0"}).status_code == 200
    stated = client.get(f"{API}/jobs/{s['job_id']}", headers=ALICE).json()["item_id"]
    out = _read(tmp_path, stated).value
    assert out["units"] == {"load_kw": "kW", "change_cents": "cents", "change_cents_sigma": "cents"}
    cols = ["x", "x_sigma", "y", "y_unc", "z", "z_low", "z_high", "u_w", "w", "plain_sigma"]
    by = {c["name"]: c for c in table_conform.conform_rows(cols, [[str(i) for i in range(len(cols))]] * 3).columns}
    assert by["x"]["uncertainty"] == {"sigma": "x_sigma"} and by["y"]["uncertainty"] == {"sigma": "y_unc"}
    assert by["z"]["uncertainty"] == {"low": "z_low", "high": "z_high"} and by["w"]["uncertainty"] == {"sigma": "u_w"}
    assert by["x_sigma"]["uncertainty_of"] == "x" and "uncertainty" not in by["plain_sigma"]


def test_ft3_a_column_is_named_as_the_filer_stated_and_keeps_its_id(client, library, tmp_path):
    item = _file(client)
    assert all("label" not in c for c in _read(tmp_path, item["id"]).value["data"]["columns"])
    r = client.post(f"{API}/uploads", headers=ALICE, json={
        "file_name": "named.csv", "size": len(measurements(30)),
        "extract_params": {"label.load_kw": "Load", "labels": "change_cents=Change; temp_delta_c = Temperature rise",
                           "unit.load_kw": "kW"}})
    assert r.status_code == 201, r.text
    s = r.json()
    assert client.patch(f"{API}/uploads/{s['upload_id']}", content=measurements(30),
                        headers={**ALICE, "Upload-Offset": "0"}).status_code == 200
    named = client.get(f"{API}/jobs/{s['job_id']}", headers=ALICE).json()["item_id"]
    cols = {c["name"]: c for c in _read(tmp_path, named).value["data"]["columns"]}
    assert cols["load_kw"]["label"] == "Load" and cols["load_kw"]["unit"] == "kW"
    assert cols["change_cents"]["label"] == "Change" and cols["temp_delta_c"]["label"] == "Temperature rise"
    assert "label" not in cols["change_cents_sigma"] and "label" not in cols["day"]
    listed = {t["item_id"]: t for t in gold.tables({"source": "library"}, _ctx(tmp_path)).value["data"]["filed_tables"]}
    assert {c["name"]: c.get("label") for c in listed[named]["columns"]}["load_kw"] == "Load"
    # a label is a display name only: the column is still found, sorted and filtered by its name
    assert _read(tmp_path, named, sort=["load_kw:desc"], columns=["load_kw"]).ok


def _resumable(client, data, extract_params):
    r = client.post(f"{API}/uploads", headers=ALICE, json={
        "file_name": "measurements.csv", "size": len(data), "extract_params": extract_params})
    assert r.status_code == 201, r.text
    s = r.json()
    assert client.patch(f"{API}/uploads/{s['upload_id']}", content=data,
                        headers={**ALICE, "Upload-Offset": "0"}).status_code == 200
    return client.get(f"{API}/jobs/{s['job_id']}", headers=ALICE).json()


def test_ft12_identical_bytes_with_new_stated_params_are_extracted_again_under_them(client, library, tmp_path):
    item = _file(client)
    assert _read(tmp_path, item["id"]).value["units"] == {}
    stated = {"unit.load_kw": "kW", "label.load_kw": "Load"}
    job = _resumable(client, measurements(), stated)
    assert job["item_id"] == item["id"], "still filed once"
    stored = next(s for s in job["stages"] if s["stage"] == "stored")
    assert "parameters you stated" in (stored.get("detail") or ""), stored
    cols = {c["name"]: c for c in _read(tmp_path, item["id"]).value["data"]["columns"]}
    assert cols["load_kw"]["unit"] == "kW" and cols["load_kw"]["label"] == "Load"
    # the stated params are the item's from now on: a later re-extract keeps them
    assert client.post(f"{API}/items/{item['id']}/reextract", headers=ALICE, json={}).status_code == 200
    cols = {c["name"]: c for c in _read(tmp_path, item["id"]).value["data"]["columns"]}
    assert cols["load_kw"]["unit"] == "kW" and cols["load_kw"]["label"] == "Load"


def test_ft12_identical_bytes_with_the_same_params_are_not_extracted_again(client, library, tmp_path):
    stated = {"unit.load_kw": "kW"}
    first = _resumable(client, measurements(), stated)
    again = _resumable(client, measurements(), stated)
    assert again["item_id"] == first["item_id"]
    stages = {s["stage"]: s for s in again["stages"]}
    assert "parameters you stated" not in (stages["stored"].get("detail") or "")
    assert stages["extracted"]["status"] == "skipped"


def test_ft4_the_data_door_reads_gold_with_the_uncertainty(client, library, tmp_path):
    item = _file(client)
    res = _read(tmp_path, item["id"], columns=["load_kw", "change_cents", "day"],
                where=["day in 2026-03-02,2026-03-03"], sort=["load_kw:desc"], limit=500)
    assert res.ok, res.errors
    env = res.value
    assert env["data"]["matched"] == 80
    assert [c["name"] for c in env["data"]["columns"]] == ["load_kw", "change_cents", "day", "change_cents_sigma"]
    unc = env["uncertainty"]
    assert unc["kind"] == "magnitude-only" and unc["columns"]["change_cents"]["sigma"] == "change_cents_sigma"
    assert unc["columns"]["change_cents"]["quantified"] == 80
    assert env["data"]["rows"][0]["load_kw"] > env["data"]["rows"][1]["load_kw"]
    assert "change_cents" in env["text"]
    bad = _read(tmp_path, item["id"], columns=["nope"])
    assert not bad.ok and "load_kw" in bad.errors[0]
    listed = gold.tables({"source": "library"}, _ctx(tmp_path)).value["data"]["filed_tables"]
    assert listed[0]["ref"] == f"library:{item['id']}" and listed[0]["row_count"] == 120
    assert listed[0]["filed_by"] == "@alice:alpha" and listed[0]["filed_at"]
    # an unknown value is absent, never zero
    sparse = _file(client, b"day,v,v_sigma\n2026-03-02,1.5,0.2\n2026-03-03,2.5,\n", name="sparse.csv")
    out = _read(tmp_path, sparse["id"]).value
    assert out["data"]["rows"][1]["v_sigma"] is None and out["uncertainty"]["columns"]["v"]["unquantified"] == 1


# --- FT-5, FT-6 access ----------------------------------------------------------


def test_ft5_access_is_enforced_from_the_labels_gold_carries(client, library, tmp_path, fresh_postgres):
    private = _file(client, visibility="private")
    assert _sql(fresh_postgres, "SELECT audience, owner FROM gold.filed_tables") == [("restricted", "@alice:alpha")]
    assert _read(tmp_path, private["id"]).ok
    refused = _read(tmp_path, private["id"], "@bob:alpha")
    assert not refused.ok and refused.value is None
    assert "no filed table" in refused.errors[0] and "120" not in refused.errors[0] and "load_kw" not in refused.errors[0]
    assert gold.tables({"source": "library"}, _ctx(tmp_path, "@bob:alpha")).value["data"]["filed_tables"] == []
    anon = SkillContext(registry=SkillRegistry(), state_dir=tmp_path / "state", logger=logging.getLogger("test"))
    assert not gold.table({"dataset": f"library:{private['id']}"}, anon).ok
    shared = _file(client, measurements(60), name="shared.csv")
    assert _read(tmp_path, shared["id"], "@bob:alpha").ok  # a colleague at the site
    assert not _read(tmp_path, shared["id"], "@mallory:beta").ok  # another site's reader


def test_ft6_a_held_item_and_one_above_clearance_are_never_read(client, library, tmp_path, fresh_postgres):
    from axiom.extensions.builtins.library.db_models import LibraryItem
    from axiom.governance import classification as gc

    held = _file(client)
    with library["factory"]() as s:
        s.get(LibraryItem, held["id"]).ec = {"verdict": "held", "reasons": ["declared for this test"]}
        s.commit()
    table_deposit.refresh(held["id"])
    assert _sql(fresh_postgres, "SELECT count(*) FROM silver.filed_table_rows") == [(0,)]
    assert not _read(tmp_path, held["id"]).ok

    marked = _file(client, measurements(45), name="marked.csv")
    r = client.post(f"{API}/items/{marked['id']}/label", json={"label": "controlled"}, headers=ALICE)
    assert r.status_code == 200, r.text
    assert _sql(fresh_postgres, "SELECT access_tier FROM gold.filed_tables WHERE item_id = %s", marked["id"]) == [
        ("controlled",)]
    gc.set_clearance_resolver(lambda who: "controlled" if who == "@alice:alpha" else "internal")
    try:
        assert _read(tmp_path, marked["id"]).ok
        low = _read(tmp_path, marked["id"], "@bob:alpha")
        assert not low.ok and "no filed table" in low.errors[0]
    finally:
        gc.set_clearance_resolver(None)


# --- FT-7 lifecycle -------------------------------------------------------------


def test_ft7_a_new_version_supersedes_delete_removes_and_restore_reconforms(client, library, tmp_path, fresh_postgres):
    item = _file(client)
    r = client.post(f"{API}/items/{item['id']}/versions", files=[("files", ("measurements.csv", measurements(60)))],
                    headers=ALICE)
    assert r.status_code in (200, 201), r.text
    out = _read(tmp_path, item["id"], limit=1000).value
    assert out["data"]["table"]["row_count"] == 60 and len(out["data"]["rows"]) == 60
    assert out["data"]["table"]["version"]["number"] == 2 and out["data"]["table"]["version"]["sha256"] != item["sha256"]
    assert _sql(fresh_postgres, "SELECT count(*) FROM gold.filed_table_rows") == [(60,)]

    assert client.delete(f"{API}/items/{item['id']}", headers=ALICE).status_code == 200
    assert _sql(fresh_postgres, "SELECT count(*) FROM silver.filed_tables") == [(0,)]
    assert _sql(fresh_postgres, "SELECT count(*) FROM gold.filed_table_rows") == [(0,)]
    assert not _read(tmp_path, item["id"]).ok
    assert client.post(f"{API}/items/{item['id']}/restore", headers=ALICE).status_code == 200
    assert _read(tmp_path, item["id"]).value["data"]["table"]["row_count"] == 60


def test_ft7_an_unchanged_deposit_is_not_read_again(client, library):
    from axiom.extensions.builtins.data_platform.conformance import filed_tables as cf

    item = _file(client)
    again = cf.conform_now(table_deposit.bronze_root())
    assert again["seen"] == 1 and again["unchanged"] == 1 and again["conformed"] == 0
    assert cf.conform_now(table_deposit.bronze_root(), only_item=item["id"])["unchanged"] == 1


# --- FT-8 sharing ---------------------------------------------------------------


def test_ft8_sharing_and_unsharing_change_who_gold_answers(client, library, tmp_path):
    from axiom.extensions.builtins.library import sharing
    from axiom.extensions.builtins.library.scope import make_caller

    item = _file(client, visibility="private")
    alice = make_caller("@alice:alpha", "alpha", surface="test")
    assert not _read(tmp_path, item["id"], "@bob:alpha").ok
    sharing.share(alice, item["id"], "@bob:alpha", "viewer", notify=False)
    assert _read(tmp_path, item["id"], "@bob:alpha").ok
    sharing.unshare(alice, item["id"], "@bob:alpha")
    assert not _read(tmp_path, item["id"], "@bob:alpha").ok


# --- FT-9 retrieval -------------------------------------------------------------


def test_ft9_the_retrieval_text_is_built_from_gold_on_row_boundaries(client, library, monkeypatch):
    from axiom.extensions.builtins.library.extract.core import tabular
    from axiom.rag.chunker import chunk_markdown

    item = _file(client)
    text = tabular.gold_retrieval_text(item["id"])
    assert text and f'data.table with dataset "library:{item["id"]}"' in text and "120 rows" in text
    chunks = [c.text for c in chunk_markdown(text, "library/alpha/x/measurements.csv.md")]
    rows = [c for c in chunks if c.startswith("Table measurements (")]
    assert rows and all(re.search(r"^row \d+: day: ", c.split("\n", 1)[1]) for c in rows)
    assert all("load_kw: " in c for c in rows)
    assert tabular.gold_retrieval_text("00000000-0000-0000-0000-000000000000") is None
    # what was indexed is that text, not the extractor's own reading of the upload
    doc = Path(table_deposit.bronze_root()).parent / "bronze"
    indexed = [p.read_text() for p in doc.rglob("rag.md")]
    assert indexed and "row 120: day: " in indexed[0]


# --- FT-10 chart ----------------------------------------------------------------


def test_ft10_a_chart_block_from_the_gold_read_is_a_grouped_scatter_with_error_bars(client, library, tmp_path):
    from axiom.extensions.builtins.charts import answer
    from axiom.extensions.builtins.scidisplay import suggest as sg

    item = _file(client, measurements(36))
    args = {"dataset": f"library:{item['id']}", "limit": 500}
    res = gold.table(args, _ctx(tmp_path))
    reads: list = []
    answer.collect(reads, "data__table", args, {"ok": True, "value": res.value})
    block = answer.block_for_turn("plot change cents against load kw for the three days", reads)
    assert block["suggestions"][0]["id"] == "scatter"
    spec = sg.spec_of(block, "scatter")
    assert [s["name"] for s in spec["data"]["series"]] == list(DAYS)
    assert len(re.findall(r'class="axk-errbar"', block["suggestions"][0]["svg"])) == 36


# --- FT-11 limit ----------------------------------------------------------------


def test_ft11_a_table_over_the_limit_is_refused_with_the_limit_stated(client, library, tmp_path, monkeypatch):
    monkeypatch.setattr(table_conform, "MAX_ROWS", 100)
    item = _file(client)
    route = [r for r in client.get(f"{API}/items/{item['id']}/pipeline", headers=ALICE).json()["routes"]
             if r["route"] == "core.route.filed_table"][0]
    assert route["status"] == "held" and "120 rows" in route["detail"] and "100" in route["detail"]
    res = _read(tmp_path, item["id"])
    assert not res.ok and "100" in res.errors[0]
