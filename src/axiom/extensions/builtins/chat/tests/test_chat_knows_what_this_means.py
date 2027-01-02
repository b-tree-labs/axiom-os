# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The chat resolves what "this", "that" and "the previous one" point to, and says what it used.

Seen on a production node. On 2026-12-09 a principal investigator asked about one day and the chat
read today instead, over and over, until he restated the whole window in every message. On
2026-12-16 he had to type the window his chart was zoomed to, because the chat could not see the
zoom, and later he referred to a definition he had typed earlier ("with that definition").

The rule (rows RF-1 to RF-10, spec-chat-prompt-pipeline §2b): before the model, one deterministic
resolver turns the message, what the person is looking at (``view_context``) and what earlier
answers showed (the conversation's subject log) into a resolution: the subject referred to, the
operation implied, a confidence, the alternatives. A close call is asked, never guessed. The data
reads use the resolved window and site, and the answer's first line says what it used.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from axiom.extensions.builtins.chat import plain_words
from axiom.extensions.builtins.chat import referents as rf
from axiom.extensions.builtins.chat import view_drive as vd
from axiom.extensions.builtins.chat.subject_log import MAX_SUBJECTS, SubjectLog, SubjectStore

ZONE = ZoneInfo("America/Chicago")
#: 15:00 on 16 December 2026 on the site's clock (UTC-6).
NOW = datetime(2026, 12, 16, 21, 0, tzinfo=UTC)
SITE = "example-site"
FEED = "example.panel"
CATALOGUE = [
    {"feed": FEED, "channel": "power", "unit": "W"},
    {"feed": FEED, "channel": "valve_a_pos", "unit": "%"},
    {"feed": FEED, "channel": "valve_b_pos", "unit": "%"},
    {"feed": FEED, "channel": "flow", "unit": "L/min"},
]
POWER, VALVE_A, VALVE_B, FLOW = (f"{FEED}:{c['channel']}" for c in CATALOGUE)


@pytest.fixture(autouse=True)
def _site_clock(monkeypatch):
    monkeypatch.setattr(plain_words, "site_zone", lambda: ZONE)


def at(d, h=0, mi=0, s=0, *, mo=12, y=2026) -> str:
    """An instant on the site's clock, as the UTC ISO string a window carries."""
    return datetime(y, mo, d, h, mi, s, tzinfo=ZONE).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def win(a: str, b: str) -> dict[str, str]:
    return {"from": a, "to": b}


def span(res) -> tuple[str, str]:
    return res.subject.window["from"], res.subject.window["to"]


def chart(key, series, window, *, whole=None, message=None, in_view=None, value_range=None, name=None):
    g = {"key": key, "site": SITE, "series": list(series), "window": window}
    if whole:
        g["whole"] = whole
    if message:
        g["message"] = message
    if in_view is not None:
        g["in_view"] = in_view
    if value_range:
        g["value_range"] = value_range
    if name:
        g["name"] = name
    return g


def view(*graphs, focus=None, reason=None, selection=None, actions=("set_window",)) -> dict:
    raw = {"schema": vd.SCHEMA, "app": "web", "route": "#/chat", "screen": "chat",
           "groups": [{"id": "c", "graphs": list(graphs)}], "actions": list(actions), "site": SITE}
    if focus:
        raw["focus"] = focus
    if reason:
        raw["focus_reason"] = reason
    if selection:
        raw["selection"] = selection
    return vd.parse_view_context(raw)


def resolve(message, v=None, log=None, **kw):
    kw.setdefault("catalogue", CATALOGUE)
    kw.setdefault("zone", ZONE)
    kw.setdefault("now", NOW)
    return rf.resolve(message, v, log if log is not None else SubjectLog(), **kw)


def shown(log: SubjectLog, channels, window, *, turn, kind="chart") -> rf.Subject:
    """An earlier answer showed this: it goes into the log as the agent records it."""
    s = rf.Subject(kind=kind, source=f"answer:{turn}", channels=list(channels), site=SITE,
                   window=dict(window), turn=turn)
    s.label = rf.label_for(s, ZONE)
    log.append(s)
    return s


class Conversation:
    """A scripted conversation: each turn resolves, and what the answer showed is recorded."""

    def __init__(self):
        self.log = SubjectLog()
        self.turn = 0

    def say(self, message, v=None):
        self.turn += 1
        res = resolve(message, v, self.log)
        rf.note_turn(self.log, message, res, turn=self.turn)
        return res

    def answer_showed(self, channels, window, kind="chart"):
        return shown(self.log, channels, window, turn=self.turn, kind=kind)


DEC3_MORNING = win(at(3, 9), at(3, 11))
ZOOM = win(at(3, 9, 45, 44), at(3, 9, 50, 2))


# ---- RF-1 the subject log --------------------------------------------------------------------


@pytest.fixture
def engine():
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

    from axiom.extensions.builtins.chat.db_models import Base

    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
                        future=True)
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


