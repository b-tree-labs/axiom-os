# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A request to set a chart's setting is answered by the turn itself, in the planner's words.

The planner already knows what changed and what it was, or why nothing did. Handing those
sentences to a model to repeat adds a way to get them wrong and a way to fail: a turn whose
model did not answer never finished, so the page never applied the change it had been sent.
So the turn says the sentences itself and no model is called. Nor does the turn lead with
the chart the request names: the person asked to change a chart on their screen, not to be
shown it again in the conversation.

A screen with many charts is described to chat in less detail (the focused chart whole, the
others by their names and settings), so a chart can still be named when it is not in focus.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from axiom.extensions.builtins.chat import view_drive as vd
from axiom.extensions.builtins.chat.headless import HeadlessChat
from axiom.extensions.builtins.chat.providers.sse_render import SseRenderProvider
from axiom.infra.bus import EventBus
from axiom.infra.gateway import CompletionResponse, Gateway

from .test_chat_sets_a_chart_setting_by_name import _setting, _view, _windows


@pytest.fixture
def gateway():
    gw = MagicMock(spec=Gateway)
    gw.available = True
    gw.active_provider = MagicMock()
    gw.active_provider.name = "test"
    gw.active_provider.model = "test-model"
    gw.complete_with_tools.return_value = CompletionResponse(text="a model's words", provider="test", success=True)
    return gw


def _turn(gateway, tmp_path, question, view, *, stream=True):  # noqa: ANN001
    frames: list[dict] = []
    chat = HeadlessChat(turn_deadline=30.0, gateway=gateway, bus=EventBus(log_path=tmp_path / "e.jsonl"))
    chat.agent.set_render_provider(SseRenderProvider(frames.append))
    scope = chat.new_scope()
    scope.view_context = view
    text = chat.turn(question, scope=scope, stream=stream)
    return text, scope, frames


def _said(frames) -> str:  # noqa: ANN001
    return "".join(str(f.get("chunk") or "") for f in frames) + "".join(
        str((f.get("message") or {}).get("content") or "") for f in frames if isinstance(f.get("message"), dict))


def test_a_change_is_sent_and_said_and_no_model_is_asked(gateway, tmp_path) -> None:  # noqa: ANN001
    text, scope, frames = _turn(gateway, tmp_path, "show Surface temperatures with 10-minute means", _view())
    sent = [f["ui_command"] for f in frames if "ui_command" in f]
    assert [(c["graph"], c["control"], c["value"]) for c in sent] == [("k1/g2", "window-length", 600)]
    want = "Surface temperatures against the room: window length is now 10 min; it was 30 min."
    assert text == want and want in _said(frames)
    assert not gateway.complete_with_tools.called
    assert scope.session.messages[-1].role == "assistant" and scope.session.messages[-1].content == want


def test_a_refusal_is_said_whole_and_nothing_is_sent(gateway, tmp_path) -> None:  # noqa: ANN001
    text, _scope, frames = _turn(gateway, tmp_path, "use 20 hour windows on Surface temperatures", _view())
    assert not [f for f in frames if "ui_command" in f]
    assert "1 min to 12 h" in text and "Nothing was changed." in text
    assert not gateway.complete_with_tools.called


def test_a_name_two_charts_share_asks_which_without_a_model(gateway, tmp_path) -> None:  # noqa: ANN001
    text, _scope, frames = _turn(gateway, tmp_path, "use 10 minute windows on the room", _view(), stream=False)
    assert "Which one?" in text and "Nothing was changed." in text
    assert not [f for f in frames if "ui_command" in f] and not gateway.complete_with_tools.called


def test_the_turn_does_not_lead_with_the_chart_it_was_asked_to_change(gateway, tmp_path, monkeypatch) -> None:  # noqa: ANN001
    from axiom.extensions.builtins.chat import agent as agent_mod

    led: list[str] = []
    monkeypatch.setattr(agent_mod.ChatAgent, "_begin_prebuilt_chart",
                        lambda self, question, **kw: led.append(question) or "")
    _turn(gateway, tmp_path, "show Surface temperatures with 10-minute means", _view())
    assert led == []
    _turn(gateway, tmp_path, "what was the peak yesterday?", _view(), stream=False)
    assert led == ["what was the peak yesterday?"]


