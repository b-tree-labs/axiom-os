# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The chat home's cards: spec-chat-command-catalog-and-predicted-cards.md, "The chat home", SC-H.1 to SC-H.7.

At most three cards under the prompt, each a complete prompt the reader can edit, chosen from
what the reader did last (a conversation left unfinished, a group opened, an upload not yet asked
about), what is new on the site since their last visit, and the next onboarding step. Cards
shown and never picked, or dismissed, are withheld. Serving reads one gold object,
``gold.reader_home_context``; only the projection reads the sources it is built from.
"""

from __future__ import annotations

import logging
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from axiom.extensions.builtins.next import home, onboarding
from axiom.extensions.builtins.next.home import Activity, CardEvent, Reader
from axiom.extensions.builtins.next.store import MemoryCardEvents, MemoryHomeGold

NOW = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)  # a Friday afternoon
ADA = Reader(account="site-a", principal="@ada:site-a")
BEN = Reader(account="site-b", principal="@ben:site-b")

STEPS = (
    onboarding.Step(id="ask", label="Ask what this site can do", prompt="What can you help me with here?"),
    onboarding.Step(
        id="chart", label="Make a first chart", prompt="Make me a chart of the latest readings",
        done_when=("charts.render",),
    ),
    onboarding.Step(id="upload", label="Add a document", prompt="How do I add a document?"),
)


class World:
    """One node's worth of sources, events and gold, in memory."""

    def __init__(self, steps=()):
        self.gold = MemoryHomeGold()
        self.events = MemoryCardEvents()
        self.sources: dict[Reader, list[Activity]] = {}
        self.steps = steps

    def collect(self, reader, *, previous, now):
        return list(self.sources.get(reader, []))

    def add(self, reader, *activity):
        self.sources.setdefault(reader, []).extend(activity)

    def event(self, reader, card_id, event, at=NOW, source="context"):
        self.events.append(
            CardEvent(account=reader.account, principal=reader.principal, card_id=card_id,
                      source=source, event=event, at=at)
        )

    def cards(self, reader, now=NOW):
        return home.cards(reader, gold=self.gold, events=self.events, collect=self.collect,
                          steps=self.steps, now=now)

    def ids(self, reader, now=NOW):
        return [c["id"] for c in self.cards(reader, now)["cards"]]


def _conversation(at=NOW - timedelta(hours=3), title="Pump trend", ref="c7"):
    return Activity(kind="conversation", ref=ref, label=title, at=at)


@pytest.mark.acceptance("SC-H.1")
def test_sc_h1_the_home_answer_is_at_most_three_cards_and_no_greeting_when_any_exists():
    w = World(steps=STEPS)
    w.add(
        ADA,
        _conversation(),
        Activity(kind="group_opened", ref="g1", label="Cooling", at=NOW - timedelta(hours=1)),
        Activity(kind="upload", ref="d1", label="a.pdf", at=NOW - timedelta(hours=2)),
        Activity(kind="new_readings", ref="readings", label="readings", at=NOW - timedelta(minutes=5)),
    )
    out = w.cards(ADA)
    assert 1 <= len(out["cards"]) <= 3
    assert out["home"] is True and out["greeting"] is None
    # With nothing at all known, one short line stands in and the default card alone.
    empty = World().cards(Reader(account="site-a", principal="@new:site-a"))
    assert [c["id"] for c in empty["cards"]] == ["attention"]


@pytest.mark.acceptance("SC-H.2")
def test_sc_h2_every_card_carries_a_complete_editable_prompt_and_says_whether_it_only_reads():
    w = World(steps=STEPS)
    w.add(ADA, _conversation())
    for card in w.cards(ADA)["cards"]:
        assert card["kind"] == "prompt" and card["prompt"].strip()
        assert card["payload"]["read"] is True  # a question: the home may offer "Run"
    (pick_up,) = [c for c in w.cards(ADA)["cards"] if c["payload"]["source"] == "last_session"]
    # The conversation is opened and the prompt goes in its box; nothing is sent.
    assert pick_up["payload"]["conversation_id"] == "c7"
    assert "Pump trend" in pick_up["prompt"]


