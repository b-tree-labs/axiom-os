# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A question a prebuilt chart already answers is matched to that chart without asking a model.

The node has prebuilt role groups: charts with a title, roles, channel labels and a day picker.
"Show the temperatures on 10 September" is one of those charts with another day. The matcher
(``charts.prebuilt_match``) finds it from the question's words alone, resolves the day in the
group's time zone, and prefers no match to a wrong one. Temp-dir fixtures only.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime

import pytest

from axiom.extensions.builtins.charts import prebuilt_match as pm
from axiom.extensions.builtins.charts import role_groups as rg

from .test_role_groups import DAY, NOW, QUIET, SITE, TEMPLATE, FakeGold

#: The matcher's own "now": the day after DAY, in the afternoon (a Friday).
ASKED = datetime(2026, 9, 11, 18, tzinfo=UTC)

TAUGHT = (TEMPLATE
          .replace('id = "positions"\n', 'id = "positions"\nkeywords = ["valves"]\n')
          .replace('id = "state"\n', 'id = "state"\nasks = ["when was the loop running", "was it on"]\n'))

#: A second product's template with a chart of the same title, on other channels.
OTHER = """
[template]
id = "{tid}"
name = "{name}"

[template.roles]
temperature = "a temperature"

[[chart]]
id = "temperatures"
title = "Temperatures"
roles = ["temperature"]
"""

OTHER_SITE = """
[role_group]
template = "{tid}"
site = "site-a"
label = "Site A"
timezone = "Etc/GMT+6"
visibility = "{visibility}"
delay_hours = 24
days_back = 30

[sources.day]
fake = "day"

[roles]
temperature = [ "{feed}:T1", "{feed}:T2" ]
"""


@pytest.fixture
def node(tmp_path, monkeypatch):
    """A state dir with one registered group; ``add`` registers another product's group."""
    rg.clear_cache()
    pm.clear_cache()
    templates = tmp_path / "extensions" / "loops" / "charts" / "templates"
    templates.mkdir(parents=True)
    (templates / "loop-day.toml").write_text(TAUGHT)
    (tmp_path / "site.toml").write_text(SITE)
    monkeypatch.setattr(rg, "template_dirs", lambda: [tmp_path / "extensions"])
    monkeypatch.setattr(rg, "open_source", lambda spec, site_id, *, base=None: FakeGold())
    monkeypatch.setattr(rg, "_now", lambda: NOW)
    state = tmp_path / "state"
    rg.register(rg.RoleGroupConfig.load(tmp_path / "site.toml"), state)

    def add(tid: str, name: str, *, visibility: str = "shown", feed: str = "") -> None:
        (templates / f"{tid}.toml").write_text(OTHER.format(tid=tid, name=name))
        path = tmp_path / f"{tid}.site.toml"
        path.write_text(OTHER_SITE.format(tid=tid, visibility=visibility, feed=feed or tid))
        rg.register(rg.RoleGroupConfig.load(path), state)
        pm.clear_cache()

    yield state, add
    rg.clear_cache()
    pm.clear_cache()


def ask(state, question: str, *, principal: str = "@pat"):
    return pm.match(question, pm.index(state, principal=principal), now=ASKED)


def chart(state, question: str) -> tuple[str, str | None]:
    got = ask(state, question)
    assert got is not None and got.outcome == "chart", (question, got)
    return got.chart, got.day


# --- what in a chart a question can name -------------------------------------------------------


def test_a_charts_title_matches(node) -> None:
    state, _ = node
    assert chart(state, "Show the temperatures on 10 September") == ("temperatures", DAY.isoformat())
    got = ask(state, "Show the temperatures on 10 September")
    assert got.group == "loop-day-site-a" and got.confidence >= pm.THRESHOLD and got.why


def test_a_roles_description_matches_and_the_plainest_chart_of_that_role_wins(node) -> None:
    """Three charts draw the position role; "how did the actuators move" is the one over time."""
    state, _ = node
    assert chart(state, "How did the actuators move on 2026-09-10?")[0] == "positions"


def test_a_channel_label_and_a_channels_short_name_match(node) -> None:
    state, _ = node
    assert chart(state, "Show the level estimate for 2026-09-10")[0] == "estimate"
    assert chart(state, "plot POS_A on 2026-09-10")[0] == "positions"


def test_a_template_teaches_phrasing_with_keywords_and_asks(node) -> None:
    state, _ = node
    assert chart(state, "Where were the valves on 10 September?")[0] == "positions"
    assert chart(state, "When was the loop running on the 10th?")[0] == "state"


def test_asks_and_keywords_are_lists_of_words_or_the_template_is_refused() -> None:
    import tomllib

    for bad in ('asks = "show it"', "keywords = [1]", 'asks = [""]'):
        raw = tomllib.loads(TEMPLATE.replace('id = "level"\n', f'id = "level"\n{bad}\n'))
        with pytest.raises(rg.RoleGroupError, match="asks|keywords"):
            rg.Template.from_mapping(raw)


