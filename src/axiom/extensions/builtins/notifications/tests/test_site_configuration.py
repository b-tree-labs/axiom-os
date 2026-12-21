# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A site's notices file: one file, validated against Axiom's schema (prd-notices §6 CF, SN).

- NT-CF-3: a site declares, in one file in its configuration, brand overlay, sender,
  recipients by role (people with their own time zone, working hours and quiet days),
  on-call schedules, watchers, cadence and cold start, urgency thresholds per kind and
  opt-outs.
- NT-CF-4: the file is validated against a schema shipped by Axiom; unknown keys are
  refused; every key is optional, and an empty or missing file behaves as the defaults.
- NT-CF-5: a site may raise or lower a kind's urgency threshold within its bounds.
- NT-SN-4: the sender address and reply-to come from the tenant's layer, else the Axiom
  base; there is no node default sender, and no tenant is ever sent as another.

Each row is one test, parametrized over the cases that make up the row. The autouse
fixture in this extension's conftest points the config directory at a tmp dir, so the
files written here are never the developer's own.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

import pytest

from axiom.extensions.builtins.notifications import comms_config
from axiom.extensions.builtins.notifications.channel_config import site_file_path
from axiom.extensions.builtins.notifications.incidents.urgency import (
    NoticeKind,
    Urgency,
    with_threshold,
)

FULL = """
[brand]
name = "Example Site"
accent = "#1F7A5C"
wordmark = "https://node.example.org/branding/email/wordmark.png"
footer = "Questions: the site's operations desk."
support_contact = "desk@ne.example.edu"

[sender]
address = "notices@ne.example.edu"
display = "Example Site notices"
reply_to = "herald@ne.example.edu"

[[people]]
id = "@data-owner:site"
timezone = "America/Chicago"
working_hours = "08:00-17:30"
quiet_days = ["Sat", "Sun"]

[[people]]
id = "@deputy:site"
timezone = "Europe/Prague"

[[recipients]]
role = "data-health"
people = ["@data-owner:site", "@deputy:site"]

[[on_call]]
role = "data-health"
rotation = ["@data-owner:site", "@deputy:site"]
handover = "Mon 09:00"

[[watchers]]
people = ["@visiting-researcher:site"]
subjects = ["experiment:spring-run"]

[schedule]
digest = "weekly"
cold_start = "Tue 09:30"

[urgency.feed_stale]
urgent_after = "120h"

[[opt_out]]
kind = "feed_dormant"
until = 2027-03-01
"""


def _write(text: str, tenant: str = "") -> None:
    path = site_file_path(tenant)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# ── NT-CF-3: one file declares everything a site decides ─────────────────────