def _conversation(engine) -> str:
    from axiom.infra.orchestrator.session_db import DatabaseSessionStore

    return DatabaseSessionStore(engine=engine).create().session_id


def test_rf1_the_log_is_stored_with_the_conversation_and_survives_a_reload(engine):
    cid = _conversation(engine)
    log = SubjectLog()
    first = shown(log, [POWER], DEC3_MORNING, turn=1)
    shown(log, [VALVE_A], ZOOM, turn=2)
    log.set_current(first.id)
    SubjectStore(engine=engine).save(cid, log)

    back = SubjectStore(engine=engine).load(cid)  # a new store: nothing held in memory
    assert [s.channels for s in back.entries] == [[POWER], [VALVE_A]]
    assert back.current().id == first.id
    assert back.entries[1].window["from"] == ZOOM["from"]
    assert back.entries[0].label == first.label


def test_rf1_the_log_is_bounded_to_its_declared_size():
    log = SubjectLog()
    for i in range(MAX_SUBJECTS + 15):
        shown(log, [POWER], win(at(3, 9, i % 60), at(3, 10, i % 60)), turn=i)
    assert len(log.entries) == MAX_SUBJECTS
    assert log.entries[-1].turn == MAX_SUBJECTS + 14  # the oldest went first


def test_rf1_the_log_is_content_free():
    # A subject made from a read keeps the read's parameters and never its readings.
    s = rf.subject_from_provenance({"verb": "data.series", "site": SITE, "refs": [POWER],
                                    "window": DEC3_MORNING, "bucket": "1 minutes",
                                    "rows": [{"t": at(3, 9), "value": 12.5}]}, turn=3)
    row = s.to_dict()
    assert set(row) <= rf.SUBJECT_FIELDS
    text = json.dumps(row)
    assert "12.5" not in text and "rows" not in text and "value" not in text.replace("value_range", "")


def test_rf1_the_log_is_deleted_with_the_conversation(engine):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    from axiom.extensions.builtins.chat import api

    api.set_test_engine(engine)
    try:
        router = APIRouter(prefix="/api/v1")
        api.register_routes(router, subpath="/chat")
        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)
        cid = client.post("/api/v1/chat/conversations", json={}).json()["id"]
        log = SubjectLog()
        shown(log, [POWER], DEC3_MORNING, turn=1)
        SubjectStore(engine=engine).save(cid, log)
        assert SubjectStore(engine=engine).load(cid).entries
        assert client.delete(f"/api/v1/chat/conversations/{cid}").status_code == 204
        assert SubjectStore(engine=engine).load(cid).entries == []
    finally:
        api.set_test_engine(None)


# ---- RF-2 the priority order ----------------------------------------------------------------


def test_rf2_selection_then_last_touched_then_focus_then_answers_then_ordinals():
    log = SubjectLog()
    shown(log, [FLOW], win(at(1, 8), at(1, 9)), turn=1)
    shown(log, [POWER], win(at(2, 8), at(2, 9)), turn=2)
    shown(log, [VALVE_B], win(at(4, 8), at(4, 9)), turn=3)
    g1 = chart("c/1", [POWER], ZOOM, whole=DEC3_MORNING)
    g2 = chart("c/2", [FLOW], DEC3_MORNING)
    q = "what peaked in this window?"

    # 1. an explicit selection
    sel = {"graph": "c/2", "window": win(at(3, 10), at(3, 10, 30))}
    res = resolve(q, view(g1, g2, focus="c/1", reason="touched", selection=sel), log)
    assert res.subject.source == "selection"
    assert span(res) == (at(3, 10), at(3, 10, 30))

    # 2. the chart last touched, at its current zoom (not its whole window)
    res = resolve(q, view(g1, g2, focus="c/1", reason="touched"), log)
    assert res.subject.source == "last_touched"
    assert span(res) == (ZOOM["from"], ZOOM["to"])

    # 3. the focused chart
    res = resolve(q, view(g1, g2, focus="c/2"), log)
    assert res.subject.source == "focus" and res.subject.channels == [FLOW]

    # 4. the most recent subject an answer showed
    res = resolve(q, None, log)
    assert res.subject.source == "answer:3" and res.subject.channels == [VALVE_B]

    # 5. earlier ones by ordinal
    assert resolve("show the first one again", None, log).subject.channels == [FLOW]
    assert resolve("and the one before?", None, log).subject.channels == [POWER]
    assert resolve("go back to the second chart", None, log).subject.channels == [POWER]