def test_any_other_request_still_reaches_the_model(gateway, tmp_path) -> None:  # noqa: ANN001
    text, _scope, _frames = _turn(gateway, tmp_path, "hello there", _view(), stream=False)
    assert gateway.complete_with_tools.called and text.endswith("a model's words")


def _many(n: int):  # noqa: ANN202
    channels = [{"value": f"loop:T{i}", "label": f"Thermocouple {i} on the long wall"} for i in range(40)]
    ref = _setting("reference", "Reference", "loop:T0", type="dropdown", options=channels)
    replay = {"id": "replay", "type": "playback", "label": "Replay the day", "value": 0,
              "options": [{"value": i, "label": f"{i:02d}:00 on the day of the run"} for i in range(48)]}
    return [{"key": f"k1/x{i}", "name": f"Wall sensor {i} against the room", "site": "site-a", "series": [f"role-x{i}"],
             "controls": [replay, *_windows(), ref],
             "drawn": {"points": 400, "notes": ["a long note about what was drawn " * 6]}} for i in range(n)]


def test_a_crowded_screen_still_names_every_chart_and_its_settings() -> None:
    view = _view(extra=_many(20))
    assert view["truncated"] is True
    graphs = vd.graphs_of(view)
    # Every chart is still there by name, with its settings; the focused one is whole.
    assert len(graphs) >= 24
    far = next(g for g in graphs if g["key"] == "k1/x15")
    assert {c["id"] for c in far["controls"]} >= {"window-length", "windows-from", "reference"}
    assert all(c["id"] != "replay" for c in far["controls"])
    focus = next(g for g in graphs if g["key"] == "k1/g1")
    assert [c["id"] for c in focus["controls"]][0] == "window-length"


def test_a_setting_of_a_chart_out_of_focus_on_a_crowded_screen_is_set_by_name() -> None:
    view = _view(extra=_many(20))
    plan = vd.plan_ui_commands("use 10 minute windows on Wall sensor 15", view)
    assert [(c["graph"], c["control"], c["value"]) for c in plan.commands] == [("k1/x15", "window-length", 600)]
    # A choice whose list was cut to fit is still checked, against the same setting's list on the
    # chart that kept it (the one in focus is always sent whole).
    view = vd.parse_view_context({"schema": vd.SCHEMA, "app": "web", "route": "#/chart", "screen": "charts",
                                  "actions": list(vd.ACTIONS), "focus": "k1/x0",
                                  "groups": [{"id": "k1", "name": "Run study", "graphs": _many(20)}]})
    far = next(g for g in vd.graphs_of(view) if g["key"] == "k1/x15")
    cut = next(c for c in far["controls"] if c["id"] == "reference")
    assert cut.get("options_cut") is True and cut.get("options_of") == "k1/x0" and "options" not in cut
    plan = vd.plan_ui_commands("use Thermocouple 3 on the long wall as the reference on Wall sensor 15", view)
    assert [(c["graph"], c["control"], c["value"]) for c in plan.commands] == [("k1/x15", "reference", "loop:T3")]
    plan = vd.plan_ui_commands("use Pump as the reference on Wall sensor 15", view)
    assert plan.commands == [] and "nothing was changed" in plan.note.lower()


def test_a_long_list_is_kept_on_one_chart_when_the_chart_in_focus_has_none() -> None:
    # Focus is on a chart with no reference at all. Each list of choices is told once, by the
    # first chart that has it, and a chart with another list (three channels, not forty) keeps
    # its own: a reference asked for is checked against the list that chart really takes.
    view = _view(extra=_many(20))
    assert view["focus"] == "k1/g1"
    plan = vd.plan_ui_commands("use Thermocouple 7 on the long wall as the reference on Wall sensor 15", view)
    assert [(c["graph"], c["control"], c["value"]) for c in plan.commands] == [("k1/x15", "reference", "loop:T7")]
    plan = vd.plan_ui_commands("use Second as the reference on Surface temperatures", view)
    assert [(c["graph"], c["control"], c["value"]) for c in plan.commands] == [("k1/g2", "reference", "loop:T2")]
    plan = vd.plan_ui_commands("use Second as the reference on Wall sensor 15", view)
    assert plan.commands == [] and "nothing was changed" in plan.note.lower()
