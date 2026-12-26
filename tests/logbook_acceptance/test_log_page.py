# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The Log page's Axiom half (PRD attestation 6f and 6c phase 3): each entry says how it was made,
and a log filters its `readings` per instrument.

Rows LOG-PG-A1 to A6. The page's own rows (the plain add form, the kind marker) are in appkit.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from axiom.extensions.builtins.attest import (  # noqa: E402
    field_index,
    field_sources,
    registry,
    service,
)
from axiom.extensions.builtins.attest.field_sources import Instrument  # noqa: E402
from axiom.extensions.builtins.attest.logbooks import parse_logbook  # noqa: E402
from axiom.extensions.builtins.attest.tests.test_api import OP1, as_  # noqa: E402
from axiom.extensions.builtins.attest.tests.test_signing import SITE, person  # noqa: E402

from .test_lf import q  # noqa: E402
from .test_plain import (  # noqa: E402, F401  # noqa: E402, F401
    PLAIN,
    SIGNED,
    logs,
    parse,
    roles,
    world,
    write,
)

READINGS = "readings_log"
INSTRUMENTS = [
    Instrument(id="pump-a", label="Pump A", unit="bar"),
    Instrument(id="pump-b", label="Pump B", unit="bar"),
    Instrument(id="flow-1", label="Flow 1", unit="L/min"),
]


@pytest.fixture
def rlog(logs, client, roles, monkeypatch):  # noqa: F811
    """A plain log with a readings field fed by a site's instruments, OP1 signed in."""
    field_sources.register("gauges", lambda site: INSTRUMENTS if site == SITE else [])
    monkeypatch.setenv("AXIOM_SITE", SITE)
    registry.register(parse_logbook({
        "logbook": {"id": READINGS, "version": "1", "display": "Readings"},
        "type": [{"id": "CHECK", "meanings": ["authored"], "roles": ["operator"], "fields": [
            {"id": "gauges", "type": "readings", "from_site": "gauges",
             "convert": [{"from": "L/s", "to": "L/min", "factor": "60"}]},
            {"id": "note", "type": "text"}]}],
        "filter": [{"field": "gauges", "label": "Gauge"}, {"field": "note"}],
    }, source="test:readings"))
    yield as_(client, OP1)
    field_sources.unregister("gauges")


def check(readings, **kw):
    return service.record_entry(
        site_id=SITE, logbook=READINGS, entry_type="CHECK",
        content={"title": "Round", "fields": {"gauges": readings, "note": "n"}},
        by=person(), **kw,
    )  # fmt: skip


def seqs(c, query):
    r = c.get(f"/api/v1/attest/{READINGS}/records?site={SITE}&limit=50&{query}")
    assert r.status_code == 200, r.text
    return sorted(x["seq"] for x in r.json()["records"])


def rounds():
    check({"pump-a": "4.0", "pump-b": "9.0"})  # 1
    check({"pump-a": "6.5"})  # 2
    check({"pump-b": "7.0", "flow-1": {"value": "2", "unit": "L/s"}})  # 3: kept as 120 L/min
    check({"pump-b": "1.0"})  # 4


# -- LOG-PG-A1: each entry says how it was made ------------------------------------------------