# ---- RF-3 every reference form family, in data ----------------------------------------------


@pytest.mark.parametrize(("message", "family", "operation"), [
    ("what peaked in this chart?", "deictic", "refer"),
    ("what was the highest value there in that window", "deictic", "refer"),
    ("what were those values doing", "deictic", "refer"),
    ("can you show the same window again", "anaphoric", "refer"),
    ("what was the peak in the window above", "anaphoric", "refer"),
    ("what about the previous one", "ordinal", "refer"),
    ("show the first one", "ordinal", "refer"),
    ("the second chart please", "ordinal", "refer"),
    ("same view, an hour earlier", "time_shift", "shift"),
    ("two hours later", "time_shift", "shift"),
    ("and the day before?", "time_shift", "shift"),
    ("what about the next morning", "time_shift", "shift"),
    ("same time yesterday", "time_shift", "shift"),
    ("broaden it", "window_edit", "widen"),
    ("widen this window", "window_edit", "widen"),
    ("narrow it down", "window_edit", "narrow"),
    ("zoom in", "window_edit", "zoom_in"),
    ("zoom out", "window_edit", "widen"),
    ("extend it to 11:30", "window_edit", "extend"),
    ("also show the flow", "channel_edit", "add_channels"),
    ("add the valves", "channel_edit", "add_channels"),
    ("without the flow", "channel_edit", "remove_channels"),
    ("just power", "channel_edit", "only_channels"),
    ("and the standard deviation?", "carry_forward", "stats"),
    ("with that definition, show me those statistics", "definition", "apply_definition"),
    ("back to the valves", "return", "return"),
    ("compare this with December 8", "compare", "compare"),
    ("no, I meant December 3, not 8", "correction", "correct"),
])
def test_rf3_each_reference_form_family_is_recognised(message, family, operation):
    log = SubjectLog()
    shown(log, [POWER, VALVE_A, VALVE_B], DEC3_MORNING, turn=1)
    res = resolve(message, None, log)
    assert family in res.forms, (message, res.forms)
    assert res.operation == operation, (message, res.operation)


def test_rf3_the_table_is_data_and_ships_every_family():
    assert rf.PHRASES_FILE.name.endswith(".toml") and rf.PHRASES_FILE.exists()
    families = {p.family for p in rf.load_table().phrases}
    assert families >= {"deictic", "anaphoric", "ordinal", "time_shift", "window_edit", "channel_edit",
                        "carry_forward", "definition", "return", "compare", "correction"}


def test_rf3_a_phrase_added_in_data_is_recognised_without_code():
    log = SubjectLog()
    shown(log, [POWER], DEC3_MORNING, turn=1)
    assert resolve("what peaked in yon trace", None, log).subject is None
    table = rf.load_table(extra=[{"family": "deictic", "pattern": r"\byon\s+trace\b", "operation": "refer"}])
    res = resolve("what peaked in yon trace", None, log, table=table)
    assert "deictic" in res.forms and res.subject.channels == [POWER]


@pytest.mark.parametrize(("message", "window"), [
    ("same view, an hour earlier", (at(3, 8), at(3, 10))),
    ("two hours later", (at(3, 11), at(3, 13))),
    ("and the day before?", (at(2, 9), at(2, 11))),
    ("what about the next morning", (at(4, 6), at(4, 12))),
    ("same time yesterday", (at(15, 9), at(15, 11))),
    ("broaden it", (at(3, 8), at(3, 12))),
    ("narrow it down", (at(3, 9, 30), at(3, 10, 30))),
    ("zoom out", (at(3, 8), at(3, 12))),
    ("zoom in", (at(3, 9, 30), at(3, 10, 30))),
    ("extend it to 11:30", (at(3, 9), at(3, 11, 30))),
])
def test_rf3_time_shifts_and_window_edits_move_the_window(message, window):
    log = SubjectLog()
    shown(log, [POWER], DEC3_MORNING, turn=1)
    assert span(resolve(message, None, log)) == window


