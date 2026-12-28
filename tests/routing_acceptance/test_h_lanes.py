# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Routing build plan, each model keeps its own append-only lane (spec-routing-strategies C22;
ADR-272 D2 and D7; ADR-233; C7, C8).

A provider's prompt cache belongs to one model and one exact prefix. With ``routing.lanes`` on, a
conversation gives each model that serves it a thread that only grows, and a rule-built brief
crosses between them.

- LN-1: a hard turn is answered by the expert lane from a brief; the home lane's next request is
  what it would have been, plus the appended turns.
- LN-2: the second expert turn's request begins with the first expert request and its answer.
- LN-3: a lane never crosses the guard, and the plan says why there is none.
- LN-4: the brief is deterministic and bounded; the bounded read returns a named earlier turn and
  is refused past its budget.
- LN-5: sub-agent prefix rules (a) to (c).
- LN-6: a sub-agent's class and effort come from the kinds-of-work table at spawn and are held.
- LN-7: siblings that share a prefix wait for the first call's cache write, or a bounded time.
- LN-8: the layered prefix: the same bytes across two turns, and across two conversations of one
  person, down to the layer that differs.
- LN-9: switching is priced; unknown prices fall back to the fixed rule; the estimate is on the plan.
- LN-10: off by default; the comparison harness emits paired content-free rows.
"""

from __future__ import annotations

import json
import threading

import pytest

from axiom.infra.trace import session_scope
from tests.routing_acceptance import test_g_model_by_kind as mk
from tests.test_gateway import _gateway_with_providers

_hermetic = mk._hermetic  # the same hermetic settings, audit path and actor as the MK rows
_p = mk._p

_EASY = "What time does the library open?"
_HARD = "Prove the lemma step by step"


def _history(n):
    """``n`` finished everyday turns, in the format chat sends."""
    out = []
    for i in range(1, n + 1):
        out.append({"role": "user", "content": f"everyday question {i} " + "w " * 40})
        out.append({"role": "assistant", "content": f"everyday answer {i} " + "w " * 40})
    return out


def _pair(**kw):
    """A home model and a stronger one; by priority alone the home model takes every call."""
    return [_p("home", "standard", 1, **kw), _p("expert", "smartest", 2, **kw)]


def _send(g, kind, messages, session="conv-1", tier="public"):
    with session_scope(session), g.turn(surface="app"), g.effort(mk._decide(kind)):
        out = g.complete_with_tools(messages, system="SYSTEM", routing_tier=tier)
        plan = g._turn_state().route.to_dict()
    return out, plan


def _sent_messages(payload):
    """The request's messages without the system message."""
    return [m for m in payload["messages"] if m.get("role") != "system"]