@pytest.mark.acceptance("SC-H.3")
def test_sc_h3_last_session_context_each_produces_a_card_with_a_plain_why():
    w = World()
    w.add(
        ADA,
        _conversation(),
        Activity(kind="group_opened", ref="g1", label="Cooling loop", at=NOW - timedelta(hours=1)),
        *[
            Activity(kind="upload", ref=f"d{i}", label=f"f{i}.pdf", at=NOW.replace(hour=9) + timedelta(minutes=i))
            for i in range(9)
        ],
        # One upload already asked about is not offered again.
        Activity(kind="upload", ref="old", label="old.pdf", at=NOW - timedelta(hours=4), detail={"asked": True}),
    )
    cards = {c["id"]: c for c in w.cards(ADA)["cards"]}
    assert set(cards) == {"pick-up-c7", "group-g1", "uploads"}
    assert cards["pick-up-c7"]["why"] == "You left this conversation unfinished"
    assert cards["group-g1"]["why"] == "You opened this group recently"
    assert "Cooling loop" in cards["group-g1"]["prompt"]
    assert cards["uploads"]["why"] == "You uploaded 9 files this morning"
    assert "old.pdf" not in cards["uploads"]["prompt"]


@pytest.mark.acceptance("SC-H.4")
def test_sc_h4_new_since_the_last_visit_produces_a_card():
    w = World()
    last_visit = NOW - timedelta(days=1)
    w.event(ADA, "attention", "shown", at=last_visit)  # the last visit
    w.add(
        ADA,
        Activity(kind="new_readings", ref="readings", label="readings", at=NOW - timedelta(hours=2)),
        Activity(kind="group_shared", ref="g9", label="Weekly review", at=NOW - timedelta(hours=3)),
        Activity(kind="document_shared", ref="d9", label="Procedure 12", at=NOW - timedelta(hours=4)),
        # Shared before the last visit: not new.
        Activity(kind="document_shared", ref="d0", label="Old memo", at=last_visit - timedelta(hours=1)),
    )
    cards = {c["id"]: c for c in w.cards(ADA)["cards"]}
    assert set(cards) == {"new-readings", "shared-group-g9", "shared-doc-d9"}
    assert cards["new-readings"]["why"] == "New readings since your last visit"
    assert cards["shared-doc-d9"]["why"] == "Shared with you since your last visit"
    assert "Procedure 12" in cards["shared-doc-d9"]["prompt"]


@pytest.mark.acceptance("SC-H.5")
def test_sc_h5_onboarding_fills_one_slot_in_order_retires_and_returns_only_on_request():
    w = World(steps=STEPS)
    w.add(ADA, _conversation(), Activity(kind="group_opened", ref="g1", label="G", at=NOW - timedelta(hours=1)),
          Activity(kind="new_readings", ref="readings", label="readings", at=NOW))
    ids = w.ids(ADA)
    assert ids[-1] == "onboard-ask" and len(ids) == 3
    assert sum(i.startswith("onboard-") for i in ids) == 1

    # A done step retires: the step's own card sent, or its completion signal (a command run).
    w.event(ADA, "onboard-ask", "sent_unchanged", at=NOW + timedelta(minutes=1), source="onboarding")
    w.add(ADA, Activity(kind="ran", ref="charts.render", label="charts.render", at=NOW + timedelta(minutes=2)))
    assert w.ids(ADA, NOW + timedelta(minutes=3))[-1] == "onboard-upload"

    # Passed over on three visits: the whole sequence retires.
    t = NOW + timedelta(hours=1)
    for i in range(3):
        w.event(ADA, "onboard-upload", "shown", at=t + timedelta(hours=i), source="onboarding")
    assert not any(i.startswith("onboard-") for i in w.ids(ADA, t + timedelta(hours=4)))

    # It returns only when the reader asks ("show me around").
    w.event(ADA, "onboarding", "onboarding_requested", at=t + timedelta(hours=5), source="onboarding")
    assert "onboard-upload" in w.ids(ADA, t + timedelta(hours=6))

    # One dismissal retires it too.
    other = World(steps=STEPS)
    other.event(BEN, "onboard-ask", "dismissed", source="onboarding")
    assert not any(i.startswith("onboard-") for i in other.ids(BEN, NOW + timedelta(minutes=1)))


@pytest.mark.acceptance("SC-H.6")
def test_sc_h6_events_are_recorded_per_reader_and_a_card_shown_three_times_unpicked_is_withheld_7_days():
    w = World()
    w.add(ADA, _conversation())
    for kind in home.EVENTS:
        w.event(ADA, "x", kind)
    assert {e.event for e in w.events.for_reader(ADA)} == set(home.EVENTS)
    assert w.events.for_reader(BEN) == []

    t = NOW + timedelta(minutes=1)
    for i in range(3):  # three visits, hours apart
        w.event(ADA, "pick-up-c7", "shown", at=t + timedelta(hours=i))
    assert "pick-up-c7" not in w.ids(ADA, t + timedelta(hours=3))
    assert "pick-up-c7" not in w.ids(ADA, t + timedelta(days=6))
    # Seven days after the third showing the card may return.
    w.add(ADA, _conversation(at=t + timedelta(days=7), ref="c7"))
    assert "pick-up-c7" in w.ids(ADA, t + timedelta(days=7, hours=3))

    # A dismissed card is withheld for 7 days.
    w2 = World()
    w2.add(ADA, _conversation())
    w2.event(ADA, "pick-up-c7", "dismissed")
    assert "pick-up-c7" not in w2.ids(ADA, NOW + timedelta(minutes=1))