@pytest.mark.parametrize(("message", "channels"), [
    ("also show the flow", {POWER, VALVE_A, FLOW}),
    ("add the valves", {POWER, VALVE_A, VALVE_B}),
    ("without the flow", {POWER, VALVE_A}),
    ("just power", {POWER}),
])
def test_rf3_channel_edits_change_the_channels(message, channels):
    log = SubjectLog()
    shown(log, [POWER, VALVE_A] + ([FLOW] if "without" in message else []), DEC3_MORNING, turn=1)
    assert set(resolve(message, None, log).subject.channels) == channels


def test_rf3_a_follow_up_naming_only_an_operation_carries_the_last_subject_forward():
    log = SubjectLog()
    shown(log, [POWER], ZOOM, turn=1, kind="stats_result")
    res = resolve("and the standard deviation?", None, log)
    assert res.subject.channels == [POWER] and span(res) == (ZOOM["from"], ZOOM["to"])
    assert res.subject.params["fn"] == "std"


# ---- RF-4 conversation flows ----------------------------------------------------------------


def test_rf4_drill_down_overview_zoom_zoom_statistics():
    c = Conversation()
    assert c.say("show me the power on December 3 from 9am to 11am").subject is None  # nothing to refer to
    c.answer_showed([POWER], DEC3_MORNING)
    r = c.say("zoom in")
    assert span(r) == (at(3, 9, 30), at(3, 10, 30))
    r = c.say("zoom in on 9:45 to 9:50")
    assert span(r) == (at(3, 9, 45), at(3, 9, 50))
    r = c.say("what was the average in that window?")
    assert span(r) == (at(3, 9, 45), at(3, 9, 50)) and r.subject.channels == [POWER]


def test_rf4_comparison_this_day_against_that_day():
    c = Conversation()
    c.answer_showed([POWER], DEC3_MORNING)
    r = c.say("compare this with December 8")
    assert r.operation == "compare"
    windows = [(s.window["from"], s.window["to"]) for s in r.subjects]
    assert windows == [(at(3, 9), at(3, 11)), (at(8, 9), at(8, 11))]
    r = c.say("compare this with the flow")
    assert [s.channels for s in r.subjects] == [[POWER], [FLOW]]


def test_rf4_pivot_same_window_different_channels():
    c = Conversation()
    c.answer_showed([POWER], ZOOM)
    r = c.say("same window for the flow")
    assert r.subject.channels == [FLOW] and span(r) == (ZOOM["from"], ZOOM["to"])


def test_rf4_time_travel_same_view_earlier():
    c = Conversation()
    c.answer_showed([POWER, FLOW], DEC3_MORNING)
    r = c.say("show the same view a day earlier")
    assert span(r) == (at(2, 9), at(2, 11)) and r.subject.channels == [POWER, FLOW]


def test_rf4_return_to_the_first_chart():
    c = Conversation()
    c.answer_showed([POWER], DEC3_MORNING)
    c.say("zoom in")
    c.answer_showed([POWER], win(at(3, 9, 30), at(3, 10, 30)))
    c.say("just the flow")
    c.answer_showed([FLOW], win(at(3, 9, 30), at(3, 10, 30)))
    r = c.say("go back to the first chart")
    assert r.subject.channels == [POWER] and span(r) == (at(3, 9), at(3, 11))


def test_rf4_branching_that_one_means_the_one_last_touched():
    a = chart("c/1", [POWER], DEC3_MORNING, in_view=True)
    b = chart("c/2", [FLOW], win(at(8, 9), at(8, 11)), in_view=True)
    c = Conversation()
    r = c.say("what was the peak in that one?", view(a, b, focus="c/2", reason="touched"))
    assert r.subject.channels == [FLOW] and r.subject.source == "last_touched"
    r = c.say("what was the peak in that one?", view(a, b, focus="c/1", reason="touched"))
    assert r.subject.channels == [POWER]


def test_rf4_definition_reuse_a_rule_typed_earlier_applies_later():
    c = Conversation()
    c.say("Let's define a steady stretch as power within 2% of its mean for 5 minutes.")
    assert c.log.definitions() and "within 2%" in c.log.definitions()[-1].params["rule"]
    c.answer_showed([POWER], DEC3_MORNING)
    r = c.say("with that definition, can you show me those statistics for December 8 from 9am to 11am")
    assert r.operation == "apply_definition"
    assert "within 2%" in r.definition.params["rule"]
    assert span(r) == (at(8, 9), at(8, 11))