def test_the_groups_name_chooses_between_two_groups_with_the_same_chart(node) -> None:
    state, add = node
    add("pump-day", "Pump day")
    got = ask(state, "Show the pump temperatures on 10 September")
    assert got.outcome == "chart" and got.group == "pump-day-site-a"


def test_filler_names_nothing_and_a_number_in_a_name_does() -> None:
    """ "does" was read as a word ("doe") no chart holds; "Pump 1" and "Pump 2" were one name."""
    assert pm._tokens("What does the model say the level was in the morning?") == ["model", "say", "level"]  # noqa: SLF001
    assert pm._tokens("Pump 1 speed") == ["pump", "1", "speed"]  # noqa: SLF001


def test_a_word_only_another_charts_description_holds_does_not_refuse_the_chart(node) -> None:
    """ "actuator" is in the position role's description and names no chart: the estimate chart,
    named three ways, is still the answer."""
    state, _ = node
    assert chart(state, "Show the level estimate from the model, not the actuator, on 10 September")[0] == "estimate"


def test_a_word_that_names_another_chart_is_let_go_only_when_this_chart_is_named_far_more(node) -> None:
    state, _ = node
    # "state" is one word of another chart's title; the question names this one six ways.
    asked = "Show the valves POS_A and POS_B, the actuator positions, in each state on 10 September"
    assert chart(state, asked)[0] == "positions"
    # Named twice as much is not far more: the state is asked for too.
    assert ask(state, "Show T1 and T2 temperatures and the state on 10 September") is None
    # Named about equally: two things are asked for, and no prebuilt chart is both.
    assert ask(state, "Show the positions and the temperatures on 10 September") is None


def test_an_ask_of_several_words_outranks_a_chart_the_words_name_more(node) -> None:
    """The template says how its state chart is asked for; the words alone name the level charts."""
    state, _ = node
    got = ask(state, "When was the loop running at level on the 10th?")
    assert got is not None and got.chart == "state"
    # A transformation of it is still a chart built for the question.
    assert ask(state, "Hourly average of when the loop was running on the 10th") is None


def test_the_same_picture_in_two_groups_goes_to_the_group_the_question_names(node) -> None:
    state, add = node
    add("aa-copy", "Spare", feed="loop")
    assert ask(state, "Show the temperatures on 10 September").group == "aa-copy-site-a"  # the first listed
    assert ask(state, "Show the loop temperatures on 10 September").group == "loop-day-site-a"


# --- the day ----------------------------------------------------------------------------------


@pytest.mark.parametrize(("words", "day"), [
    ("on 2026-09-10", DAY), ("for 10 September", DAY), ("on sept 10", DAY), ("on September 10th", DAY),
    ("on the 10th", DAY), ("on the 9th of September", QUIET), ("yesterday", DAY), ("last Wednesday", QUIET),
    ("for the last run", DAY), ("the last time we ran", DAY), ("on the most recent day", DAY), ("", DAY),
])
def test_each_way_of_saying_a_day(node, words, day) -> None:
    state, _ = node
    assert chart(state, f"Show the temperatures {words}".strip())[1] == day.isoformat()


def test_a_part_of_the_day_is_not_a_word_a_chart_must_hold(node) -> None:
    state, _ = node
    assert chart(state, "Show the temperatures on the morning of 10 September") == ("temperatures", DAY.isoformat())


def test_a_clock_window_within_the_day(node) -> None:
    state, _ = node
    got = ask(state, "Show the positions between 8 and 10 in the morning on 10 September")
    assert (got.chart, got.day, got.window) == ("positions", DAY.isoformat(), "08:00/10:00")
    assert got.params()["from"] == "2026-09-10T08:00" and got.params()["to"] == "2026-09-10T10:00"
    assert "day" not in got.params()
    late = ask(state, "Show the positions from 1pm to 3pm on 10 September")
    assert late.window == "13:00/15:00"


def test_a_range_of_days(node) -> None:
    state, _ = node
    for words in ("from 9 to 10 September", "on 9 and 10 September", "from 2026-09-09 to 2026-09-10"):
        got = ask(state, f"Show the temperatures {words}")
        assert got.outcome == "chart" and got.day is None, words
        assert (got.params()["from"], got.params()["to"]) == ("2026-09-09", "2026-09-10"), words


def test_a_day_with_no_readings_is_no_chart_and_names_the_nearest_days(node) -> None:
    state, _ = node
    got = ask(state, "Show the level for 1 August 2026")
    assert got.outcome == "no_readings" and got.chart == "level"
    assert got.nearest == ("2026-09-09", "2026-09-10")
    assert "1 August 2026" in got.sentence and "9 September" in got.sentence and "10 September" in got.sentence


# --- precision over recall --------------------------------------------------------------------


def test_two_candidates_are_a_one_line_choice_and_three_are_no_match(node) -> None:
    state, add = node
    add("pump-day", "Pump day")
    got = ask(state, "Show the temperatures on 10 September")
    assert got.outcome == "choice" and {o["group"] for o in got.options} == {"loop-day-site-a", "pump-day-site-a"}
    assert "\n" not in got.sentence and "Loop day" in got.sentence and "Pump day" in got.sentence
    add("fan-day", "Fan day")
    assert ask(state, "Show the temperatures on 10 September") is None