@pytest.mark.acceptance("NT-CF-3")
@pytest.mark.parametrize(
    "aspect",
    [
        "brand",
        "sender",
        "people",
        "recipients by role",
        "on-call",
        "watchers",
        "cadence and cold start",
        "urgency thresholds",
        "opt-outs",
        "each person's digest at their own time",
    ],
)
def test_one_site_file_declares_what_the_site_decides(aspect: str) -> None:
    _write(FULL)
    site = comms_config.load_site()
    assert site.path == str(site_file_path())
    if aspect == "brand":
        layer = site.brand_layer()
        assert layer["name"] == "Example Site"
        assert layer["accent"] == "#1F7A5C"
        assert layer["wordmark_url"].endswith("/wordmark.png")
        assert layer["footer_text"] == "Questions: the site's operations desk."
        assert layer["support_contact"] == "desk@ne.example.edu"
    elif aspect == "sender":
        layer = site.brand_layer()
        assert layer["sender_address"] == "notices@ne.example.edu"
        assert layer["sender_display"] == "Example Site notices"
        assert layer["reply_to"] == "herald@ne.example.edu"
    elif aspect == "people":
        owner = site.person("@data-owner:site")
        assert owner.timezone == "America/Chicago"
        assert owner.working_hours == (time(8, 0), time(17, 30))
        assert owner.quiet_days == (5, 6)
        assert site.person("@deputy:site").timezone == "Europe/Prague"
    elif aspect == "recipients by role":
        assert site.roles == {"data-health": ("@data-owner:site", "@deputy:site")}
    elif aspect == "on-call":
        assert site.on_call[0]["role"] == "data-health"
        assert site.on_call[0]["rotation"] == ["@data-owner:site", "@deputy:site"]
    elif aspect == "watchers":
        assert site.watchers[0]["subjects"] == ["experiment:spring-run"]
    elif aspect == "cadence and cold start":
        assert (site.digest, site.cold_start) == ("weekly", "Tue 09:30")
    elif aspect == "urgency thresholds":
        assert site.thresholds == {"feed_stale": timedelta(hours=120)}
    elif aspect == "opt-outs":
        assert site.opt_outs == (("feed_dormant", date(2027, 3, 1)),)
        assert site.opted_out("data.feed_dormant", datetime(2027, 1, 1, tzinfo=UTC))
        assert not site.opted_out("data.feed_dormant", datetime(2027, 3, 2, tzinfo=UTC))
    else:
        cadences, covers = site.digest_people()
        assert set(cadences) == {"@data-owner:site", "@deputy:site"}
        owner = cadences["@data-owner:site"]
        assert (owner.timezone, owner.weekday, owner.at) == ("America/Chicago", 1, time(9, 30))
        assert cadences["@deputy:site"].timezone == "Europe/Prague"
        # A person reads what is addressed to them and to each role they hold.
        assert covers["@deputy:site"] == frozenset({"@deputy:site", "@data-health"})


# ── NT-CF-4: Axiom's schema; unknown keys refused; empty means defaults ──────


@pytest.mark.acceptance("NT-CF-4")
@pytest.mark.parametrize(
    "case",
    [
        "missing file is the defaults",
        "empty file is the defaults",
        "unknown top-level key refused",
        "unknown nested key refused",
        "unknown key in a person refused",
        "a value of the wrong shape refused",
        "the schema ships with Axiom",
        "check passes an empty file and fails an unknown key",
    ],
)
def test_the_site_file_is_validated_and_every_key_is_optional(case: str, capsys) -> None:
    if case in ("missing file is the defaults", "empty file is the defaults"):
        if case.startswith("empty"):
            _write("")
        site = comms_config.load_site()
        assert (site.digest, site.cold_start) == ("weekly", "Tue 09:30")
        assert site.roles == {} and site.thresholds == {} and site.opt_outs == ()
        assert site.brand_layer() == {}
        cadence = site.cadence_for("@anyone:site")
        assert (cadence.timezone, cadence.weekday, cadence.at) == ("UTC", 1, time(9, 30))
        return
    if case == "the schema ships with Axiom":
        schema = comms_config.site_schema()
        assert schema["additionalProperties"] is False
        assert "required" not in schema
        return
    if case.startswith("check"):
        from axiom.extensions.builtins.notifications.cli import main

        _write("")
        assert main(["check"]) == 0
        _write('[sender]\naddress = "notices@ne.example.edu"\nfrom = "x"\n')
        assert main(["check"]) != 0
        assert "from" in capsys.readouterr().err
        return
    bad = {
        "unknown top-level key refused": ('[digest]\nday = "Tue"\n', "digest"),
        "unknown nested key refused": ('[schedule]\ncold_start = "Tue 09:30"\nhour = 9\n', "hour"),
        "unknown key in a person refused": ('[[people]]\nid = "@a:site"\nphone = "1"\n', "phone"),
        "a value of the wrong shape refused": ('[schedule]\ndigest = "daily"\n', "digest"),
    }[case]
    with pytest.raises(comms_config.SiteFileError, match=bad[1]):
        comms_config.parse_site(bad[0])