def test_rf4_correction_no_i_meant_another_day():
    c = Conversation()
    c.answer_showed([POWER], win(at(8, 9), at(8, 11)))
    r = c.say("no, I meant December 3, not 8")
    assert r.operation == "correct" and span(r) == (at(3, 9), at(3, 11))


def test_rf4_interruption_then_back_to_the_valves():
    c = Conversation()
    c.answer_showed([VALVE_A, VALVE_B], ZOOM)
    c.say("how do I export a table to a spreadsheet?")  # unrelated: refers to nothing
    c.answer_showed([FLOW], DEC3_MORNING)
    r = c.say("back to the valves")
    assert set(r.subject.channels) == {VALVE_A, VALVE_B} and span(r) == (ZOOM["from"], ZOOM["to"])


def test_rf4_a_new_conversation_starts_with_no_subject():
    c = Conversation()
    r = c.say("what was the peak in that window?")
    assert r.subject is None and r.clarify is None
    assert r.facts() == "" and r.lead() == ""


# ---- RF-5 explicit content wins -------------------------------------------------------------


def test_rf5_a_new_date_overrides_the_subjects_day_and_keeps_its_clock():
    log = SubjectLog()
    shown(log, [POWER], win(at(8, 9), at(8, 10)), turn=1)
    assert span(resolve("show that for December 3", None, log)) == (at(3, 9), at(3, 10))


def test_rf5_a_full_window_overrides_the_subjects_window():
    log = SubjectLog()
    shown(log, [POWER], win(at(8, 9), at(8, 10)), turn=1)
    res = resolve("that chart on December 3 from 14:00 to 15:00", None, log)
    assert span(res) == (at(3, 14), at(3, 15))


def test_rf5_a_clock_range_alone_takes_the_subjects_day():
    log = SubjectLog()
    shown(log, [POWER], ZOOM, turn=1)
    assert span(resolve("can you broaden this time window to 9:43 to 9:52", None, log)) == \
        (at(3, 9, 43), at(3, 9, 52))


def test_rf5_a_channel_named_overrides_the_subjects_channels():
    log = SubjectLog()
    shown(log, [POWER], ZOOM, turn=1)
    assert resolve("that window but the flow", None, log).subject.channels == [FLOW]


# ---- RF-6 ambiguity is asked -----------------------------------------------------------------


def test_rf6_two_close_candidates_produce_structured_choices_and_no_subject():
    a = chart("c/1", [POWER], DEC3_MORNING, in_view=True)
    b = chart("c/2", [FLOW], win(at(8, 9), at(8, 11)), in_view=True)
    res = resolve("what was the peak in that chart?", view(a, b))
    assert res.subject is None
    assert res.clarify is not None and len(res.clarify["choices"]) == 2
    for choice in res.clarify["choices"]:
        assert set(choice) >= {"id", "label", "kind", "source"}
    assert res.clarify["question"]


def _gateway():
    from axiom.infra.gateway import CompletionResponse, Gateway

    gw = MagicMock(spec=Gateway)
    gw.available = True
    gw.active_provider = MagicMock()
    gw.active_provider.name = "test"
    gw.active_provider.model = "test-model"
    gw.complete_with_tools.return_value = CompletionResponse(text="It peaked at 41.5 W.", provider="test",
                                                             success=True)
    return gw


def _turn(gateway, tmp_path, question, v, *, log=None, stream=False):
    from axiom.extensions.builtins.chat.headless import HeadlessChat
    from axiom.extensions.builtins.chat.providers.sse_render import SseRenderProvider
    from axiom.infra.bus import EventBus

    frames: list[dict] = []
    chat = HeadlessChat(turn_deadline=30.0, gateway=gateway, bus=EventBus(log_path=tmp_path / "e.jsonl"))
    chat.agent.set_render_provider(SseRenderProvider(frames.append))
    scope = chat.new_scope()
    scope.view_context = v
    scope.subject_log = log if log is not None else SubjectLog()
    text = chat.turn(question, scope=scope, stream=stream)
    return text, scope, frames


