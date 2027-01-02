"""Velocity, quality and cost: three words in the config set how RIVET batches and tests.

Acceptance:
  DL-1 Without [dials] every setting stays as it was; a wrong name or level is said and ignored.
  DL-2 Higher cost waits longer for a fuller batch; high velocity with normal cost never waits.
  DL-3 A setting named in [queue] wins over the dials.
  DL-4 A batch waits only while another ready pull request finishes its checks, only up to the
       limit, and never for an urgent one, a full batch or a search for a bad one.
  DL-5 When the failing tests point at some members, the others are tested next and land together.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import timedelta
from itertools import product
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import rivet_dials  # noqa: E402
from rivet_batch import Batch, likely  # noqa: E402
from rivet_queue import QueueConfig, load_queue_config  # noqa: E402
from test_rivet_batch import NOW, SUITE, Hub, cfg, one_pass, settle  # noqa: E402

FILL = {"batch_fill": 6, "batch_fill_minutes": 20}


def config(**data):
    return load_queue_config(data, {}, flaky=())


def test_dl1_without_dials_nothing_changes():
    plain, default = config(), QueueConfig()
    assert (plain.batch_fill, plain.batch_fill_minutes, plain.budget_warn_pct, plain.land_unrelated, plain.dials) == (
        1, 0, default.budget_warn_pct, default.land_unrelated, "")
    assert rivet_dials.settings({"dials": {}}) is None


def test_dl1_a_slip_is_said_and_ignored(capsys):
    assert rivet_dials.levels({"dials": {"cost": "HIGH", "speed": "high", "quality": "max"}}) == {
        "velocity": "normal", "quality": "normal", "cost": "high"}
    said = capsys.readouterr().out
    assert "speed" in said and "quality = 'max'" in said


def test_dl2_each_dial_moves_its_own_things_and_only_one_way():
    at = {(v, q, c): rivet_dials.settings({"dials": {"velocity": v, "quality": q, "cost": c}})
          for v, q, c in product(rivet_dials.LEVELS, repeat=3)}
    for v, q, c in at:
        mine = at[v, q, c]
        assert at["high", q, c].batch_fill_minutes <= mine.batch_fill_minutes <= at["low", q, c].batch_fill_minutes
        assert at[v, q, "low"].batch_fill_minutes <= mine.batch_fill_minutes <= at[v, q, "high"].batch_fill_minutes
        assert at[v, "high", c].full_suite_hours <= mine.full_suite_hours <= at[v, "low", c].full_suite_hours
        assert (mine.batch_fill == 1) == (mine.batch_fill_minutes == 0)
    assert at["high", "normal", "normal"].batch_fill_minutes == 0
    # Asking for both is a real trade: a short wait, not none.
    assert 0 < at["high", "normal", "high"].batch_fill_minutes < at["normal", "normal", "high"].batch_fill_minutes


def test_dl3_a_named_setting_wins():
    chosen = config(dials={"cost": "high"})
    assert chosen.batch_fill == 6 and chosen.batch_fill_minutes == 30 and chosen.budget_warn_pct == 60
    assert "cost high" in chosen.dials and "30 minutes" in chosen.dials
    named = config(dials={"cost": "high"}, queue={"batch_fill_minutes": 0, "budget_warn_pct": 70, "land_unrelated": "files"})
    assert (named.batch_fill_minutes, named.budget_warn_pct, named.land_unrelated) == (0, 70, "files")


def test_a_workflow_can_read_the_dials(tmp_path, capsys):
    path = tmp_path / "c.toml"
    path.write_text('[dials]\nquality = "high"\n')
    assert rivet_dials.main(["x", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["settings"]["full_suite_hours"] == 1


class Busy(Hub):
    """Pull requests that turned green some minutes ago, and some whose checks still run."""

    def __init__(self, numbers, *, running=(), waited=5.0, labels=None, **kw):
        super().__init__([*numbers, *running], **kw)
        done = (NOW - timedelta(minutes=waited)).isoformat().replace("+00:00", "Z")
        for number, row in self.pulls.items():
            going = {"status": "IN_PROGRESS", "conclusion": None} if number in running else {"completedAt": done}
            row["statusCheckRollup"] = [{**item, **going} for item in row["statusCheckRollup"]]
            row["labels"] = [{"name": name} for name in (labels or {}).get(number, ())]


def test_dl4_it_waits_for_one_that_is_almost_ready():
    hub = Busy([1, 2], running=[3])
    q = one_pass(hub, config=cfg(**FILL))
    assert hub.pushed == [] and hub.merged == []
    assert "#3 may be soon" in q.batch.reason(1) and "12:15 UTC" in q.batch.reason(1)


def test_dl4_it_does_not_wait_for_nobody_nor_for_ever():
    for hub in (Busy([1, 2]), Busy([1, 2], running=[3], waited=20), Busy([1, 2], running=[3], labels={2: ("urgent",)}),
                Busy([1, 2], running=[3], labels={3: ("do-not-merge",)}), Busy(range(1, 7), running=[9])):
        one_pass(hub, config=cfg(**FILL))
        assert len(hub.pushed) == 1
    hub = Busy([1, 2], running=[3])
    one_pass(hub)  # no dials, no wait
    assert len(hub.pushed) == 1


def test_dl4_a_search_goes_on_while_others_finish_their_checks():
    hub = Busy([1, 2], running=[3], waited=20, bad=(2,))
    one_pass(hub, config=cfg(**FILL))
    hub.finish_suite()
    one_pass(hub, config=cfg(**FILL))
    assert len(hub.pushed) == 2


def test_dl5_who_the_tests_point_at():
    web = "src/components/needsYou/__tests__/page.test.jsx > the page > lines up"
    assert likely({1: ["a/b.py"], 2: [f"web/{web.split(' > ')[0]}"]}, (web,)) == {2}
    unit = "services/tests/unit/test_crop_calendar_service.py::TestA::test_b"
    assert likely({1: ["api/crop_calendar_service.py"], 2: ["api/other.py"], 3: None}, (unit,)) == {1}
    assert likely({1: ["src/RxDetailPage.jsx"], 2: ["x.md"]}, ("src/__tests__/RxDetailPage.test.jsx > a",)) == {1}
    assert likely({1: ["phone_stories.py"]}, ("phone-stories (2)",)) == set()


def test_dl5_one_step_finds_the_one_the_test_points_at_and_lands_the_rest():
    for bad in range(1, 9):
        hub = Hub(range(1, 9), bad={bad})
        hub.files = {n: [f"src/part{n}.py"] for n in range(1, 9)} | {bad: ["tests/unit/test_a.py"]}
        settle(hub, 4)
        assert sorted(hub.merged) == [n for n in range(1, 9) if n != bad] and "blame" in hub.pulls[bad]
        assert len(hub.suite_runs) == 2, hub.suite_runs


def _by_suite(**over):
    """The batch check is there for src/ only, as a website or phone suite is."""
    suite = cfg().batch_checks[0]
    return cfg(batch_owed=((suite, re.compile("^src/")),), **over)


def test_dl5_only_those_the_failed_check_is_there_for_are_searched():
    for bad in (2, 5):  # the tests name nobody; two of eight change what the suite covers
        hub = Hub(range(1, 9), bad={bad})
        hub.files = {n: [f"docs/{n}.md"] for n in range(1, 9)} | {2: ["src/b.py"], 5: ["src/e.py"]}
        settle(hub, 5, config=_by_suite())
        assert sorted(hub.merged) == [n for n in range(1, 9) if n != bad] and "blame" in hub.pulls[bad]
        assert len(hub.suite_runs) <= 4, hub.suite_runs  # the last one lands the one that was cleared


def test_dl5_the_only_one_it_is_there_for_is_found_without_a_run_of_its_own():
    hub = Hub([1, 2], bad={1})
    hub.files = {1: ["src/a.py"], 2: ["docs/b.md"]}
    settle(hub, 4, config=_by_suite())
    assert hub.merged == [2] and "blame" in hub.pulls[1] and len(hub.suite_runs) == 2


def test_dl5_a_fault_outside_those_paths_is_still_found():
    hub = Hub(range(1, 5), bad={3})
    hub.files = {n: [f"docs/{n}.md"] for n in range(1, 5)} | {1: ["src/a.py"], 2: ["src/b.py"]}
    settle(hub, 8, config=_by_suite())
    assert sorted(hub.merged) == [1, 2, 4] and "blame" in hub.pulls[3]


def test_dl5_nobody_is_cleared_when_a_failed_check_has_no_paths_or_a_list_is_unread():
    members = ((1, "a"), (2, "b"))
    suite = cfg().batch_checks[0]
    batch = Batch(SimpleNamespace(cfg=cfg()))
    for owed, files in ((((None, re.compile("^src/")),), ["docs/a.md"]), (((suite, re.compile("^src/")),), None)):
        batch.q.cfg = cfg(batch_owed=owed)
        batch._changed_files = {1: ["src/a.py"], 2: files}
        assert batch._covered(members, {SUITE}) == members


def test_dl5_a_wrong_guess_costs_one_run_and_still_finds_it():
    hub = Hub(range(1, 9), bad={6})
    hub.files = {n: [f"src/part{n}.py"] for n in range(1, 9)} | {2: ["tests/unit/test_a.py"]}
    settle(hub, 16)
    assert sorted(hub.merged) == [1, 2, 3, 4, 5, 7, 8] and "blame" in hub.pulls[6] and "blame" not in hub.pulls[2]
    assert SUITE
