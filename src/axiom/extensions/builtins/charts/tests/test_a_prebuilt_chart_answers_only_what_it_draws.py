# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A prebuilt chart answers a question only for what it draws, and only for the time asked.

Three defects of the fast path (``charts.prebuilt_match.match``):

- PM-1: a clock range said with no day was drawn on the group's default day, earlier turns were
  not read, and "that period" or "then" did not count as naming a time. A clock range now takes
  its day from the most recent earlier turn that names one; a time that cannot be pinned down is
  no fast answer (the model answers), never a default day.
- PM-2: one word of a group's title in a question was enough for that group to answer. A chart now
  answers only when the question asks for what it shows: its asks, its title as a whole, a keyword
  or state it declares, or, for a chart that draws its channels over time, those channels and
  roles. A chart that turns its channels into one figure, a state band or a bar is not named by
  them, and a question asking for a plot over time is not a chart that draws one figure.
- PM-3: the answer says which group and which stretch it drew (:func:`prebuilt_match.drawn`).

Temp-dir fixtures only; neutral nouns.
"""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.charts import prebuilt_match as pm
from axiom.extensions.builtins.charts import role_groups as rg

from .test_a_question_a_prebuilt_chart_answers import ASKED
from .test_a_question_a_prebuilt_chart_answers import node as node  # noqa: PLC0414 - the fixture
from .test_role_groups import DAY, QUIET

#: A second group whose one chart turns the level and an actuator's position into a state band,
#: titled with a word ("steady") a question can use about something else.
EVENTS = """
[template]
id = "loop-events"
name = "Loop events"

[template.roles]
steady = "the loop's level while it held steady"
actuator = "an actuator's position"

[[chart]]
id = "steady-states"
title = "Steady states since 1 September"
kind = "state"
recipe = "state"
roles = ["steady", "actuator"]
states = [ { name = "Off", below = 1 }, { name = "Held" } ]
"""

EVENTS_SITE = """
[role_group]
template = "loop-events"
site = "site-a"
label = "Site A"
timezone = "Etc/GMT+6"
visibility = "shown"
delay_hours = 24
days_back = 30

[sources.day]
fake = "day"

[roles]
steady = [ "loop:LEVEL" ]
actuator = [ { ref = "loop:POS_A", label = "Actuator position" } ]
"""

#: The wording a person used, with neutral nouns: a plot of two channels over time, on a day, for
#: an occurrence within it.
FIRST_ASK = ("can you show me the September 10 plot of the level and actuator position as a function of time "
             "for the very first steady condition")
#: Their next turn.
NEXT_ASK = "I'll treat level alone as insufficient for the steady condition"


@pytest.fixture
def events(node, tmp_path):
    state, add = node
    templates = tmp_path / "extensions" / "loops" / "charts" / "templates"
    (templates / "loop-events.toml").write_text(EVENTS)
    path = tmp_path / "events.site.toml"
    path.write_text(EVENTS_SITE)
    rg.register(rg.RoleGroupConfig.load(path), state)
    pm.clear_cache()
    return state


def _groups(state, *, only: str = ""):
    return [g for g in pm.index(state, principal="@pat") if g.id.startswith(only)]


def _one(groups, question: str, **kw):
    return pm.match(question, groups, now=ASKED, **kw)


def _all(groups, question: str, **kw):
    return pm.matches(question, groups, now=ASKED, **kw)


# --- PM-1: the window a question names ---------------------------------------------------------


def test_pm1_a_clock_range_with_no_day_is_not_put_on_the_default_day(node) -> None:
    """PM-1: "flow from 9:49-9:51" was drawn on the group's default day."""
    state, _ = node
    groups = _groups(state)
    assert _one(groups, "Show the level from 9:49-9:51") is None
    assert _all(groups, "Show the level and the temperatures from 9:49-9:51") == ()


def test_pm1_a_clock_range_takes_its_day_from_the_most_recent_earlier_turn_that_names_one(node) -> None:
    state, _ = node
    groups = _groups(state)
    got = _one(groups, "Show the level from 9:49-9:51", earlier=["Show the temperatures on 9 September", "thanks"])
    assert got is not None and got.outcome == "chart"
    assert (got.day, got.window) == (QUIET.isoformat(), "09:49/09:51")
    assert (got.params()["from"], got.params()["to"]) == ("2026-09-09T09:49", "2026-09-09T09:51")
    later = _one(groups, "Show the level from 9:49-9:51",
                 earlier=["Show the temperatures on 9 September", "and the level on 10 September?"])
    assert later.day == DAY.isoformat()
    both = _all(groups, "Show the level and the temperatures from 9:49-9:51", earlier=["on 9 September"])
    assert [(m.chart, m.day, m.window) for m in both] == [("level", QUIET.isoformat(), "09:49/09:51"),
                                                         ("temperatures", QUIET.isoformat(), "09:49/09:51")]