def _canon(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


# ---------------------------------------------------------------------------
# LN-1
# ---------------------------------------------------------------------------


def test_ln_1_a_hard_turn_is_answered_by_the_expert_lane_from_a_brief(monkeypatch):
    mk._SETTINGS["routing.lanes"] = True
    mk._SETTINGS["routing.lanes.brief_turns"] = 2
    g = _gateway_with_providers(_pair(), monkeypatch)
    sent = mk._answering(monkeypatch)

    history = _history(5)
    turn1 = [*history, {"role": "user", "content": _EASY}]
    out, plan = _send(g, "everyday_question", turn1)
    assert out.provider == "home" and "lane" in plan and plan["lane"]["mode"] == "home"

    turn2 = [*turn1, {"role": "assistant", "content": "ok"}, {"role": "user", "content": _HARD}]
    before = _canon(turn2)
    out, plan = _send(g, "hard_reasoning", turn2)
    assert out.provider == "expert"
    assert (plan["rule"], plan["lane"]["mode"], plan["model_fit"]["continuity"]) == (
        "expert_lane",
        "expert",
        "expert_lane",
    )
    assert _canon(turn2) == before  # the caller's history is never rewritten
    host, payload = sent[-1]
    expert_request = _sent_messages(payload)
    assert host == "expert" and len(expert_request) == 1  # one brief, not the history
    text = expert_request[0]["content"]
    assert _HARD in text and "everyday question 5" in text and _EASY in text  # the last two turns
    assert "everyday question 4" not in text and "everyday question 1" not in text
    brief = plan["lane"]["brief"]
    assert brief["turns_included"] == 2 and brief["turns_total"] == 6
    assert len(brief["sha256"]) == 64 and "everyday" not in json.dumps(brief)  # content-free
    assert plan["lane"]["run_id"].startswith("run_") and plan["lane"]["use"] == 1

    # the next turn goes home, and its request is the earlier home request plus the appended turns
    turn3 = [*turn2, {"role": "assistant", "content": "ok"}, {"role": "user", "content": _EASY}]
    out, plan = _send(g, "everyday_question", turn3)
    assert out.provider == "home" and plan["model_fit"]["continuity"] == "kept"
    home_calls = [_sent_messages(p) for h, p in sent if h == "home"]
    assert home_calls[-1] == turn3
    assert _canon(home_calls[-1]).startswith(_canon(home_calls[0])[:-1])  # byte for byte, then more
    # the answer is an ordinary assistant turn in the home lane, and the route was recorded
    assert turn3[len(turn2)] == {"role": "assistant", "content": "ok"}
    rows = [r for r in mk._rows() if r["session_id"] == "conv-1"]
    assert [(r["lane"], r["continuity"]) for r in rows] == [
        ("home", "new_conversation"),
        ("expert", "expert_lane"),
        ("home", "kept"),
    ]


# ---------------------------------------------------------------------------
# LN-2
# ---------------------------------------------------------------------------


def test_ln_2_the_second_expert_request_begins_with_the_first_and_its_answer(monkeypatch):
    mk._SETTINGS["routing.lanes"] = True
    g = _gateway_with_providers(_pair(), monkeypatch)
    sent = mk._answering(monkeypatch)

    t1 = [{"role": "user", "content": _EASY}]
    _send(g, "everyday_question", t1)
    t2 = [*t1, {"role": "assistant", "content": "ok"}, {"role": "user", "content": _HARD}]
    _send(g, "hard_reasoning", t2)
    # a tool round inside the expert's turn stays on the expert, after the same brief
    call = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "look", "arguments": "{}"}}
        ],
    }
    result = {"role": "tool", "tool_call_id": "c1", "name": "look", "content": "seven"}
    _send(g, "hard_reasoning", [*t2, call, result])
    t3 = [
        *t2,
        call,
        result,
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": _EASY},
    ]
    _send(g, "everyday_question", t3)
    t4 = [
        *t3,
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": _HARD + " again"},
    ]
    out, plan = _send(g, "hard_reasoning", t4)

    expert = [_sent_messages(p) for h, p in sent if h == "expert"]
    assert len(expert) == 3 and out.provider == "expert"
    first, round2, second = expert
    assert round2[: len(first)] == first and round2[len(first) :] == [call, result]
    grown = [*round2, {"role": "assistant", "content": "ok"}]
    assert second[: len(grown)] == grown  # the first request and its answer, byte for byte
    assert _canon(second).startswith(_canon(grown)[:-1])
    assert len(second) == len(grown) + 1 and _HARD + " again" in second[-1]["content"]
    # the second brief does not repeat the turn the expert already holds
    assert "[turn 2]" not in second[-1]["content"] and "[turn 3]" in second[-1]["content"]
    assert plan["lane"]["use"] == 2 and plan["lane"]["brief"]["turns_in_lane"] == 1


# ---------------------------------------------------------------------------
# LN-3
# ---------------------------------------------------------------------------


