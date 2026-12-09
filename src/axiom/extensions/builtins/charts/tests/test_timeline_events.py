# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Timeline events (ADR-20261204-1902): the record, the source contract, and the events verb.

Every test runs on a made-up bakery: its kinds are ``proofing``, ``baking``, ``oven_trip`` and
``idle``, which belong to no real domain (epic #2708, row 9). Sources are in-memory fixtures or a
fake gold door; nothing reads a developer's state or database.
"""

from __future__ import annotations

import json
import logging
import tomllib
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from axiom.extensions.builtins.charts import event_families as ef
from axiom.extensions.builtins.charts import timeline_events as te

CHARTS = Path(te.__file__).resolve().parent
DAY = datetime(2026, 3, 2, tzinfo=UTC)
SOURCE = "bakery.shift_events"


def _at(hour: float) -> datetime:
    return DAY + timedelta(hours=hour)


def _row(event_id: str, kind: str, start: float, end: float | None, **extra) -> dict:
    return {"event_id": event_id, "site": "bakery-east", "start_at": _at(start),
            "end_at": _at(end) if end is not None else None, "open": False, "kind": kind, **extra}


ROWS = [
    _row("r1", "idle", 0, 4),
    _row("r2", "proofing", 4, 6, confidence=0.9, basis="logged"),
    _row("r3", "baking", 6, 9, label="Morning bake", attributes={"batch": 12}),
    _row("r4", "oven_trip", 9, None),
    _row("r5", "glazing", 9.5, 10),
    _row("r6", "idle", 10, None, open=True),
]


def _family(fid: str = "bakery.shifts", source: str = SOURCE, **over) -> ef.EventFamily:
    raw = {"id": fid, "title": "Shifts", "source": source,
           "roles": {"idle": "off", "proofing": "transition", "baking": "steady", "oven_trip": "fault"},
           "notes": {"oven_trip": "The oven stopped itself."}, **over}
    return ef.EventFamily.from_mapping(raw, origin="extension", owner=fid.split(".")[0])


@pytest.fixture
def bakery():
    """One registry holding two bakery families, each read from an in-memory source."""
    te.register_source(SOURCE, lambda site, start, end, principal: [r for r in ROWS if r["site"] == site])
    te.register_source("bakery.deliveries", lambda site, start, end, principal: [
        _row("d1", "loading", 5, 5.5), _row("d2", "loading", 8, 8.25)])
    reg = ef.Registry()
    reg.add(_family())
    reg.add(_family("bakery.deliveries", source="bakery.deliveries", title="Deliveries",
                    roles={"loading": "notable"}, notes={}))
    reg.add(_family("bakery.cleaning", source=SOURCE, title="Cleaning"))
    yield reg
    te.unregister_source(SOURCE)
    te.unregister_source("bakery.deliveries")


def _ask(reg, *families, start=0, end=24, site="bakery-east", **kw):
    params = {"site": site, "from": _at(start).isoformat(), "to": _at(end).isoformat(),
              "families": list(families)}
    return te.read_events(params, registry=reg, principal="@baker:bakery-east", **kw)


# ---------------------------------------------------------------------------
# D1: the record.
# ---------------------------------------------------------------------------


def _event(**over) -> te.TimelineEvent:
    base = dict(start=_at(1), end=_at(2), kind="proofing", role="transition", source=SOURCE,
                source_id="r1", scope=te.Scope(site="bakery-east"))
    return te.TimelineEvent(**{**base, **over})


def test_an_event_is_a_frozen_interval_or_instant_in_utc() -> None:
    ev = _event(start=datetime(2026, 3, 2, 8, tzinfo=timezone(timedelta(hours=2))), end=None)
    assert ev.start == datetime(2026, 3, 2, 6, tzinfo=UTC) and ev.start.tzinfo is UTC
    assert ev.end is None and ev.instant and not ev.open
    assert ev.label == "proofing"  # no label: the kind itself
    with pytest.raises(AttributeError):
        ev.kind = "baking"  # type: ignore[misc]
    held = _event(end=None, open=True)
    assert held.open and not held.instant


@pytest.mark.parametrize(("over", "says"), [
    ({"start": datetime(2026, 3, 2, 1)}, "start"),
    ({"end": _at(0.5)}, "end"),
    ({"open": True}, "open"),
    ({"role": "sparkly"}, "role"),
    ({"confidence": 1.5}, "confidence"),
    ({"confidence": -0.1}, "confidence"),
    ({"kind": ""}, "kind"),
    ({"source_id": ""}, "source"),
    ({"scope": "bakery-east"}, "scope"),
])
def test_an_event_that_is_not_one_is_refused_naming_the_field(over, says) -> None:
    with pytest.raises(te.EventError, match=says):
        _event(**over)


def test_confidence_absent_is_not_confidence_one() -> None:
    assert _event().confidence is None
    assert _event(confidence=0).confidence == 0.0


def test_a_scope_says_site_and_optionally_feeds_channels_and_group() -> None:
    scope = te.Scope(site="bakery-east", feeds=("oven",), channels=("oven:temp",), group="ovens")
    assert _event(scope=scope).scope.group == "ovens"
    with pytest.raises(te.EventError, match="site"):
        te.Scope(site="")


# ---------------------------------------------------------------------------
# D2: the source contract and no overlap within one family.
# ---------------------------------------------------------------------------

GOOD = {"event_id": "text", "site": "text", "start_at": "timestamp with time zone",
        "end_at": "timestamp with time zone", "open": "boolean", "kind": "character varying(64)",
        "label": "text", "confidence": "double precision", "basis": "text", "attributes": "jsonb"}


def test_a_relation_with_the_contract_s_columns_passes() -> None:
    te.check_contract(GOOD, relation="gold.shift_events")
    te.check_contract({k: v for k, v in GOOD.items() if k not in ("label", "basis", "attributes")},
                      relation="gold.shift_events")


@pytest.mark.parametrize(("columns", "column"), [
    ({k: v for k, v in GOOD.items() if k != "kind"}, "kind"),
    ({k: v for k, v in GOOD.items() if k != "end_at"}, "end_at"),
    ({**GOOD, "start_at": "timestamp without time zone"}, "start_at"),
    ({**GOOD, "confidence": "text"}, "confidence"),
    ({**GOOD, "open": "integer"}, "open"),
])
def test_a_relation_that_fails_the_contract_is_refused_naming_the_column(columns, column) -> None:
    with pytest.raises(te.ContractRefused, match=rf"gold\.shift_events.*\b{column}\b"):
        te.check_contract(columns, relation="gold.shift_events")


def test_events_of_one_scope_in_one_family_that_overlap_are_reported_not_dropped() -> None:
    a = _event(source_id="a", start=_at(1), end=_at(3))
    b = _event(source_id="b", start=_at(2), end=_at(4))
    touching = _event(source_id="c", start=_at(3), end=_at(5))
    assert [(x.source_id, y.source_id) for x, y in te.overlaps([a, b])] == [("a", "b")]
    assert te.overlaps([a, touching]) == []
    with pytest.raises(te.EventError, match=r"\ba\b.*\bb\b"):
        te.check_no_overlap([a, b], family="bakery.shifts")


def test_events_of_different_scopes_may_overlap() -> None:
    a = _event(source_id="a", start=_at(1), end=_at(3))
    b = _event(source_id="b", start=_at(2), end=_at(4), scope=te.Scope(site="bakery-east", feeds=("oven2",)))
    assert te.overlaps([a, b]) == []


def test_an_open_event_overlaps_everything_after_its_start() -> None:
    held = _event(source_id="h", start=_at(1), end=None, open=True)
    later = _event(source_id="l", start=_at(20), end=_at(21))
    assert len(te.overlaps([held, later])) == 1


# ---------------------------------------------------------------------------
# The events verb: its exact shape.
# ---------------------------------------------------------------------------


def test_the_events_verb_answers_exactly_the_shape_the_frontend_is_built_against(bakery) -> None:
    out = _ask(bakery, "bakery.shifts", "bakery.deliveries")
    assert set(out) == {"families", "items", "refused"} and out["refused"] is None
    assert out["families"] == [{"id": "bakery.shifts", "title": "Shifts", "slot": 0},
                               {"id": "bakery.deliveries", "title": "Deliveries", "slot": 1}]
    keys = {"family", "id", "start", "end", "open", "kind", "role", "label", "note", "confidence", "basis",
            "attributes"}
    assert all(set(item) == keys for item in out["items"])
    json.dumps(out)  # plain JSON all the way down
    baking = next(i for i in out["items"] if i["id"] == "r3")
    assert baking == {"family": "bakery.shifts", "id": "r3", "start": "2026-03-02T06:00:00+00:00",
                      "end": "2026-03-02T09:00:00+00:00", "open": False, "kind": "baking", "role": "steady",
                      "label": "Morning bake", "note": None, "confidence": None, "basis": None,
                      "attributes": {"batch": 12}}
    trip = next(i for i in out["items"] if i["id"] == "r4")
    assert trip["end"] is None and trip["role"] == "fault" and trip["note"] == "The oven stopped itself."
    held = next(i for i in out["items"] if i["id"] == "r6")
    assert held["open"] is True and held["end"] is None
    assert [i["start"] for i in out["items"]] == sorted(i["start"] for i in out["items"])


def test_only_events_in_the_window_are_answered(bakery) -> None:
    out = _ask(bakery, "bakery.shifts", start=5, end=7)
    assert {i["id"] for i in out["items"]} == {"r2", "r3"}
    late = _ask(bakery, "bakery.shifts", start=11, end=12)
    assert [i["id"] for i in late["items"]] == ["r6"]  # still open: it covers every later window


def test_no_families_asked_answers_nothing_and_refuses_nothing(bakery) -> None:
    assert _ask(bakery) == {"families": [], "items": [], "refused": None}


@pytest.mark.acceptance("EPIC-2708-6")
def test_a_third_family_is_refused_with_the_reason(bakery) -> None:
    out = _ask(bakery, "bakery.shifts", "bakery.deliveries", "bakery.cleaning")
    assert out["families"] == [] and out["items"] == []
    assert "at most 2" in out["refused"]["reason"] and "remove one" in out["refused"]["reason"]


@pytest.mark.acceptance("EPIC-2708-7")
def test_a_kind_with_no_mapping_is_notable_under_its_raw_name(bakery) -> None:
    item = next(i for i in _ask(bakery, "bakery.shifts")["items"] if i["id"] == "r5")
    assert item["role"] == "notable" and item["label"] == "glazing" and item["kind"] == "glazing"
    assert bakery.get("bakery.shifts").role_of("glazing") == "notable"


@pytest.mark.parametrize(("params", "says"), [
    ({"families": ["bakery.nothing"]}, "no event family"),
    ({"site": ""}, "site"),
    ({"from": "2026-03-02T00:00:00"}, "offset"),
    ({"from": "2026-03-03T00:00:00+00:00"}, "before"),
])
def test_a_request_that_cannot_be_answered_is_refused_in_a_sentence(bakery, params, says) -> None:
    base = {"site": "bakery-east", "from": _at(0).isoformat(), "to": _at(24).isoformat(),
            "families": ["bakery.shifts"]}
    out = te.read_events({**base, **params}, registry=bakery, principal="@baker:bakery-east")
    assert out["items"] == [] and out["families"] == [] and says in out["refused"]["reason"]


def test_a_family_scoped_to_another_site_is_refused(bakery) -> None:
    bakery.add(ef.EventFamily.from_mapping(
        {"id": "bakery-west.ovens", "title": "West ovens", "source": SOURCE, "roles": {}},
        origin="site", owner="bakery-west"))
    out = _ask(bakery, "bakery-west.ovens")
    assert "bakery-west" in out["refused"]["reason"]


def test_overlapping_events_in_one_family_are_still_answered_and_reported(bakery, caplog) -> None:
    te.register_source("bakery.messy", lambda site, start, end, principal: [
        _row("m1", "baking", 1, 3), _row("m2", "baking", 2, 4)])
    try:
        bakery.add(_family("bakery.messy", source="bakery.messy"))
        with caplog.at_level("WARNING"):
            out = _ask(bakery, "bakery.messy")
    finally:
        te.unregister_source("bakery.messy")
    assert {i["id"] for i in out["items"]} == {"m1", "m2"}
    assert "overlap" in caplog.text and "m1" in caplog.text


# ---------------------------------------------------------------------------
# A gold view is read through the gold door, and checked against the contract.
# ---------------------------------------------------------------------------


class FakeDoor:
    """The served data verbs, as the gold door answers them: what was asked is kept."""

    def __init__(self, columns: dict[str, str], rows: list[dict]) -> None:
        self.columns, self.rows, self.asked = columns, rows, []

    def __call__(self, verb: str, params: dict, principal) -> dict:  # noqa: ANN001
        self.asked.append((verb, params, principal))
        if verb == "data.describe":
            return {"data": {"table": params["table"],
                             "columns": [{"column": c, "type": t} for c, t in self.columns.items()]}}
        assert verb == "data.table"
        return {"rows": [{**r, "start_at": r["start_at"].isoformat(),
                          "end_at": r["end_at"].isoformat() if r["end_at"] else None} for r in self.rows]}


def test_a_gold_view_source_is_read_through_the_gold_door_bound_to_the_site(bakery) -> None:
    door = FakeDoor(GOOD, ROWS[:3])
    bakery.add(_family("bakery.gold", source="bakery.shift_events_gold"))
    out = _ask(bakery, "bakery.gold", door=door)
    assert out["refused"] is None and {i["id"] for i in out["items"]} == {"r1", "r2", "r3"}
    verbs = [v for v, _, _ in door.asked]
    assert verbs[0] == "data.describe" and set(verbs[1:]) == {"data.table"}
    for verb, params, who in door.asked:
        assert who == "@baker:bakery-east"
        if verb == "data.table":
            assert params["dataset"] == "shift_events_gold"
            assert {"column": "site", "op": "eq", "value": "bakery-east"} in params["where"]


def test_a_gold_view_that_fails_the_contract_is_refused_naming_the_column(bakery) -> None:
    door = FakeDoor({k: v for k, v in GOOD.items() if k != "start_at"}, ROWS)
    bakery.add(_family("bakery.gold", source="bakery.shift_events_gold"))
    out = _ask(bakery, "bakery.gold", door=door)
    assert "start_at" in out["refused"]["reason"]
    assert [v for v, _, _ in door.asked] == ["data.describe"]


# ---------------------------------------------------------------------------
# Every surface: the skill, the HTTP route, the CLI; and the flag.
# ---------------------------------------------------------------------------


@pytest.fixture
def node(bakery, tmp_path, monkeypatch):
    """A node whose extensions declare the bakery's families; its state in a temp dir."""
    monkeypatch.setattr(ef, "extension_families", lambda *a, **k: list(bakery.all()))
    monkeypatch.setattr("axiom.infra.paths.get_user_state_dir", lambda: tmp_path / "state")
    return tmp_path / "state"


def test_the_skill_answers_the_same_document(node) -> None:
    from axiom.extensions.builtins.charts.skills import events
    from axiom.infra.principal import PrincipalContext
    from axiom.infra.skills import SkillContext, SkillRegistry

    ctx = SkillContext(registry=SkillRegistry(), state_dir=node, logger=logging.getLogger("test"),
                       principal=PrincipalContext(handle="@baker:x"))
    got = events({"site": "bakery-east", "from": _at(0).isoformat(), "to": _at(24).isoformat(),
                  "families": "bakery.shifts,bakery.deliveries"}, ctx)
    assert got.ok and [f["id"] for f in got.value["families"]] == ["bakery.shifts", "bakery.deliveries"]
    assert len(got.value["items"]) == 8


def test_the_verb_is_bound_with_the_charts_skills() -> None:
    from axiom.extensions.builtins.charts.skills import bind
    from axiom.infra.skills import SkillRegistry

    reg = SkillRegistry()
    assert "charts.events" in bind(reg) and reg.has("charts.events")


def test_the_http_route_sits_beside_the_other_charts_routes() -> None:
    from fastapi import APIRouter

    from axiom.extensions.builtins.charts.api import register_routes

    router = APIRouter()
    register_routes(router)
    assert any(getattr(r, "path", "") == "/charts/events" and "GET" in r.methods for r in router.routes)


def test_the_cli_lists_events(node, capsys) -> None:
    from axiom.extensions.builtins.charts import cli

    code = cli.main(["events", "--site", "bakery-east", "--from", _at(0).isoformat(), "--to", _at(24).isoformat(),
                     "--family", "bakery.shifts", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["refused"] is None and len(out["items"]) == 6
    code = cli.main(["events", "--site", "bakery-east", "--from", _at(0).isoformat(), "--to", _at(24).isoformat(),
                     "--family", "bakery.shifts", "--family", "bakery.deliveries", "--family", "bakery.cleaning"])
    assert code == 1 and "at most 2" in capsys.readouterr().err


def test_the_drawing_is_gated_by_a_release_flag_the_charts_extension_declares_off() -> None:
    from axiom.extensions.builtins.features.flag_registry import parse_manifest_flags

    manifest = tomllib.loads((CHARTS / "axiom-extension.toml").read_text(encoding="utf-8"))
    flags = {f.key: f for f in parse_manifest_flags(manifest, owner="charts")}
    flag = flags[te.FLAG]
    assert te.FLAG == "chart_timeline_events" and flag.default == "off" and flag.kind == "release"


@pytest.mark.acceptance("EPIC-2708-9")
def test_the_timeline_event_code_and_its_tests_name_no_domain() -> None:
    from tests.test_axiom_names_no_domain import DOMAIN_NOUNS, IDENTITIES

    files = [CHARTS / "timeline_events.py", CHARTS / "event_families.py",
             CHARTS / "tests" / "test_timeline_events.py", CHARTS / "tests" / "test_event_families.py"]
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert not DOMAIN_NOUNS.search(text), f"{path.name} names a domain noun"
        assert not IDENTITIES.search(text), f"{path.name} names a deployment"