# ── NT-CF-5: a site moves a kind's threshold, only within its bounds ─────────

KIND = NoticeKind(
    kind="data.feed_stale",
    urgency=Urgency(urgent_after=timedelta(hours=72), max_urgent_after=timedelta(days=7)),
)
QUIET = NoticeKind(kind="data.feed_dormant", urgency=Urgency(never_urgent=True))


@pytest.mark.acceptance("NT-CF-5")
@pytest.mark.parametrize(
    ("kind", "site_after", "applied", "refused"),
    [
        (KIND, timedelta(hours=120), timedelta(hours=120), False),  # raised, within the max
        (KIND, timedelta(hours=24), timedelta(hours=24), False),  # lowered
        (KIND, timedelta(days=8), timedelta(hours=72), True),  # past the kind's maximum
        (
            NoticeKind(kind="x.y", urgency=Urgency(urgent_after=timedelta(hours=1))),
            timedelta(days=10),
            timedelta(hours=1),
            True,
        ),  # past Axiom's 7-day cap when the kind declares no maximum
        (QUIET, timedelta(hours=1), None, True),  # a never_urgent kind stays never urgent
    ],
)
def test_a_site_moves_a_threshold_only_within_the_kinds_bounds(
    kind: NoticeKind, site_after: timedelta, applied, refused: bool
) -> None:
    adjusted, problem = with_threshold(kind, site_after)
    assert adjusted.urgency.urgent_after == applied
    assert bool(problem) is refused
    if kind is QUIET:
        assert adjusted.urgency.never_urgent

    # And the site file's threshold is what the stage decides by.
    from axiom.extensions.builtins.notifications.incidents.stage import IncidentStage

    hours = int(site_after.total_seconds() // 3600)
    _write(f'[urgency."{kind.kind}"]\nurgent_after = "{hours}h"\n')
    stage = IncidentStage(
        _NoStore(), kinds={kind.kind: kind}, thresholds=comms_config.thresholds_for
    )
    assert stage.declared_for(kind.kind, tenant="").urgency.urgent_after == applied


class _NoStore:
    """The stage only reads declarations in this test; nothing is stored."""


# ── NT-SN-4: the tenant's own sender, else the Axiom base; never the node's ──


@pytest.mark.acceptance("NT-SN-4")
@pytest.mark.parametrize(
    "case",
    [
        "the tenant's sender and reply-to",
        "no sender declared is the Axiom base",
        "never another tenant's sender",
        "never the node-wide sender",
    ],
)
def test_the_sender_comes_from_the_tenant_else_the_axiom_base(case: str, monkeypatch) -> None:
    _write(
        '[sender]\naddress = "notices@ne.example.edu"\nreply_to = "herald@ne.example.edu"\n',
        tenant="site-a",
    )
    if case == "the tenant's sender and reply-to":
        sender = comms_config.sender_for("site-a")
        assert sender["address"] == "notices@ne.example.edu"
        assert sender["reply_to"] == "herald@ne.example.edu"
        assert sender["source"] == "site"
        return
    if case == "never the node-wide sender":
        # A node-wide From and Reply-To (herald.toml and the email channel's env) exist ...
        cfg = site_file_path().parent / "herald.toml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(
            '[herald]\nemail_reply_to = "node@node.example.org"\n'
            '[sender]\nfrom_address = "node@node.example.org"\n',
            encoding="utf-8",
        )
        monkeypatch.setenv("AXIOM_HERALD_SENDER_FROM_ADDRESS", "node@node.example.org")
        monkeypatch.setenv("AXIOM_HERALD_EMAIL_FROM_ADDRESS", "node@node.example.org")
    # ... and neither they nor site-a's sender is what site-b sends as.
    sender = comms_config.sender_for("site-b")
    assert sender["address"] == "" and sender["reply_to"] == ""
    assert sender["source"] == "axiom"
    assert sender["display"] == "Axiom"