@pytest.mark.acceptance("SC-H.7")
def test_sc_h7_no_card_names_another_readers_activity_two_accounts():
    w = World(steps=STEPS)
    w.add(ADA, _conversation(title="Ada private thread"),
          Activity(kind="document_shared", ref="d1", label="Ada only memo", at=NOW))
    # The same principal name in another account is another reader.
    ada_elsewhere = Reader(account="site-b", principal="@ada:site-a")
    w.add(BEN, Activity(kind="upload", ref="b1", label="ben.pdf", at=NOW))
    w.event(ADA, "pick-up-c7", "dismissed")

    def text(reader):
        return " ".join(f"{c['label']} {c['prompt']} {c['why']}" for c in w.cards(reader)["cards"])

    assert "Ada" not in text(BEN) and "Ada" not in text(ada_elsewhere)
    assert "ben.pdf" not in text(ADA)
    # Gold rows are keyed by account and principal; nothing from ADA's row reaches the others.
    assert w.gold.read(ada_elsewhere) is None or not w.gold.read(ada_elsewhere).activity
    assert "pick-up-c7" not in (w.gold.read(BEN).dismissed if w.gold.read(BEN) else {})


def test_the_ledger_is_read_only_by_the_projection_never_by_serving():
    """ADR-128: serving reads gold. The home's serving module imports no ledger or source store."""
    src = Path(home.__file__).read_text(encoding="utf-8")
    assert "action_ledger" not in src and "conversation_store" not in src


def test_a_stale_reader_is_recomputed_inline_and_a_fresh_one_is_served_from_gold():
    w = World()
    w.add(ADA, _conversation())
    assert "pick-up-c7" in w.ids(ADA)
    calls = []
    w.collect = lambda reader, previous, now: calls.append(reader) or []  # type: ignore[method-assign]
    w.ids(ADA, NOW + timedelta(minutes=1))
    assert calls == []  # fresh: served from gold
    w.event(ADA, "pick-up-c7", "picked", at=NOW + timedelta(minutes=2))
    w.ids(ADA, NOW + timedelta(minutes=3))
    assert calls == [ADA]  # an event since the projection marks the reader stale


def test_the_refresh_job_is_declared_on_pulse_every_15_minutes_hosted_one_attempt():
    from axiom.extensions.builtins.schedule.manifest import parse_manifest_block

    manifest = tomllib.loads(
        (Path(home.__file__).parent / "axiom-extension.toml").read_text(encoding="utf-8")
    )
    (block,) = [b for b in manifest["extension"]["schedule"] if b["name"] == "next_cards_refresh"]
    sched = parse_manifest_block(block)
    assert sched.action == "next.cards_refresh" and sched.hosted
    assert block["cadence"] == {"kind": "interval", "interval_seconds": 900}
    assert sched.raci_default == "autonomous" and sched.classification_ceiling == "internal"
    assert block["retry"]["max_attempts"] == 1


def test_the_refresh_skill_projects_every_active_reader(monkeypatch):
    from axiom.extensions.builtins.next import skills
    from axiom.infra.skills import SkillContext, SkillRegistry

    w = World()
    w.add(ADA, _conversation())
    w.event(ADA, "attention", "shown", at=NOW - timedelta(days=2))
    w.event(BEN, "attention", "shown", at=NOW - timedelta(days=40))  # inactive: not recomputed
    monkeypatch.setattr(home, "resolve", lambda: (w.gold, w.events, w.collect, ()))
    reg = SkillRegistry()
    skills.bind(reg)
    ctx = SkillContext(registry=reg, state_dir=None, logger=logging.getLogger("t"))
    out = skills.run_refresh({"_now": NOW.isoformat()}, ctx).value
    assert out["readers"] == 1 and w.gold.read(ADA) is not None and w.gold.read(BEN) is None


