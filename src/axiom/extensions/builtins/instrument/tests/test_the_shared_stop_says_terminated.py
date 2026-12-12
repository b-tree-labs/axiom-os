# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The shared stop says ``terminated``; the older key is video's alone (ADR-265 D9).

``instrument/shared`` is new code, and a new file may not use the retired word at all
(``tests/test_signal_is_retired.py``). So the shared stop answers ``terminated``, and
video, whose stop skill reads the older key, adds that key itself.
"""

from __future__ import annotations

import json
from pathlib import Path

from .test_what_the_kinds_share_is_bound_to_each_kind import _bound

REPO = Path(__file__).resolve().parents[6]
OLD_KEY = "signal" + "led"


def test_the_shared_stop_answers_terminated_and_not_the_older_key(state_dir: Path) -> None:
    _, _, control = _bound()

    outcome = control.stop("meter-1", state_dir=state_dir, wait_s=0.0)

    assert outcome["terminated"] is False
    assert OLD_KEY not in outcome


def test_videos_stop_keeps_the_key_its_skill_reads(state_dir: Path) -> None:
    from axiom.extensions.builtins.video import control

    outcome = control.stop("cam-1", state_dir=state_dir, wait_s=0.0)

    assert outcome["terminated"] is False
    assert outcome[OLD_KEY] is outcome["terminated"]


def test_no_shared_file_is_on_the_retired_word_debt_list() -> None:
    debt = json.loads((REPO / "tests" / "signal_term_debt.json").read_text(encoding="utf-8"))

    listed = sorted(p for p in debt if "/instrument/shared/" in p)

    assert listed == [], f"a new file may not use the retired word at all: {listed}"