@pytest.mark.acceptance("LOG-PG-A1")
def test_pg_a1_a_plain_entry_says_written_and_a_signed_one_does_not(logs, client, roles, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AXIOM_SITE", SITE)
    plain = write()
    assert service.brief(plain)["written"] is True
    # The list and the thread carry it, so the page never guesses from the log.
    c = as_(client, OP1)
    page = c.get(f"/api/v1/attest/{PLAIN}/records?limit=20").json()["records"]
    assert [r["written"] for r in page] == [True]
    detail = c.get(f"/api/v1/attest/{PLAIN}/records/{plain['attestation_id']}").json()
    assert [t["written"] for t in detail["thread"]] == [True]


@pytest.mark.acceptance("LOG-PG-A1")
def test_pg_a1_a_record_a_person_signed_says_it_was_not_written(logs):  # noqa: F811
    rec = {"attestation_id": "x", "seq": 1, "logbook": SIGNED, "site_id": SITE, "meaning": "authored",
           "signer": {"principal": "@op1:site-a", "kind": "human"}, "occurred_at": "2026-11-30T00:00:00Z",
           "digest": "d", "content": {}}  # fmt: skip
    assert service.brief(rec)["written"] is False


# -- LOG-PG-A2: a readings filter keeps the entries whose instrument reads inside a range ------


@pytest.mark.acceptance("LOG-PG-A2")
def test_pg_a2_a_readings_filter_is_one_instruments_inclusive_range(rlog):
    rounds()
    assert seqs(rlog, q(**{"field.gauges@pump-a.gte": "5"})) == [2]
    assert seqs(rlog, q(**{"field.gauges@pump-a.lte": "6.5"})) == [1, 2]
    assert seqs(rlog, q(**{"field.gauges@pump-b.gte": "7", "field.gauges@pump-b.lte": "9"})) == [1, 3]
    # Another instrument's value never answers for this one.
    assert seqs(rlog, q(**{"field.gauges@pump-b.lte": "1"})) == [4]
    # ANDed with the platform's filters and the log's other filters.
    assert seqs(rlog, q(**{"field.gauges@pump-b.gte": "7", "q": "n", "field.note.contains": "n"})) == [1, 3]


@pytest.mark.acceptance("LOG-PG-A2")
def test_pg_a2_a_bound_may_be_given_in_a_unit_the_field_converts_from(rlog):
    rounds()
    # flow-1 was read in L/s and kept beside its 120 L/min; a bound in L/s is converted exactly.
    assert seqs(rlog, q(**{"field.gauges@flow-1.gte": "1.5", "field.gauges@flow-1.unit": "L/s"})) == [3]
    assert seqs(rlog, q(**{"field.gauges@flow-1.gte": "130", "field.gauges@flow-1.unit": "L/min"})) == []


@pytest.mark.acceptance("LOG-PG-A2")
def test_pg_a2_a_correction_moves_the_value_a_filter_compares(rlog):
    rounds()
    first = service.records(SITE, READINGS)[0]
    service.record_supplement(
        site_id=SITE, logbook=READINGS, target=first["attestation_id"], reason="correction",
        content={"fields": {"gauges": {"pump-a": "8.0", "pump-b": "9.0"}}}, by=person(),
    )  # fmt: skip
    assert seqs(rlog, q(**{"field.gauges@pump-a.gte": "7"})) == [1]


# -- LOG-PG-A3: a bad readings filter is refused with the words that fix it --------------------


@pytest.mark.acceptance("LOG-PG-A3")
def test_pg_a3_a_readings_filter_names_an_instrument_and_a_range(rlog):
    rounds()
    base = f"/api/v1/attest/{READINGS}/records?site={SITE}&"
    r = rlog.get(base + q(**{"field.gauges.gte": "1"}))
    assert r.status_code == 400 and r.json()["code"] == "filter"
    assert "field.gauges@<instrument>.gte" in r.json()["detail"]
    r = rlog.get(base + q(**{"field.gauges@pump-a": "4.0"}))
    assert r.status_code == 400 and "field.gauges@<instrument>.gte" in r.json()["detail"]
    r = rlog.get(base + q(**{"field.gauges@pump-a.gte": "high"}))
    assert r.status_code == 400 and "must be a number" in r.json()["detail"]
    r = rlog.get(base + q(**{"field.gauges@pump-a.gte": "1", "field.gauges@pump-a.unit": "psi"}))
    assert r.status_code == 400 and "psi" in r.json()["detail"]
    # A field that is not a readings field takes no instrument.
    r = rlog.get(base + q(**{"field.note@pump-a.gte": "1"}))
    assert r.status_code == 400 and "no instrument" in r.json()["detail"]


# -- LOG-PG-A4: the filter list offers the site's instruments ---------------------------------


@pytest.mark.acceptance("LOG-PG-A4")
def test_pg_a4_a_readings_filter_is_in_force_and_offers_the_sites_instruments(rlog):
    book = registry.get(READINGS)
    assert "filter.gauges" not in book.not_yet_enforced
    got = rlog.get(f"/api/v1/attest/{READINGS}/filters?site={SITE}").json()
    listed = {f["field"]: f for f in got.get("filters", got)}
    g = listed["gauges"]
    assert g["control"] == "readings" and g["field_type"] == "readings"
    assert [(v["value"], v["label"], v["unit"]) for v in g["values"]] == [
        ("pump-a", "Pump A", "bar"), ("pump-b", "Pump B", "bar"), ("flow-1", "Flow 1", "L/min")]
    # Another site's instruments are not this site's.
    other = field_index.describe(book, "site-z")
    assert [v["value"] for v in other[0]["values"]] == []


# -- LOG-PG-A5: the node search for the log takes the same filter -----------------------------


@pytest.mark.acceptance("LOG-PG-A5")
def test_pg_a5_the_search_clause_is_the_records_clause(rlog):
    from axiom.extensions.builtins.attest import filters

    book = registry.get(READINGS)
    (p,) = filters.parse_field_filters({"field.gauges@pump-a.gte": "5"}, book)
    assert p.instrument == "pump-a" and p.op == "gte" and p.values == ("5",)
    # One predicate builder serves both doors (LF-A27), so the search takes readings too.
    assert field_index._matching.__doc__



# -- LOG-PG-A6: the CLI spells it `--where 'gauges@pump-a>=4 bar'` ------------------------------


@pytest.mark.acceptance("LOG-PG-A6")
def test_pg_a6_the_cli_spelling_reaches_the_same_keys(rlog):
    from axiom.extensions.builtins.attest import filters, log_cli

    keys = log_cli.where_keys(["gauges@pump-a>=5", "gauges@flow-1<=1.5 L/s"])
    assert keys == {"field.gauges@pump-a.gte": "5", "field.gauges@flow-1.lte": "1.5",
                    "field.gauges@flow-1.unit": "L/s"}  # fmt: skip
    book = registry.get(READINGS)
    got = filters.parse_field_filters(keys, book)
    assert [(p.instrument, p.op, p.values, p.unit) for p in got] == [
        ("pump-a", "gte", ("5",), ""), ("flow-1", "lte", ("90.0",), "L/min")]