@pytest.fixture
def bound(monkeypatch):
    """A site node's data tools, and every call they were asked to run."""
    from axiom.extensions.builtins.chat import bound_tools as bt
    from axiom.extensions.builtins.chat.tools import ToolDef
    from axiom.infra.orchestrator.actions import ActionCategory

    def tool(name):
        return ToolDef(name=name, description=name, category=ActionCategory.READ,
                       parameters={"type": "object", "properties": {}}, source=bt.TOOL_SOURCE_BOUND)

    found = bt.BoundTools(site=SITE, face_url="https://node.example.org",
                          tools={n: tool(n) for n in ("data__show", "data__latest", "data__channels")})
    monkeypatch.setattr(bt, "bound_tools", lambda: found)
    monkeypatch.setattr(vd, "catalogue", lambda: CATALOGUE)
    calls: list[tuple[str, dict]] = []

    def execute(name, params):
        calls.append((name, dict(params)))
        if name == "data__latest":
            return {"ok": True, "value": {"data": {"readings": [
                {"feed": FEED, "channel": params.get("channel"), "unit": "W", "ts": at(16, 14), "value": 1.0}]}}}
        return {"ok": True, "value": {"data": {
            "series": [{"t": at(3, 9, 47), "value": 41.5, "unit": "W"}],
            "bucket": "1 minutes", "window": {"start": params.get("start"), "end": params.get("end")}}}}

    monkeypatch.setattr(bt, "execute", execute)
    return calls


TOUCHED = view(chart("c/1", [POWER], ZOOM, whole=DEC3_MORNING, message="m1"), focus="c/1", reason="touched")


def test_rf6_an_ambiguous_turn_asks_and_reads_nothing(tmp_path, bound):
    gw = _gateway()
    a = chart("c/1", [POWER], DEC3_MORNING, in_view=True)
    b = chart("c/2", [FLOW], win(at(8, 9), at(8, 11)), in_view=True)
    text, scope, frames = _turn(gw, tmp_path, "what was the peak in that chart?", view(a, b))
    assert bound == []  # no tool call, no read
    gw.complete_with_tools.assert_not_called()
    gw.stream_with_tools.assert_not_called()
    asked = [f["clarify"] for f in frames if "clarify" in f]
    assert len(asked) == 1 and len(asked[0]["choices"]) == 2
    assert asked[0]["ask"] == "what was the peak in that chart?"
    assert text.startswith(asked[0]["question"])


def test_rf6_a_typed_pick_after_the_question_answers_the_original_question(tmp_path, bound):
    gw = _gateway()
    a = chart("c/1", [POWER], DEC3_MORNING, in_view=True)
    b = chart("c/2", [FLOW], win(at(8, 9), at(8, 11)), in_view=True)
    v = view(a, b)
    log = SubjectLog()
    _turn(gw, tmp_path, "what was the peak in that chart?", v, log=log)
    choice = log.pending()[1]
    log.set_current(choice.id, pinned=True)  # the web app's chip button: PUT .../subject
    _turn(gw, tmp_path, "what was the peak in that chart?", v, log=log)
    reads = [p for n, p in bound if n == "data__show"]
    assert reads and {p["target"] for p in reads} == {"flow"}
    assert {(p["start"], p["end"]) for p in reads} == {(at(8, 9), at(8, 11))}


# ---- RF-7 the data tool receives the resolved window and site ------------------------------


def test_rf7_the_preread_uses_the_resolved_window_and_site_never_today(tmp_path, bound):
    _turn(_gateway(), tmp_path, "what was the peak in this window?", TOUCHED)
    shows = [p for n, p in bound if n == "data__show"]
    assert shows, bound
    assert all(p["start"] == ZOOM["from"] and p["end"] == ZOOM["to"] for p in shows)
    assert all(p.get("site") == SITE for p in shows)
    assert "data__latest" not in {n for n, _ in bound}


def test_rf7_a_model_tool_call_gets_the_resolved_window_as_its_defaults(tmp_path, bound):
    from axiom.infra.gateway import CompletionResponse, ToolUseBlock

    gw = _gateway()
    replies = [
        CompletionResponse(text="", provider="test", success=True, stop_reason="tool_use",
                           tool_use=[ToolUseBlock(tool_id="t1", name="data__show",
                                                  input={"target": "power", "fn": "std"})]),
        CompletionResponse(text="The standard deviation was 2 W.", provider="test", success=True),
    ]
    gw.complete_with_tools.side_effect = lambda *a, **k: replies.pop(0) if len(replies) > 1 else replies[0]
    log = SubjectLog()
    shown(log, [POWER], ZOOM, turn=1, kind="stats_result")
    _turn(gw, tmp_path, "and the standard deviation?", None, log=log)
    std = [p for n, p in bound if n == "data__show" and p.get("fn") == "std"]
    assert std == [{"target": "power", "fn": "std", "start": ZOOM["from"], "end": ZOOM["to"], "site": SITE}]