def test_the_same_picture_in_two_groups_is_one_answer_not_a_choice(node) -> None:
    """Two groups that draw the same channels the same way are the same chart: the first listed."""
    state, add = node
    add("zz-copy", "Copy", feed="loop")
    got = ask(state, "Show the temperatures on 10 September")
    assert got is not None and got.outcome == "chart"


@pytest.mark.parametrize("question", [
    "What is a temperature?", "What are positions?", "Who set the level on 10 September?",
    "Why did the level drop on 10 September?", "What does level mean?", "Thanks, that helps",
    "Write a note to the team about September",
])
def test_a_definition_a_who_and_a_why_never_match(node, question) -> None:
    state, _ = node
    assert ask(state, question) is None


@pytest.mark.parametrize("question", [
    "Plot temperatures against level on 10 September",
    "Distribution of level on 10 September",
    "What was the hourly average level on 10 September, as bars?",
    "Show the difference between the temperatures on 10 September",
    "Compare peak level across every day we have",
])
def test_a_question_no_prebuilt_chart_draws_does_not_match(node, question) -> None:
    """Two charts' quantities against each other, or a transformation, is a chart built for the question."""
    state, _ = node
    assert ask(state, question) is None
    assert pm.wants_picture(question)


def test_a_group_the_asker_cannot_see_never_matches(node) -> None:
    state, add = node
    assert pm.index(state, principal="") == ()
    assert ask(state, "Show the temperatures on 10 September", principal="") is None
    add("pump-day", "Pump day", visibility="hidden")
    assert [g.id for g in pm.index(state, principal="@pat")] == ["loop-day-site-a"]
    got = ask(state, "Show the pump temperatures on 10 September")
    assert got is None or got.group == "loop-day-site-a"


# --- what the answer carries ------------------------------------------------------------------


def test_the_block_names_the_prebuilt_chart_and_is_the_block_a_page_already_draws(node) -> None:
    state, _ = node
    got = ask(state, "Show the level on 10 September")
    block = pm.block(got, "Show the level on 10 September")
    assert block["kind"] == "chart_suggestions" and block["schema"] == "axiom.chart_suggestions/1"
    assert block["prebuilt"] == {"group": "loop-day-site-a", "group_name": "Loop day · Site A", "site": "site-a",
                                 "template": "loop-day", "chart": "level", "title": "Level",
                                 "day": "2026-09-10", "window": ""}
    (entry,) = block["suggestions"]
    spec = {**entry["spec"], "data": block["datasets"][entry["data"]]}
    assert spec["data"]["verb"] == {"name": rg.VERB, "params": {"site": "site-a", "template": "loop-day",
                                                                 "chart": "level", "day": "2026-09-10"}}
    from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

    assert "<svg" in render_spec(spec, width=600, resolve=rg.resolver(state)).svg


def test_the_facts_are_read_from_the_chart_and_said_in_one_sentence(node) -> None:
    state, _ = node
    got = ask(state, "Show the level on 10 September")
    facts = pm.facts(got, state)
    assert "Level" in facts.sentence and "100% at 08:00" in facts.sentence and "\n" not in facts.sentence
    assert "10 September 2026" in facts.sentence
    assert facts.rows[0]["max"] == 100 and facts.rows[0]["max_at"] == "08:00" and facts.rows[0]["unit"] == "percent"
    assert "already shown" in facts.prompt and facts.sentence in facts.prompt
    one = pm.facts(ask(state, "What was the peak level on 10 September?"), state)
    assert "100%" in one.sentence


def test_the_matcher_answers_well_inside_its_budget(node) -> None:
    state, add = node
    add("pump-day", "Pump day")
    groups = pm.index(state, principal="@pat")  # built once; kept
    questions = ["Show the temperatures on 10 September", "How did the actuators move yesterday?",
                 "What is a temperature?", "Plot temperatures against level on the 10th",
                 "Show the positions between 8 and 10 in the morning on 10 September"]
    worst = 0.0
    for q in questions * 10:
        best = min(_timed(q, groups) for _ in range(3))
        worst = max(worst, best)
    assert worst < pm.BUDGET_S, f"{worst * 1000:.1f} ms"
    t0 = time.perf_counter()
    pm.index(state, principal="@pat")
    assert time.perf_counter() - t0 < pm.BUDGET_S, "the groups are kept, not read again"


def _timed(question: str, groups) -> float:
    t0 = time.perf_counter()
    pm.match(question, groups, now=ASKED)
    return time.perf_counter() - t0


# --- the slow path's progress line ------------------------------------------------------------


def test_progress_has_a_small_fixed_vocabulary() -> None:
    assert pm.STAGES == ("looking", "reading", "drawing")
    for stage in pm.STAGES:
        got = pm.progress(stage, 1234.6)
        assert got["stage"] == stage and got["since_ms"] == 1235
        assert got["text"].endswith("…") and len(got["text"]) < 60
    with pytest.raises(ValueError):
        pm.progress("thinking", 0)