def test_ln_3_a_lane_never_crosses_the_guard_and_the_plan_says_why(monkeypatch):
    monkeypatch.setenv("AXIOM_AUDIT_HMAC_KEY", "k" * 32)  # a controlled request needs the node's audit key (#2115)
    mk._SETTINGS["routing.lanes"] = True
    g = _gateway_with_providers(
        [
            _p(
                "cleared",
                "standard",
                1,
                tier="export_controlled",
                endpoint="http://localhost:8000/v1",
            ),
            _p("expert", "smartest", 2, tier="public"),
        ],
        monkeypatch,
    )
    sent = mk._answering(monkeypatch)
    t1 = [{"role": "user", "content": _EASY}]
    _send(g, "everyday_question", t1, tier="export_controlled")
    t2 = [*t1, {"role": "assistant", "content": "ok"}, {"role": "user", "content": _HARD}]
    out, plan = _send(g, "hard_reasoning", t2, tier="export_controlled")
    assert out.provider == "cleared" and all(h.startswith("localhost") for h, _ in sent)
    assert (plan["lane"]["mode"], plan["lane"]["reason"]) == ("home", "no_stronger_survivor")
    assert plan["lane"]["brief"] is None
    assert {"option": "expert", "reason": "posture"} in plan["removed"]
    assert plan["model_fit"]["continuity"] == "kept_nothing_higher"


# ---------------------------------------------------------------------------
# LN-4
# ---------------------------------------------------------------------------


def test_ln_4_the_brief_is_deterministic_and_bounded_and_the_read_is_budgeted():
    from axiom.llm import lanes

    messages = [*_history(8), {"role": "user", "content": _HARD}]
    a = lanes.build_brief(messages, max_turns=3, max_tokens=10_000)
    b = lanes.build_brief([dict(m) for m in messages], max_turns=3, max_tokens=10_000)
    assert a.message == b.message and a.record == b.record  # byte-stable for the same inputs
    text = a.message["content"]
    assert [f"everyday question {i} " in text for i in range(1, 9)] == [False] * 5 + [True] * 3
    assert text.rstrip().endswith(_HARD)
    assert (a.record["turns_included"], a.record["first_turn"], a.record["last_turn"]) == (3, 6, 8)

    # the token bound stops before the turn that does not fit, and never cuts one in half
    small = lanes.build_brief(messages, max_turns=8, max_tokens=120)
    assert 0 < small.record["turns_included"] < 8
    assert small.record["projection_tokens"] <= 120
    assert "everyday question 1 " not in small.message["content"]

    # a summary that already exists is used in place of the turns; no model is called to make one
    summed = lanes.build_brief(
        messages, summary="Earlier: opening hours were discussed.", goal="Ship the proof"
    )
    assert "opening hours were discussed" in summed.message["content"]
    assert "Ship the proof" in summed.message["content"]
    assert "everyday question 8" not in summed.message["content"]
    assert summed.record["summary_used"] is True and summed.record["turns_included"] == 0

    # a large tool result of this turn is passed by reference
    big = "row " * 5000
    rounds, refs = lanes.by_reference(
        [{"role": "tool", "tool_call_id": "c", "name": "t", "content": big}], inline_chars=400
    )
    assert len(rounds[0]["content"]) < 700 and "handle=result:" in rounds[0]["content"]
    assert list(refs.values()) == [big]

    # the bounded read: a named earlier turn, then refused past its budget
    reader = lanes.LaneReader(messages, refs=refs, max_reads=2)
    got = reader.read("turn:2")
    assert (
        got["ok"] and "everyday question 2 " in got["text"] and "everyday answer 2 " in got["text"]
    )
    handle = next(iter(refs))
    assert reader.read(handle, (0, 8))["text"] == "row row "
    refused = reader.read("turn:3")
    assert refused["ok"] is False and refused["unmet"][0]["id"] == "read_budget_exhausted"
    assert lanes.LaneReader(messages).read("turn:99")["unmet"][0]["id"] == "unknown_handle"
    assert (
        lanes.LaneReader(messages).read("turn:9")["unmet"][0]["id"] == "unknown_handle"
    )  # this turn
    assert lanes.READ_TOOL["function"]["name"] == "read_turns"