def test_rf7_defaults_never_replace_what_a_call_said():
    res = resolve("what was the peak in this window?", TOUCHED)
    params = {"target": "power", "start": at(1, 0), "end": at(2, 0)}
    rf.apply_tool_defaults("data__show", params, res)
    assert params["start"] == at(1, 0) and params["end"] == at(2, 0) and params["site"] == SITE
    series = {"table": "t", "column": "value"}
    rf.apply_tool_defaults("data__series", series, res)
    assert series["window"] == {"column": "ts", "start": ZOOM["from"], "end": ZOOM["to"]}
    other = {"query": "x"}
    rf.apply_tool_defaults("search_docs", other, res)
    assert other == {"query": "x"}


# ---- RF-8 the answer's first line states the subject ----------------------------------------


def test_rf8_the_first_line_says_what_was_used(tmp_path, bound):
    text, _scope, _frames = _turn(_gateway(), tmp_path, "what was the peak in this window?", TOUCHED)
    first = text.splitlines()[0]
    assert first.startswith("Power, 3 Dec 09:45:44–09:50:02 CST"), first
    assert first.endswith("as on your chart.")


def test_rf8_streamed_the_first_line_is_sent_first(tmp_path, bound):
    gw = _gateway()

    def streamed(*a, **k):
        from axiom.infra.gateway import StreamChunk

        yield StreamChunk(type="text", text="It peaked at 41.5 W.")
        yield StreamChunk(type="done", text="")

    gw.stream_with_tools.side_effect = streamed
    text, _scope, frames = _turn(gw, tmp_path, "what was the peak in this window?", TOUCHED, stream=True)
    chunks = [f["chunk"] for f in frames if "chunk" in f]
    assert chunks and chunks[0].startswith("Power, 3 Dec 09:45:44–09:50:02 CST")
    assert text.splitlines()[0].startswith("Power, 3 Dec")


# ---- RF-9 the subject-chip contract ---------------------------------------------------------


def test_rf9_the_turn_sends_the_current_subject_for_the_chip(tmp_path, bound):
    _text, scope, frames = _turn(_gateway(), tmp_path, "what was the peak in this window?", TOUCHED)
    sent = [f["subject"] for f in frames if "subject" in f]
    assert sent, frames
    chip = sent[-1]
    assert set(chip) >= {"id", "label", "kind", "source", "window", "channels", "site"}
    assert chip["window"]["from"] == ZOOM["from"] and chip["window"]["zone"] == "America/Chicago"
    assert scope.subject_log.current().id == chip["id"]


def test_rf9_the_subject_can_be_read_set_and_cleared_over_http(engine):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    from axiom.extensions.builtins.chat import api

    api.set_test_engine(engine)
    try:
        router = APIRouter(prefix="/api/v1")
        api.register_routes(router, subpath="/chat")
        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)
        cid = client.post("/api/v1/chat/conversations", json={}).json()["id"]
        log = SubjectLog()
        first = shown(log, [POWER], DEC3_MORNING, turn=1)
        second = shown(log, [FLOW], ZOOM, turn=2)
        SubjectStore(engine=engine).save(cid, log)

        got = client.get(f"/api/v1/chat/conversations/{cid}/subject").json()
        assert got["subject"]["id"] == second.id
        assert [s["id"] for s in got["subjects"]] == [first.id, second.id]
        assert client.get(f"/api/v1/chat/conversations/{cid}").json()["subject"]["id"] == second.id

        put = client.put(f"/api/v1/chat/conversations/{cid}/subject", json={"id": first.id})
        assert put.status_code == 200 and put.json()["subject"]["id"] == first.id
        assert put.json()["subject"]["source"] == "answer:1"
        assert SubjectStore(engine=engine).load(cid).current().id == first.id
        assert client.put(f"/api/v1/chat/conversations/{cid}/subject", json={"id": "nope"}).status_code == 404

        assert client.delete(f"/api/v1/chat/conversations/{cid}/subject").status_code == 204
        assert client.get(f"/api/v1/chat/conversations/{cid}/subject").json()["subject"] is None
    finally:
        api.set_test_engine(None)


# ---- RF-10 an older web app -----------------------------------------------------------------