def test_pm1_an_earlier_turn_naming_several_days_does_not_pin_a_clock_range(node) -> None:
    state, _ = node
    assert _one(_groups(state), "Show the level from 9:49-9:51", earlier=["from 9 to 10 September"]) is None


@pytest.mark.parametrize("question", [
    "Show the level for that period",
    "What was the level then?",
    "Show the temperatures at that time on 10 September",
    "Show the level at 9:40",
    "Show the level on 10 September for the very first steady condition",
    "Plot the temperatures for the first startup on 10 September",
])
def test_pm1_a_time_named_without_saying_which_is_no_fast_answer(node, question) -> None:
    """PM-1: "that period", "then", a lone clock time, an occurrence within the day: not a default day."""
    state, _ = node
    groups = _groups(state)
    assert _one(groups, question, earlier=["Show the level on 10 September"]) is None
    assert _all(groups, question, earlier=["Show the level on 10 September"]) == ()


def test_pm1_the_days_the_group_already_resolves_still_answer(node) -> None:
    """Kept: "the last run" and "the morning of" a day are read from the group's own day list."""
    state, _ = node
    groups = _groups(state)
    assert _one(groups, "Show the temperatures for the last run").day == DAY.isoformat()
    assert _one(groups, "Show the temperatures on the morning of 10 September").day == DAY.isoformat()
    # "and then" joins two things asked for; it names no time.
    both = _all(groups, "Show the level and then the temperatures on 10 September")
    assert [(m.chart, m.day) for m in both] == [("level", DAY.isoformat()), ("temperatures", DAY.isoformat())]


# --- PM-2: a group answers only for what it shows ---------------------------------------------


def test_pm2_the_production_wording_is_not_answered_by_a_group_that_shares_one_word(events) -> None:
    """PM-2: a state band titled "Steady states ..." answered a request for a plot of two channels
    over time for an occurrence within a day."""
    for only in ("loop-events", ""):
        groups = _groups(events, only=only)
        assert _one(groups, FIRST_ASK) is None, only
        assert _all(groups, FIRST_ASK) == (), only
        assert _one(groups, NEXT_ASK, earlier=[FIRST_ASK]) is None, only
        assert _all(groups, NEXT_ASK, earlier=[FIRST_ASK]) == (), only


@pytest.mark.parametrize("question", [
    "Show the steady condition on 10 September",
    "What was steady on 10 September?",
    "Show the steady level on 10 September",
])
def test_pm2_one_word_of_a_title_does_not_name_the_chart(events, question) -> None:
    groups = _groups(events, only="loop-events")
    assert _one(groups, question) is None


def test_pm2_a_chart_that_turns_its_channels_into_states_is_not_named_by_them(events) -> None:
    """The state band reads the level; a question about the level is the level chart, or nothing."""
    assert _one(_groups(events, only="loop-events"), "Show the level on 10 September") is None
    assert _one(_groups(events, only="loop-events"), "Plot the actuator position on 10 September") is None
    got = _one(_groups(events), "Show the level on 10 September")
    assert (got.group, got.chart) == ("loop-day-site-a", "level")


def test_pm2_a_plot_over_time_is_not_a_chart_of_one_figure(events) -> None:
    groups = _groups(events)
    assert _one(groups, "Plot the peak level as a function of time on 10 September") is None
    got = _one(groups, "Plot the level as a function of time on 10 September")
    assert got is not None and (got.chart, got.day) == ("level", DAY.isoformat())
    got = _one(groups, "Show the positions over time on 10 September")
    assert got is not None and got.chart == "positions"


def test_pm2_a_chart_named_as_a_whole_still_answers(events) -> None:
    """True positives kept: the whole title, a declared state, and the title's own date left out."""
    groups = _groups(events)
    got = _one(groups, "Show the steady states on 10 September")
    assert got is not None and (got.group, got.chart, got.day) == ("loop-events-site-a", "steady-states",
                                                                   DAY.isoformat())
    assert _one(groups, "What was the peak level on 10 September?").chart == "peak"


# --- PM-3: the answer says what it drew -------------------------------------------------------


def test_pm3_the_answer_names_the_group_the_chart_and_the_stretch_it_drew(node) -> None:
    state, _ = node
    groups = _groups(state)
    got = _one(groups, "Show the level between 8 and 10 in the morning on 10 September")
    line = pm.drawn(got)
    assert "Level" in line and "Loop day · Site A" in line and "10 September 2026, 08:00 to 10:00" in line
    assert "\n" not in line
    day = pm.drawn(_one(groups, "Show the level on 10 September"))
    assert "Loop day · Site A" in day and "10 September 2026" in day
    both = pm.drawn(*_all(groups, "Show the level and the temperatures on 10 September"))
    assert "Level" in both and "Temperatures" in both and both.count("Loop day · Site A") == 1
    assert pm.facts(got, state).sentence.startswith("Level, 10 September 2026, 08:00 to 10:00 (Loop day · Site A)")
