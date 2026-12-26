# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Event families (ADR-20261204-1923): registered, owned, scoped, and retired, never deleted.

A family is declared by an extension's manifest or by a site's config beside its chart groups.
Its id is ``<owner>.<name>`` and never changes or returns; a site family changes only through one
door that needs a site admin and writes the audit trail; an extension family changes only by a
release. A role group then lists the families a person may lay over its charts (``event_layers``).
The fixture domain is a bakery (epic #2708, row 9).
"""

from __future__ import annotations

import logging
import textwrap
import tomllib
from datetime import UTC, datetime

import pytest

from axiom.extensions.builtins.charts import event_families as ef
from axiom.extensions.builtins.charts import role_groups as rg
from axiom.infra import audit_trail

ADMIN = ["site-admin"]

MANIFEST = textwrap.dedent(
    """
    [extension]
    name = "bakery"

    [[timeline_events.families]]
    id = "bakery.shifts"
    title = "Shifts"
    source = "bakery.shift_events"
    [timeline_events.families.roles]
    idle = "off"
    proofing = "transition"
    baking = "steady"
    oven_trip = "fault"
    [timeline_events.families.notes]
    oven_trip = "The oven stopped itself."

    [[timeline_events.families]]
    id = "bakery.cleaning"
    title = "Cleaning"
    source = "bakery.cleaning_events"
    visibility = "hidden"
    """
)


def _ext() -> list[ef.EventFamily]:
    return ef.parse_manifest_families(tomllib.loads(MANIFEST), extension="bakery")


def _site_family(fid: str = "bakery-east.deliveries", **over) -> dict:
    return {"id": fid, "title": "Deliveries", "source": "bakery.deliveries", "roles": {"loading": "notable"},
            **over}


# ---------------------------------------------------------------------------
# D1-D3: identity, origin, scope and visibility.
# ---------------------------------------------------------------------------


def test_an_extension_declares_its_families_in_its_manifest() -> None:
    shifts, cleaning = _ext()
    assert (shifts.id, shifts.origin, shifts.owner, shifts.title) == ("bakery.shifts", "extension", "bakery", "Shifts")
    assert shifts.role_of("baking") == "steady" and shifts.note_of("oven_trip") == "The oven stopped itself."
    assert (shifts.visibility, shifts.state) == ("shown", "active")
    assert cleaning.visibility == "hidden" and cleaning.scope.site is None  # any site


@pytest.mark.parametrize("fid", ["Bakery.Shifts", "shifts", "bakery.", ".shifts", "bakery.shifts.more", "bakery.sh ifts"])
def test_an_id_that_is_not_owner_dot_name_is_refused(fid) -> None:
    with pytest.raises(ef.FamilyError, match="id"):
        ef.EventFamily.from_mapping(_site_family(fid), origin="extension", owner="bakery")


def test_an_id_must_belong_to_its_owner() -> None:
    with pytest.raises(ef.FamilyError, match="bakery"):
        ef.EventFamily.from_mapping(_site_family("pastry.shifts"), origin="extension", owner="bakery")


def test_a_kind_mapped_to_a_role_outside_the_five_is_refused_naming_it() -> None:
    with pytest.raises(ef.FamilyError, match=r"loading.*sparkly|sparkly.*loading"):
        ef.EventFamily.from_mapping(_site_family(roles={"loading": "sparkly"}), origin="site", owner="bakery-east")


@pytest.mark.acceptance("EPIC-2708-7")
def test_a_kind_with_no_mapping_resolves_to_notable_with_its_raw_name() -> None:
    shifts = _ext()[0]
    assert shifts.role_of("glazing") == "notable" and shifts.label_of("glazing") == "glazing"
    assert shifts.note_of("glazing") is None


def test_a_site_declares_families_beside_its_chart_groups() -> None:
    raw = {"timeline_events": {"families": [_site_family()]}}
    (fam,) = ef.parse_site_families(raw, site="bakery-east")
    assert fam.origin == "site" and fam.owner == "bakery-east" and fam.scope.site == "bakery-east"
    with pytest.raises(ef.FamilyError, match="bakery-east"):
        ef.parse_site_families({"timeline_events": {"families": [_site_family("bakery-west.x")]}}, site="bakery-east")


def test_the_same_id_twice_is_refused_naming_the_first_origin() -> None:
    reg = ef.Registry()
    for fam in _ext():
        reg.add(fam)
    again = ef.EventFamily.from_mapping(_site_family("bakery.shifts"), origin="site", owner="bakery")
    with pytest.raises(ef.FamilyError, match=r"bakery\.shifts.*extension bakery"):
        reg.add(again)


def test_a_layer_menu_offers_shown_active_families_whose_scope_matches() -> None:
    reg = ef.Registry()
    for fam in _ext():
        reg.add(fam)
    reg.add(ef.EventFamily.from_mapping(_site_family(), origin="site", owner="bakery-east"))
    reg.add(ef.EventFamily.from_mapping(_site_family("bakery-west.deliveries"), origin="site", owner="bakery-west"))
    assert [f.id for f in reg.offered("bakery-east")] == ["bakery-east.deliveries", "bakery.shifts"]
    assert reg.get("bakery.cleaning") is not None  # hidden: resolvable by id, offered nowhere


# ---------------------------------------------------------------------------
# D4-D5: one door for changes, with a record; retired, never deleted.
# ---------------------------------------------------------------------------


@pytest.fixture
def state(tmp_path):
    ef.declare_site_families([ef.EventFamily.from_mapping(_site_family(), origin="site", owner="bakery-east")],
                             tmp_path, extensions=_ext(), principal="@chef:bakery-east")
    return tmp_path


def _door(state, action, fid="bakery-east.deliveries", held=ADMIN, **fields):
    return ef.change_site_family(state, fid, action=action, fields=fields or None, principal="@chef:bakery-east",
                                 roles=held, extensions=_ext(), now=datetime(2026, 3, 3, 12, tzinfo=UTC))


def test_a_declared_site_family_is_kept_in_the_node_s_registry(state) -> None:
    reg = ef.load(state, extensions=_ext())
    assert {f.id for f in reg.all()} == {"bakery.shifts", "bakery.cleaning", "bakery-east.deliveries"}
    assert reg.get("bakery-east.deliveries").origin == "site"


def test_a_site_may_not_declare_an_id_an_extension_holds(tmp_path) -> None:
    clash = ef.EventFamily.from_mapping(_site_family("bakery.shifts"), origin="site", owner="bakery")
    with pytest.raises(ef.FamilyError, match="extension bakery"):
        ef.declare_site_families([clash], tmp_path, extensions=_ext())


def test_a_change_needs_a_site_admin_and_writes_nothing_without_one(state) -> None:
    with pytest.raises(PermissionError, match="site-admin"):
        _door(state, "update", held=["reader"], title="Vans")
    assert ef.load(state, extensions=_ext()).get("bakery-east.deliveries").title == "Deliveries"


def test_a_change_is_recorded_in_the_audit_trail(state) -> None:
    fam = _door(state, "update", title="Vans")
    assert fam.title == "Vans" and ef.load(state, extensions=_ext()).get(fam.id).title == "Vans"
    last = audit_trail.read_chain(audit_trail.audit_path(state))[-1]
    assert last["skill"] == "charts.event_family" and last["principal"] == "@chef:bakery-east"
    assert last["change"]["kind"] == "event-family" and last["change"]["subject"] == "bakery-east.deliveries"
    assert last["change"]["old"]["title"] == "Deliveries" and last["change"]["new"]["title"] == "Vans"
    assert audit_trail.verify_chain(audit_trail.audit_path(state))


def test_a_mapping_change_keeps_the_previous_mapping(state) -> None:
    _door(state, "update", roles={"loading": "transition"})
    hist = ef.history(state, "bakery-east.deliveries")
    assert hist[-1]["old"]["roles"] == {"loading": "notable"} and hist[-1]["new"]["roles"] == {"loading": "transition"}
    assert hist[-1]["by"] == "@chef:bakery-east"


def test_a_change_that_breaks_the_roles_is_refused(state) -> None:
    with pytest.raises(ef.FamilyError, match="sparkly"):
        _door(state, "update", roles={"loading": "sparkly"})


def test_retiring_keeps_the_family_resolvable_and_its_id_is_never_reused(state) -> None:
    fam = _door(state, "retire")
    assert (fam.state, fam.retired_by, fam.retired_at) == ("retired", "@chef:bakery-east", "2026-03-03T12:00:00+00:00")
    reg = ef.load(state, extensions=_ext())
    assert reg.get(fam.id).state == "retired" and fam.id not in [f.id for f in reg.offered("bakery-east")]
    # Declared again by the site's config: the retired family stays retired, nothing takes its id.
    ef.declare_site_families([ef.EventFamily.from_mapping(_site_family(title="New"), origin="site",
                                                          owner="bakery-east")], state, extensions=_ext())
    again = ef.load(state, extensions=_ext()).get(fam.id)
    assert again.state == "retired" and again.title == "Deliveries"
    assert _door(state, "reactivate").state == "active"
    assert not any(hasattr(ef, name) for name in ("delete", "delete_family", "remove_family"))
    with pytest.raises(ef.FamilyError, match="delete"):
        _door(state, "delete")


def test_an_extension_family_refuses_edits_naming_its_extension(state) -> None:
    with pytest.raises(ef.FamilyError, match="extension bakery"):
        _door(state, "update", fid="bakery.shifts", title="Mine now")


def test_a_site_admin_may_create_a_site_family_through_the_door(state) -> None:
    fam = _door(state, "create", fid="bakery-east.repairs", title="Repairs", source="bakery.repairs",
                roles={"fix": "notable"})
    assert fam.origin == "site" and ef.load(state, extensions=_ext()).get("bakery-east.repairs").title == "Repairs"
    with pytest.raises(ef.FamilyError, match="already"):
        _door(state, "create", fid="bakery-east.repairs", title="Again", source="bakery.repairs")


# ---------------------------------------------------------------------------
# The role group lists the layers a person may lay over its charts.
# ---------------------------------------------------------------------------

TEMPLATE = textwrap.dedent(
    """
    [template]
    id = "bake-day"
    name = "Bake day"

    [[chart]]
    id = "temperature"
    title = "Oven temperature"
    roles = ["temperature"]
    """
)

SITE = textwrap.dedent(
    """
    [role_group]
    template = "bake-day"
    site = "bakery-east"
    label = "East"
    {layers}

    [sources.day]
    fake = "day"

    [roles]
    temperature = [ "oven:T1" ]
    {families}
    """
)

FAMILIES = textwrap.dedent(
    """
    [[timeline_events.families]]
    id = "bakery-east.deliveries"
    title = "Deliveries"
    source = "bakery.deliveries"
    [timeline_events.families.roles]
    loading = "notable"
    """
)


class _Gold:
    def read(self, feed, channel, start, end, step):  # noqa: ANN001
        return []

    def unit(self, feed, channel):  # noqa: ANN001
        return "degC"

    def lineage(self):
        return "gold (fake)"

    def carries_quality(self):
        return True

    def channels(self):
        return []


@pytest.fixture
def group(tmp_path, monkeypatch):
    rg.clear_cache()
    ext = tmp_path / "extensions" / "bakery" / "charts" / "templates"
    ext.mkdir(parents=True)
    (ext / "bake-day.toml").write_text(TEMPLATE)
    monkeypatch.setattr(rg, "template_dirs", lambda: [tmp_path / "extensions"])
    monkeypatch.setattr(rg, "open_source", lambda spec, site, *, base=None: _Gold())
    monkeypatch.setattr(ef, "extension_families", lambda *a, **k: _ext())

    def make(layers: str = "", families: str = "") -> rg.RoleGroupConfig:
        path = tmp_path / "site.toml"
        path.write_text(SITE.format(layers=layers, families=families))
        return rg.RoleGroupConfig.load(path)

    yield make, tmp_path / "state"
    rg.clear_cache()


def test_a_group_names_its_default_layers_and_lists_what_may_be_added(group) -> None:
    make, state = group
    cfg = make('event_layers = ["bakery.shifts", "bakery-east.deliveries"]', FAMILIES)
    out = rg.build_group(cfg, state_dir=state)
    assert out["event_layers"] == {
        "max": 2,
        "default": ["bakery.shifts", "bakery-east.deliveries"],
        "available": [
            {"id": "bakery-east.deliveries", "title": "Deliveries", "label": "Deliveries", "origin": "site",
             "state": "active", "roles": ["notable"], "shown": True},
            {"id": "bakery.shifts", "title": "Shifts", "label": "Shifts", "origin": "extension",
             "state": "active", "roles": ["fault", "off", "steady", "transition"], "shown": True},
        ],
    }


def test_registering_the_group_registers_its_site_families(group) -> None:
    from axiom.extensions.builtins.charts.skills import role_group
    from axiom.infra.skills import SkillContext, SkillRegistry

    make, state = group
    make('event_layers = ["bakery-east.deliveries"]', FAMILIES)
    ctx = SkillContext(registry=SkillRegistry(), state_dir=state, logger=logging.getLogger("test"))
    got = role_group({"config": str(state.parent / "site.toml")}, ctx)
    assert got.ok, got.errors
    assert ef.load(state).get("bakery-east.deliveries").origin == "site"


@pytest.mark.acceptance("EPIC-2708-6")
def test_a_group_that_names_three_default_layers_is_refused_with_the_reason(group) -> None:
    make, _ = group
    with pytest.raises(rg.RoleGroupError, match="at most 2"):
        make('event_layers = ["bakery.shifts", "bakery.cleaning", "bakery-east.deliveries"]')


def test_a_group_with_no_families_configured_is_otherwise_unchanged(group) -> None:
    make, state = group
    cfg = make()
    out = rg.build_group(cfg, state_dir=state)
    assert out["event_layers"]["default"] == [] and out["event_layers"]["max"] == 2
    assert "timeline_events" not in cfg.as_mapping() and "event_layers" not in cfg.as_mapping()["role_group"]
    without = {k: v for k, v in out.items() if k not in ("event_layers", "settings")}
    assert set(without) == {"id", "name", "graphs", "layout", "syncDates", "syncRun", "last", "window", "expanded",
                            "extent", "day_picker", "day", "default_day", "days", "kind", "visibility", "omitted"}


def test_a_retired_default_layer_is_no_longer_a_default(group) -> None:
    make, state = group
    cfg = make('event_layers = ["bakery-east.deliveries"]', FAMILIES)
    ef.declare_site_families(ef.parse_site_families(tomllib.loads(FAMILIES), site="bakery-east"), state)
    ef.change_site_family(state, "bakery-east.deliveries", action="retire", principal="@chef:x", roles=ADMIN)
    layers = rg.build_group(cfg, state_dir=state)["event_layers"]
    assert layers["default"] == [] and "bakery-east.deliveries" not in [a["id"] for a in layers["available"]]