# ---------------------------------------------------------------------------
# LN-5
# ---------------------------------------------------------------------------


def _tools(*names):
    return [{"type": "function", "function": {"name": n, "parameters": {}}} for n in names]


def test_ln_5_sub_agent_prefix_rules():
    from axiom.agents.runs import spawn

    parent = spawn.ParentContext(
        model="model-a",
        system="PARENT SYSTEM",
        tools=_tools("zeta", "alpha"),
        messages=[*_history(3), {"role": "user", "content": _EASY}],
    )
    # (a) every sub-agent of a type starts from one byte-identical prefix, whatever order the
    # tools arrived in
    one = spawn.plan_spawn(
        "worker", "Count the files", system="WORKER", tools=_tools("b", "a"), model="model-a"
    )
    two = spawn.plan_spawn(
        "worker", "Something else", system="WORKER", tools=_tools("a", "b"), model="model-a"
    )
    assert one.prefix_sha256 == two.prefix_sha256 and len(one.prefix_sha256) == 64
    assert [t["function"]["name"] for t in one.tools] == ["a", "b"]
    assert one.context == "fresh" and one.messages == [
        {"role": "user", "content": "Count the files"}
    ]
    other = spawn.plan_spawn(
        "reviewer", "x", system="REVIEWER", tools=_tools("a", "b"), model="model-a"
    )
    assert other.prefix_sha256 != one.prefix_sha256

    # (b) a fork on the parent's model keeps the parent's prefix byte for byte
    fork = spawn.plan_spawn("worker", "Continue", parent=parent, fork=True, model="model-a")
    assert fork.context == "fork" and fork.system == parent.system and fork.tools == parent.tools
    assert fork.messages[: len(parent.messages)] == parent.messages
    assert fork.messages[len(parent.messages) :] == [{"role": "user", "content": "Continue"}]
    assert fork.prefix_sha256 == spawn.prefix_sha256(parent.system, parent.tools, ordered=False)

    # (c) a sub-agent on another model gets a brief, never the parent's history
    moved = spawn.plan_spawn(
        "worker",
        "Continue",
        parent=parent,
        fork=True,
        model="model-b",
        system="WORKER",
        tools=_tools("b", "a"),
    )
    assert moved.context == "brief" and moved.reason == "another_model"
    assert len(moved.messages) == 1 and "Continue" in moved.messages[0]["content"]
    assert moved.brief["turns_total"] == 4 and moved.prefix_sha256 == one.prefix_sha256


# ---------------------------------------------------------------------------
# LN-6
# ---------------------------------------------------------------------------


def test_ln_6_class_and_effort_come_from_the_table_at_spawn_and_are_held():
    from dataclasses import FrozenInstanceError

    from axiom.agents.runs import spawn
    from axiom.llm.effort_seat import load_strategy

    hard = spawn.plan_spawn("worker", _HARD, system="W", tools=[], model="m")
    assert (hard.kind, hard.model_class, hard.effort) == ("hard_reasoning", "smartest", "high")
    easy = spawn.plan_spawn(
        "worker", "Good morning", system="W", tools=[], model="m", question_kind="conversation"
    )
    assert (easy.kind, easy.model_class, easy.effort) == ("conversation", "simple", "none")
    # the table is the strategy's: a site's row is what a spawn gets
    site = load_strategy(
        {"kinds": {"hard_reasoning": {"model_class": "smart", "effort": "medium"}}}
    )
    changed = spawn.plan_spawn("worker", _HARD, system="W", tools=[], model="m", strategy=site)
    assert (changed.model_class, changed.effort) == ("smart", "medium")
    # held for the run: the plan cannot be changed, and a later message does not decide again
    with pytest.raises(FrozenInstanceError):
        hard.effort = "low"
    assert spawn.held(hard, "Good morning") == ("smartest", "high")