def test_the_web_routes_take_the_reader_from_the_session(monkeypatch):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    from axiom.extensions.builtins.next import api

    w = World()
    monkeypatch.setattr(home, "resolve", lambda: (w.gold, w.events, w.collect, ()))
    monkeypatch.setattr(api, "_claims", lambda request: {"sub": "@ada:site-a", "site": "site-a"})
    router = APIRouter()
    api.register_routes(router)
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    client = TestClient(app)
    r = client.post("/api/v1/next/events", json={"card_id": "attention", "event": "shown", "source": "default"})
    assert r.status_code == 200, r.text
    (event,) = w.events.for_reader(ADA)
    assert event.event == "shown" and event.card_id == "attention"
    bad = client.post("/api/v1/next/events", json={"card_id": "x", "event": "sent_everywhere"})
    assert bad.status_code == 422 or bad.json().get("ok") is False
    out = client.post("/api/v1/next", json={"surface": "home"}).json()
    assert out["home"] is True and len(out["cards"]) <= 3


@pytest.mark.acceptance("SC-H.6", "SC-H.7")
def test_the_postgres_stores_round_trip_and_key_every_row_by_account_and_principal(real_postgres):
    from axiom.extensions.builtins.next.store import PgCardEvents, PgHomeGold

    gold, events = PgHomeGold(), PgCardEvents()
    w = World(steps=STEPS)
    w.gold, w.events = gold, events
    w.add(ADA, _conversation())
    w.event(ADA, "pick-up-c7", "dismissed", at=NOW - timedelta(minutes=1))
    w.event(BEN, "attention", "shown", at=NOW - timedelta(minutes=1))
    assert "pick-up-c7" not in w.ids(ADA)
    row = gold.read(ADA)
    assert row is not None and "pick-up-c7" in row.dismissed and row.activity[0].label == "Pump trend"
    assert [e.event for e in events.for_reader(BEN)] == ["shown"]
    assert {(r.account, r.principal) for r in events.active_readers(NOW - timedelta(days=1))} >= {
        (ADA.account, ADA.principal), (BEN.account, BEN.principal)}
    assert gold.read(Reader(account="site-b", principal=ADA.principal)) is None


@pytest.mark.acceptance("SC-H.3", "SC-H.7")
def test_the_ledger_collector_finds_uploads_not_asked_about_and_skips_another_accounts_rows():
    from axiom.extensions.builtins.next import collectors

    def search(agent, since, limit):
        assert agent == ADA.principal
        t = NOW - timedelta(hours=5)
        return {"actions": [
            {"name": "library.upload", "candidate": "d1", "outcome": "ok", "ts": t.isoformat(),
             "metadata": {"title": "a.pdf"}},
            {"name": "library.upload", "candidate": "d2", "outcome": "ok", "ts": (t + timedelta(minutes=1)).isoformat(),
             "metadata": {"title": "b.pdf"}},
            {"name": "chat.ask", "candidate": "d1", "outcome": "ok", "ts": (t + timedelta(hours=1)).isoformat()},
            {"name": "library.upload", "candidate": "x", "outcome": "ok", "ts": t.isoformat(),
             "metadata": {"title": "elsewhere.pdf", "site": "site-b"}},
            {"name": "library.upload", "candidate": "r", "outcome": "refused", "ts": t.isoformat()},
        ]}

    got = collectors.from_ledger(ADA, now=NOW, search=search)
    uploads = {a.label: a.detail["asked"] for a in got if a.kind == "upload"}
    assert uploads == {"a.pdf": True, "b.pdf": False}
    assert {a.ref for a in got if a.kind == "ran"} == {"library.upload", "chat.ask"}


@pytest.mark.acceptance("SC-H.4", "SC-H.6")
def test_a_reload_within_a_visit_is_not_another_visit():
    """Shown events within half an hour are one visit: a card is not counted again, onboarding is
    not passed over again, and what is new stays new until the reader comes back another time."""
    w = World(steps=STEPS)
    yesterday = NOW - timedelta(days=1)
    w.event(ADA, "attention", "shown", at=yesterday)
    w.add(ADA, Activity(kind="new_readings", ref="readings", label="readings", at=NOW - timedelta(hours=1)),
          _conversation())
    for i in range(5):  # five reloads in ten minutes
        assert "new-readings" in w.ids(ADA, NOW + timedelta(minutes=2 * i))
        for card in ("new-readings", "pick-up-c7", "onboard-ask"):
            w.event(ADA, card, "shown", at=NOW + timedelta(minutes=2 * i, seconds=1))
    ids = w.ids(ADA, NOW + timedelta(minutes=11))
    assert {"new-readings", "pick-up-c7", "onboard-ask"} <= set(ids)
    # Back the next day: that visit is now the last one, so the readings are no longer new.
    assert "new-readings" not in w.ids(ADA, NOW + timedelta(days=1))
