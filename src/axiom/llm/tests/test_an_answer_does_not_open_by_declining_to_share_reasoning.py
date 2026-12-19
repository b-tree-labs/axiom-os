# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""An answer that opens by declining to share its reasoning loses that opening.

Some models, after a round of tool calls, begin the answer with a sentence
saying they cannot share their private reasoning or why they chose a tool, and
then answer. Nobody asked for the reasoning; the sentence reads as a refusal of
the person's question. It is dropped when, and only when, an answer follows it.
"""

from __future__ import annotations

import pytest

from axiom.llm.reasoning import drop_reasoning_disclaimer

ANSWER = "The level rose from 2.1 m at 08:00 to 3.4 m at 14:00."


@pytest.mark.parametrize("opening", [
    "I'm sorry, but I can't provide the private step-by-step reasoning or tool-selection "
    "rationale behind my response.",
    "I’m sorry, but I cannot share my chain-of-thought.",
    "I am sorry, but I can't reveal my internal reasoning.",
    "Sorry, I can't share my reasoning process.",
])
def test_the_opening_is_dropped_and_the_answer_kept(opening):
    assert drop_reasoning_disclaimer(f"{opening} {ANSWER}") == ANSWER
    assert drop_reasoning_disclaimer(f"{opening}\n\n{ANSWER}") == ANSWER


def test_an_answer_that_is_only_the_sentence_is_left_alone():
    only = "I'm sorry, but I can't share my reasoning."
    assert drop_reasoning_disclaimer(only) == only


@pytest.mark.parametrize("text", [
    ANSWER,
    "",
    "I'm sorry, but I can't read that site: your key is bound to another one. " + ANSWER,
    "I'm sorry, but I can't provide a rationale for the outage; the log holds none. " + ANSWER,
    ANSWER + " I'm sorry, but I can't share my reasoning.",
])
def test_anything_else_is_left_as_it_was(text):
    assert drop_reasoning_disclaimer(text) == text
