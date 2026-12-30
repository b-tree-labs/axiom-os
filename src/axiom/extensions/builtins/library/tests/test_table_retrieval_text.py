# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A table's retrieval text carries its column names in every chunk, and chunks break on rows."""

from __future__ import annotations

import re

from axiom.extensions.builtins.library.extract.core import tabular
from axiom.extensions.builtins.library.tests.test_extractors import _ctx, _run
from axiom.extensions.builtins.library.tests.test_filed_tables_reach_gold import measurements
from axiom.rag.chunker import BLOCK_BREAK, chunk_markdown


def _chunks(tmp_path, data: bytes, name="measurements.csv", **params):
    ctx = _ctx(tmp_path, name, data, "text/csv")
    ctx.item_id = "11111111-2222-3333-4444-555555555555"
    ctx.params = params
    r = _run("core.extract.delimited", ctx)
    assert len(r.text) == 1
    return r, [c.text for c in chunk_markdown(r.text[0].text, "library/alpha/x/measurements.csv.md")]


def test_the_first_chunk_describes_the_table_and_how_to_read_it(tmp_path):
    r, chunks = _chunks(tmp_path, measurements(), **{"unit.load_kw": "kW"})
    head = chunks[0]
    assert head.startswith("# Table: measurements")
    assert "120 rows" in head and "6 columns" in head
    for col in ("day", "load_kw (kW)", "change_cents", "change_cents_sigma", "temp_delta_c"):
        assert col in head
    # The reference a model reads or plots it with, and the tool that takes it.
    assert "library:11111111-2222-3333-4444-555555555555" in head and "data.table" in head
    assert r.tables[0].units == {"load_kw": "kW"}


def test_every_row_chunk_starts_on_a_row_and_names_its_columns(tmp_path):
    _, chunks = _chunks(tmp_path, measurements())
    rows = [c for c in chunks if c.startswith("Table measurements (")]
    assert len(rows) >= 10
    seen = set()
    for c in rows:
        lines = c.splitlines()
        assert lines[0].startswith("Table measurements (library:11111111"), lines[0]
        assert BLOCK_BREAK not in c
        for line in lines[1:]:
            m = re.match(r"^row (\d+): ", line)
            assert m, line  # a whole row, never the tail of one
            assert "load_kw: " in line and "change_cents: " in line and not line.endswith(";")
            seen.add(int(m.group(1)))
    assert seen == set(range(1, 121))  # every row, once
    # The raw CSV is not what is indexed: no chunk is a run of unlabelled numbers.
    assert not any(re.search(r"^\d{4}-\d{2}-\d{2},\d", c, re.M) for c in chunks)


def test_an_empty_cell_is_left_out_and_a_stated_unit_follows_the_value(tmp_path):
    _, chunks = _chunks(tmp_path, measurements(4), **{"units": "load_kw=kW"})
    body = "\n".join(chunks)
    assert "row 1: day: 2026-03-02; load_kw: 10.0 kW; " in body
    assert "note: steady" in body and "note: ;" not in body


def test_a_wide_row_is_split_between_cells_and_each_part_says_which_row(tmp_path):
    cols = [f"quantity_{i:02d}_reading" for i in range(60)]
    data = (",".join(cols) + "\n" + "\n".join(",".join(str(1000 + r * 60 + i) for i in range(60)) for r in range(3))
            + "\n").encode()
    _, chunks = _chunks(tmp_path, data, name="wide.csv")
    parts = [c for c in chunks if "row 2" in c]
    assert len(parts) >= 2
    assert all(len(c) <= 800 for c in chunks)
    for c in (c for c in chunks if c.startswith("Table wide (")):
        for line in c.splitlines()[1:]:
            assert re.match(r"^row \d+( \(continued\))?: quantity_\d\d_reading: \d+", line), line


def test_a_very_large_table_indexes_the_first_rows_and_a_summary_and_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(tabular, "RAG_ROWS", 30)
    r, chunks = _chunks(tmp_path, measurements(500))
    body = "\n".join(chunks)
    assert "first 30 of 500 rows" in chunks[0]
    assert "row 30: " in body and "row 31: " not in body
    summary = next(c for c in chunks if "Column summary" in c)
    assert "load_kw: min 10, max 3752.5" in summary
    assert "day: 3 distinct values (2026-03-02, 2026-03-03, 2026-03-04)" in summary
    assert r.tables[0].row_count == 500


def test_explicit_block_breaks_are_chunk_boundaries_and_are_not_indexed():
    text = f"# T\n\nfirst block.\n\n{BLOCK_BREAK}\n\nsecond block line one\nsecond block line two\n\n{BLOCK_BREAK}\n\nthird"
    chunks = [c.text for c in chunk_markdown(text, "a.md")]
    assert chunks == ["# T\n\nfirst block.", "second block line one\nsecond block line two", "third"]
    assert all(c.source_title == "T" for c in chunk_markdown(text, "a.md"))
    # A document with no break is chunked exactly as before.
    plain = ("A sentence about pumps. " * 90).strip()
    assert [c.text for c in chunk_markdown(plain, "b.md")] == [c.text for c in chunk_markdown(plain, "b.md", chunk_size=800)]
    assert len(chunk_markdown(plain, "b.md")) > 2