# ---------------------------------------------------------------------------
# LN-7
# ---------------------------------------------------------------------------


def test_ln_7_siblings_wait_for_the_first_cache_write_or_a_bounded_time():
    from axiom.agents.runs import spawn

    gate = spawn.PrefixGate(max_wait_s=5.0)
    order: list[str] = []
    first = gate.enter("model-a", "prefix-1")
    assert first.leader and first.waited_s == 0.0

    def sibling(name):
        ticket = gate.enter("model-a", "prefix-1")
        order.append(f"{name}:{'leader' if ticket.leader else 'after_write'}")

    threads = [threading.Thread(target=sibling, args=(n,)) for n in ("b", "c")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(0.2)
    assert order == [] and all(t.is_alive() for t in threads)  # held while the write is in flight
    order.append("write_done")
    first.done()
    for t in threads:
        t.join(2)
    assert order[0] == "write_done" and sorted(order[1:]) == ["b:after_write", "c:after_write"]

    # another prefix, or another model, does not wait
    assert gate.enter("model-a", "prefix-2").leader and gate.enter("model-b", "prefix-1").leader

    # a write that never completes holds a sibling only for the bounded wait
    clock = iter([0.0, 0.75]).__next__
    short = spawn.PrefixGate(max_wait_s=0.05, clock=clock)
    short.enter("m", "p")
    late = short.enter("m", "p")
    assert not late.leader and late.timed_out and late.waited_s == 0.75


# ---------------------------------------------------------------------------
# LN-8
# ---------------------------------------------------------------------------


def _compose(
    *,
    person="Person rules",
    conversation="Workspace A",
    clock="It is 09:00.",
    retrieved="Passage 1",
):
    from axiom.infra.prompt_composer import PromptComposer

    c = PromptComposer(count_fn=len)
    # added in an order that is not the layer order, as extensions add them
    c.add(
        "domain_context",
        name="workspace",
        content=conversation,
        source="t",
        scope="session",
        owner="conversation",
    )
    c.add(
        "identity",
        name="product",
        content="Platform identity",
        source="t",
        scope="session",
        owner="platform",
    )
    c.add(
        "domain_context",
        name="personal",
        content=person,
        source="t",
        scope="session",
        owner="person",
    )
    c.add(
        "policies",
        name="conventions",
        content="Site conventions",
        source="t",
        scope="session",
        owner="site",
    )
    c.add("retrieved", name="rag", content=retrieved, source="t", scope="per_request")
    c.add("live", name="clock", content=clock, source="t", scope="per_request")
    return c.render_parts()


def test_ln_8_the_layered_prefix_is_byte_stable():
    from axiom.infra.prompt_composer import PREFIX_LAYERS

    assert PREFIX_LAYERS == ("platform", "site", "person", "conversation", "turn")
    turn1 = _compose()
    turn2 = _compose(clock="It is 09:05.", retrieved="Passage 2")
    # two turns of one conversation: the whole system part is the same bytes
    assert turn1.system == turn2.system and turn1.prefix_hashes == turn2.prefix_hashes
    assert (
        turn1.tail != turn2.tail and "09:00" not in turn1.system and "Passage" not in turn1.system
    )
    # ordered platform, site, person, conversation, whatever order the contributions came in
    order = [
        turn1.system.index(s)
        for s in ("Platform identity", "Site conventions", "Person rules", "Workspace A")
    ]
    assert order == sorted(order)
    assert [name for name, _sha in turn1.prefix_hashes] == [
        "platform",
        "site",
        "person",
        "conversation",
    ]

    # two conversations of one person on one model: the same bytes down to the conversation layer
    other = _compose(conversation="Workspace B")
    h1, h2 = dict(turn1.prefix_hashes), dict(other.prefix_hashes)
    assert (h1["platform"], h1["site"], h1["person"]) == (h2["platform"], h2["site"], h2["person"])
    assert h1["conversation"] != h2["conversation"]
    shared = turn1.system[: turn1.system.index("Workspace A")]
    assert other.system.startswith(shared)

    # an undeclared session contribution is the conversation's: it cannot break a wider layer
    from axiom.infra.prompt_composer import PromptComposer

    c = PromptComposer(count_fn=len)
    c.add("identity", name="late", content="Undeclared", source="t", scope="session")
    c.add(
        "domain_context",
        name="personal",
        content="Person rules",
        source="t",
        scope="session",
        owner="person",
    )
    assert c.render_parts().system.index("Person rules") < c.render_parts().system.index(
        "Undeclared"
    )


def test_ln_8_an_effort_line_rides_the_turn_tail_in_the_stable_layout(monkeypatch):
    from axiom.llm import shaper
    from axiom.llm.effort_seat import decide_effort

    provider = _p(
        "lined",
        "smart",
        reasoning={
            "style": "system_line",
            "templates": {"low": "Reasoning: low", "high": "Reasoning: high"},
        },
    )
    messages = [*_history(1), {"role": "user", "content": _HARD}]

    def shaped(question):
        d = decide_effort(question, question_kind="documents")
        return shaper.shape_openai(provider, messages, "SYSTEM", None, 512, effort=d).payload[
            "messages"
        ]

    # today's layout: the line follows the system content, as #2902 shipped it
    legacy = shaped(_HARD)
    assert legacy[0]["content"].endswith("Reasoning: high")
    mk._SETTINGS["chat.prompt.stable_layout"] = True
    hard, easy = shaped(_HARD), shaped(_EASY)
    # nothing that varies per turn sits above the conversation: system and history are the same bytes
    assert hard[0] == easy[0] == {"role": "system", "content": "SYSTEM"}
    assert hard[:-1] == easy[:-1]
    assert hard[-1]["content"].endswith("Reasoning: high") and easy[-1]["content"].endswith(
        "Reasoning: low"
    )
    assert messages[-1]["content"] == _HARD  # the caller's message is not changed


# ---------------------------------------------------------------------------
# LN-9
# ---------------------------------------------------------------------------


def _priced(**kw):
    home = _p(
        "home",
        "standard",
        1,
        cost_per_1k_input=1.0,
        cost_per_1k_output=1.0,
        cache_mode="automatic",
        cache_read_price=0.1,
        **kw,
    )
    expert = _p(
        "expert",
        "smartest",
        2,
        cost_per_1k_input=5.0,
        cost_per_1k_output=5.0,
        cache_mode="automatic",
        cache_read_price=0.1,
    )
    return home, expert


def test_ln_9_switching_is_priced():
    from axiom.llm import lanes

    home, expert = _priced()
    assert lanes.DEFAULT_CACHED_RATIO == 0.5

    def choose(history, brief, home=home, expert=expert, home_warm=True):
        return lanes.decide_lane(
            home=home,
            expert=expert,
            prefix_tokens=1000,
            history_tokens=history,
            turn_tokens=200,
            brief_tokens=brief,
            lane_tokens=0,
            home_warm=home_warm,
            expert_warm=False,
        )

    # a long cached history: a brief is chosen over moving the home lane
    long = choose(50_000, 2_000)
    assert (long.mode, long.reason) == ("expert", "priced")
    est = long.estimate
    assert set(est["options"]) == {"home", "expert", "switch"} and est["choice"] == "expert"
    assert est["options"]["home"]["meets_class"] is False  # the class the work asks for is a floor
    assert est["options"]["expert"]["cost"] < est["options"]["switch"]["cost"]
    assert est["options"]["switch"]["uncached_tokens"] == 51_200
    assert est["options"]["home"]["cached_tokens"] == 51_000

    # a short history: the brief saves nothing and loses context, so the switch may win
    short = choose(300, 500)
    assert (short.mode, short.reason) == ("switch", "priced")
    # an uncached home has no warm cache to protect
    flat_home, flat_expert = (
        _p("home", "standard", 1, cost_per_1k_input=1.0, cost_per_1k_output=1.0),
        _p(
            "expert",
            "smartest",
            2,
            cost_per_1k_input=1.0,
            cost_per_1k_output=1.0,
            cache_mode="automatic",
            cache_read_price=0.1,
        ),
    )
    cold = choose(6_000, 4_000, home=flat_home, expert=flat_expert, home_warm=False)
    warm_home = _p(
        "home",
        "standard",
        1,
        cost_per_1k_input=1.0,
        cost_per_1k_output=1.0,
        cache_mode="automatic",
        cache_read_price=0.1,
    )
    warm = choose(6_000, 4_000, home=warm_home, expert=flat_expert)
    assert (cold.mode, warm.mode) == ("switch", "expert")
    assert cold.estimate["options"]["home"]["cached_tokens"] == 0

    # a cached price nobody declared takes the declared default ratio, and says so
    undeclared = _p(
        "expert",
        "smartest",
        2,
        cost_per_1k_input=5.0,
        cost_per_1k_output=5.0,
        cache_mode="automatic",
    )
    est = choose(50_000, 2_000, expert=undeclared).estimate
    assert est["prices"]["expert"] == {
        "input_per_1k": 5.0,
        "cached_ratio": 0.5,
        "ratio_declared": False,
    }

    # unknown prices: the fixed rule, and the plan says so
    unknown = choose(50_000, 2_000, expert=_p("expert", "smartest", 2))
    assert (unknown.mode, unknown.reason, unknown.estimate) == ("expert", "prices_unknown", None)


def test_ln_9_the_estimate_and_the_choice_are_on_the_plan(monkeypatch):
    mk._SETTINGS["routing.lanes"] = True
    g = _gateway_with_providers(list(_priced()), monkeypatch)
    sent = mk._answering(monkeypatch)
    history = _history(60)
    t1 = [*history, {"role": "user", "content": _EASY}]
    _send(g, "everyday_question", t1)
    t2 = [*t1, {"role": "assistant", "content": "ok"}, {"role": "user", "content": _HARD}]
    out, plan = _send(g, "hard_reasoning", t2)
    assert out.provider == "expert" and plan["lane"]["reason"] == "priced"
    assert plan["lane"]["estimate"]["choice"] == "expert"
    assert len(_sent_messages(sent[-1][1])) == 1

    # a short conversation: the home lane is moved, as #2907 moved it, and the plan holds the numbers
    s1 = [{"role": "user", "content": _EASY}]
    _send(g, "everyday_question", s1, session="conv-short")
    s2 = [*s1, {"role": "assistant", "content": "ok"}, {"role": "user", "content": _HARD}]
    out, plan = _send(g, "hard_reasoning", s2, session="conv-short")
    assert (out.provider, plan["rule"], plan["model_fit"]["continuity"]) == (
        "expert",
        "kind_of_work",
        "switched_up",
    )
    assert (plan["lane"]["mode"], plan["lane"]["estimate"]["choice"]) == ("switch", "switch")
    assert (
        _sent_messages(sent[-1][1]) == s2
    )  # the whole history, to the model that now holds the conversation
    s3 = [*s2, {"role": "assistant", "content": "ok"}, {"role": "user", "content": _EASY}]
    assert _send(g, "everyday_question", s3, session="conv-short")[0].provider == "expert"


# ---------------------------------------------------------------------------
# LN-10
# ---------------------------------------------------------------------------


def test_ln_10_off_by_default_and_nothing_changes(monkeypatch):
    from axiom.extensions.builtins.settings.store import _DEFAULTS

    assert _DEFAULTS["routing.lanes"] is False and _DEFAULTS["routing.model.sticky"] is True
    g = _gateway_with_providers(_pair(), monkeypatch)
    sent = mk._answering(monkeypatch)
    t1 = [*_history(5), {"role": "user", "content": _EASY}]
    _send(g, "everyday_question", t1)
    t2 = [*t1, {"role": "assistant", "content": "ok"}, {"role": "user", "content": _HARD}]
    out, plan = _send(g, "hard_reasoning", t2)
    # exactly #2907: the conversation moves up, with its whole history, and the plan has no lane
    assert (out.provider, plan["rule"], plan["model_fit"]["continuity"]) == (
        "expert",
        "kind_of_work",
        "switched_up",
    )
    assert "lane" not in plan and _sent_messages(sent[-1][1]) == t2
    assert all("lane" not in r for r in mk._rows())


def test_ln_10_the_conversation_summary_counts_cache_use_per_lane(monkeypatch):
    from axiom.llm import lanes

    mk._SETTINGS["routing.lanes"] = True
    g = _gateway_with_providers(_pair(), monkeypatch)
    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 10,
        "prompt_tokens_details": {"cached_tokens": 600},
    }
    mk._answering(monkeypatch, usage=usage)
    t1 = [{"role": "user", "content": _EASY}]
    _send(g, "everyday_question", t1)
    t2 = [*t1, {"role": "assistant", "content": "ok"}, {"role": "user", "content": _HARD}]
    _send(g, "hard_reasoning", t2)
    t3 = [*t2, {"role": "assistant", "content": "ok"}, {"role": "user", "content": _EASY}]
    _send(g, "everyday_question", t3)

    summary = lanes.conversation_summary("conv-1")
    assert summary["turns_by_lane"] == {"home": 2, "expert": 1}
    assert summary["calls"] == 3 and summary["cache_reported_calls"] == 3
    assert summary["cached_input_tokens"] == 1800 and summary["uncached_input_tokens"] == 1200
    assert summary["cache_hit_ratio"] == 0.6
    assert summary["tokens_reread_after_switch"] == 0 and summary["switches"] == 0
    assert (
        lanes.conversation_summary("nobody")["cache_hit_ratio"] is None
    )  # not measured is not zero