def test_rf10_an_older_view_without_the_new_fields_still_resolves():
    old = vd.parse_view_context({
        "schema": vd.SCHEMA, "app": "web", "route": "#/charts", "screen": "charts", "actions": [],
        "groups": [{"id": "g", "graphs": [{"key": "g/1", "site": SITE, "series": [POWER],
                                           "window": DEC3_MORNING}]}], "focus": "g/1"})
    res = resolve("what peaked in this chart?", old)
    assert res.subject.source == "focus" and span(res) == (at(3, 9), at(3, 11))
    assert res.subject.value_range is None


def test_rf10_a_summary_only_view_or_none_falls_back_to_the_log():
    log = SubjectLog()
    shown(log, [POWER], ZOOM, turn=1)
    legacy = vd.parse_view_context({"surface": "charts", "summary": "One chart of power."})
    assert resolve("what peaked in that window?", legacy, log).subject.source == "answer:1"
    assert resolve("what peaked in that window?", None, log).subject.source == "answer:1"


def test_rf10_the_new_view_fields_are_kept_bounded():
    v = view(chart("c/1", [POWER], ZOOM, whole=DEC3_MORNING, message="m7", in_view=True,
                   value_range={"W": [10.0, 50.0]}), focus="c/1", reason="touched")
    g = vd.graph(v, "c/1")
    assert g["whole"] == DEC3_MORNING and g["message"] == "m7" and g["in_view"] is True
    assert g["value_range"] == {"W": [10.0, 50.0]}
    assert v["focus_reason"] == "touched"
    res = resolve("what peaked in this window?", v)
    assert res.subject.value_range == {"W": [10.0, 50.0]}


# ---- the 2026-12-16 sequence, as a regression ----------------------------------------------


def test_regression_the_2026_12_16_sequence_never_needs_the_window_restated():
    c = Conversation()
    c.say("Let's define a steady stretch as power within 2% of its mean for 5 minutes.")
    c.say("show me the power on December 3 from 9am to 11am")
    c.answer_showed([POWER], DEC3_MORNING)
    first = view(chart("c/1", [POWER], DEC3_MORNING, message="m2", in_view=True), focus="c/1", reason="latest")

    r = c.say("show me also the valve positions for the time in this window", first)
    assert set(r.subject.channels) == {POWER, VALVE_A, VALVE_B} and span(r) == (at(3, 9), at(3, 11))
    c.answer_showed(r.subject.channels, DEC3_MORNING)

    # He zooms the second chart to 09:45:44-09:50:02 and asks, without typing the window.
    zoomed = view(chart("c/1", [POWER], DEC3_MORNING, message="m2"),
                  chart("c/2", [POWER, VALVE_A, VALVE_B], ZOOM, whole=DEC3_MORNING, message="m3"),
                  focus="c/2", reason="touched")
    r = c.say("can you zoom in on the valve position during that time", zoomed)
    assert span(r) == (ZOOM["from"], ZOOM["to"])
    assert set(r.subject.channels) == {VALVE_A, VALVE_B}
    assert "09:45:44–09:50:02" in r.lead()
    c.answer_showed(r.subject.channels, ZOOM)

    r = c.say("can you broaden this time window to 9:43 to 9:52")
    assert span(r) == (at(3, 9, 43), at(3, 9, 52))
    c.answer_showed(r.subject.channels, win(at(3, 9, 43), at(3, 9, 52)), kind="stats_result")

    r = c.say("with that definition, can you show me those statistics for December 3 from 9am to 11am")
    assert "within 2%" in r.definition.params["rule"]
    assert span(r) == (at(3, 9), at(3, 11))
    assert "within 2%" in r.facts()


def test_the_facts_block_names_the_subject_and_forbids_a_default_window():
    res = resolve("what was the peak in this window?", TOUCHED)
    facts = res.facts()
    assert ZOOM["from"] in facts and ZOOM["to"] in facts and SITE in facts
    assert "not read today" in facts
    assert res.lead() in facts


def test_a_lead_names_where_it_came_from():
    log = SubjectLog()
    shown(log, [POWER], ZOOM, turn=1)
    assert resolve("what was the peak in that window?", None, log).lead().endswith("as in the answer above.")
    sel = view(chart("c/1", [POWER], DEC3_MORNING), focus="c/1", selection={"graph": "c/1", "window": ZOOM})
    assert resolve("what peaked in this?", sel).lead().endswith("as you selected.")