def test_ln_10_the_comparison_harness_emits_paired_content_free_rows():
    from axiom.evals import lane_comparison

    cases = [
        {"id": "q1", "messages": [*_history(6), {"role": "user", "content": _HARD}]},
        {
            "id": "q2",
            "messages": [*_history(2), {"role": "user", "content": "Compare the two proposals"}],
        },
    ]
    seen: list[tuple[str, int]] = []

    def ask(arm, messages):
        seen.append((arm, len(messages)))
        return {
            "text": "the lemma holds" if arm == "full_history" else "the lemma holds ",
            "input_tokens": 7 * len(messages),
        }

    rows = lane_comparison.compare(cases, ask, max_turns=2)
    assert [(r["case"], r["arm"]) for r in rows] == [
        ("q1", "full_history"),
        ("q1", "brief"),
        ("q2", "full_history"),
        ("q2", "brief"),
    ]
    assert seen == [("full_history", 13), ("brief", 1), ("full_history", 5), ("brief", 1)]
    full, brief = rows[0], rows[1]
    assert (
        full["pair_id"] == brief["pair_id"] and full["question_sha256"] == brief["question_sha256"]
    )
    assert brief["brief"]["turns_included"] == 2 and full["brief"] is None
    assert brief["same_answer"] is True and brief["input_tokens"] < full["input_tokens"]
    assert "lemma" not in json.dumps(rows) and "everyday" not in json.dumps(rows)  # no prose
    assert set(lane_comparison.ROW_FIELDS) == set(full)
    # a site's own grader decides agreement when it has one
    graded = lane_comparison.compare(cases[:1], ask, same=lambda a, b: False)
    assert graded[1]["same_answer"] is False
