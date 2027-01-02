# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Tests for ``scripts/lint_adr_numbers.py``.

This lint prevents the ADR-number collision pattern that has hit twice
in one week (047 → 048, then 051 → 052) where two parallel sessions both
grab the same next-number unbeknownst to each other.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Load the script as a module (scripts/ isn't a package).
_SCRIPT = Path(__file__).parent.parent / "scripts" / "lint_adr_numbers.py"
_spec = importlib.util.spec_from_file_location("lint_adr_numbers", _SCRIPT)
assert _spec and _spec.loader
lint_adr_numbers = importlib.util.module_from_spec(_spec)
sys.modules["lint_adr_numbers"] = lint_adr_numbers
_spec.loader.exec_module(lint_adr_numbers)


def _write_adr(d: Path, number: int, slug: str) -> Path:
    p = d / f"adr-{number:03d}-{slug}.md"
    p.write_text(f"# ADR-{number:03d}: {slug}\n")
    return p


def test_clean_dir_lints_zero(tmp_path):
    _write_adr(tmp_path, 1, "first")
    _write_adr(tmp_path, 2, "second")
    _write_adr(tmp_path, 47, "forty-seventh")
    assert lint_adr_numbers.lint(tmp_path) == 0


def test_collision_lints_nonzero(tmp_path):
    _write_adr(tmp_path, 51, "cross-provider-context")
    _write_adr(tmp_path, 51, "database-tenancy")
    assert lint_adr_numbers.lint(tmp_path) == 1


def test_collision_message_names_both_files(tmp_path, capsys):
    _write_adr(tmp_path, 47, "one")
    _write_adr(tmp_path, 47, "two")
    lint_adr_numbers.lint(tmp_path)
    err = capsys.readouterr().err
    assert "ADR-047" in err
    assert "adr-047-one.md" in err
    assert "adr-047-two.md" in err


def test_multiple_collisions_all_reported(tmp_path, capsys):
    _write_adr(tmp_path, 51, "a")
    _write_adr(tmp_path, 51, "b")
    _write_adr(tmp_path, 60, "c")
    _write_adr(tmp_path, 60, "d")
    lint_adr_numbers.lint(tmp_path)
    err = capsys.readouterr().err
    assert "ADR-051" in err and "ADR-060" in err


def test_next_available_empty_returns_1(tmp_path):
    assert lint_adr_numbers.next_available([]) == 1


def test_next_available_returns_max_plus_one(tmp_path):
    _write_adr(tmp_path, 1, "a")
    _write_adr(tmp_path, 50, "b")
    _write_adr(tmp_path, 47, "c")
    adrs = lint_adr_numbers.find_adrs(tmp_path)
    assert lint_adr_numbers.next_available(adrs) == 51


def test_next_available_does_not_fill_gaps(tmp_path):
    # ADR-049 was deleted; --next still returns 51, not 49.
    _write_adr(tmp_path, 48, "a")
    _write_adr(tmp_path, 50, "b")
    adrs = lint_adr_numbers.find_adrs(tmp_path)
    assert lint_adr_numbers.next_available(adrs) == 51


def test_find_adrs_ignores_non_adr_files(tmp_path):
    _write_adr(tmp_path, 1, "real")
    (tmp_path / "README.md").write_text("not an ADR")
    (tmp_path / "adr-template.md").write_text("template, not numbered")
    (tmp_path / "adr-01-too-short.md").write_text("2-digit not allowed")
    adrs = lint_adr_numbers.find_adrs(tmp_path)
    assert len(adrs) == 1
    assert adrs[0][0] == 1


def test_main_cli_next_prints_number(tmp_path, capsys):
    _write_adr(tmp_path, 51, "x")
    rc = lint_adr_numbers.main(["--next", "--adr-dir", str(tmp_path)])
    assert rc == 0
    # --next no longer hands out numbers: it prints the creation stamp.
    assert re.fullmatch(r"\d{8}-\d{4}", capsys.readouterr().out.strip())


def test_main_cli_lint_default_exits_nonzero_on_collision(tmp_path):
    _write_adr(tmp_path, 1, "a")
    _write_adr(tmp_path, 1, "b")
    rc = lint_adr_numbers.main(["--adr-dir", str(tmp_path)])
    assert rc == 1


def test_real_repo_adr_dir_is_clean():
    """The actual ``docs/adrs/`` in this repo must lint clean."""
    repo_adr_dir = Path(__file__).parent.parent / "docs" / "adrs"
    assert lint_adr_numbers.lint(repo_adr_dir) == 0


# ---------------------------------------------------------------------------
# Sibling worktrees on this machine
#
# `--next` already unions the local tree with every `origin/*` ref. Neither
# can see an ADR that exists only as an UNTRACKED file in a sibling worktree,
# and that is the case that actually collided: adr-142 through adr-147 sat in
# `axiom-wt-attest/docs/adrs/`, written but never `git add`ed, while this
# checkout was told 142 was free.
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    import subprocess

    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "PATH": __import__("os").environ.get("PATH", ""),
            "HOME": str(repo),
        },
    )


def _repo_with_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """A repo with one ADR committed, and a sibling worktree beside it."""
    main = tmp_path / "main"
    (main / "docs" / "adrs").mkdir(parents=True)
    _git(main.parent, "init", "--quiet", "-b", "main", str(main))
    _write_adr(main / "docs" / "adrs", 100, "committed")
    _git(main, "add", "-A")
    _git(main, "commit", "--quiet", "-m", "first")
    sibling = tmp_path / "sibling"
    _git(main, "worktree", "add", "--quiet", "-b", "side", str(sibling))
    return main, sibling


def test_untracked_adr_in_a_sibling_worktree_is_reserved(tmp_path):
    """The exact shape of the 142 collision: written, never added, invisible."""
    main, sibling = _repo_with_worktree(tmp_path)
    # Never `git add`ed — git cannot see this file from `main` at all.
    _write_adr(sibling / "docs" / "adrs", 147, "attestation-draft")

    held = lint_adr_numbers.worktree_adr_numbers(main)
    assert 147 in held
    assert "sibling" in held[147]


def test_next_ignores_sibling_worktree_numbers_now_that_it_prints_a_stamp(tmp_path, capsys):
    """A stamp cannot collide with a number held elsewhere, so no scan is needed."""
    main, sibling = _repo_with_worktree(tmp_path)
    _write_adr(sibling / "docs" / "adrs", 147, "attestation-draft")

    rc = lint_adr_numbers.main(["--next", "--adr-dir", str(main / "docs" / "adrs")])
    assert rc == 0
    assert re.fullmatch(r"\d{8}-\d{4}", capsys.readouterr().out.strip())


def test_worktree_scan_is_fail_soft_outside_a_repo(tmp_path):
    assert lint_adr_numbers.worktree_adr_numbers(tmp_path) == {}


# ---------------------------------------------------------------------------
# Stamped ADRs: ``adr-YYYYMMDD-HHMM-<slug>.md`` (decided 2026-12-02).
# ---------------------------------------------------------------------------

_NOW = datetime(2026, 12, 2, 14, 31, tzinfo=timezone.utc)


def _write_stamped(d: Path, stamp: str, slug: str, title_stamp: str | None = None) -> Path:
    p = d / f"adr-{stamp}-{slug}.md"
    p.write_text(f"# ADR-{title_stamp or stamp}: {slug}\n")
    return p


def test_stamped_adr_passes(tmp_path):
    _write_stamped(tmp_path, "20261202-1431", "a-decision")
    assert lint_adr_numbers.lint(tmp_path, now=_NOW) == 0


def test_stamped_and_numbered_coexist(tmp_path):
    _write_adr(tmp_path, 305, "old")
    _write_stamped(tmp_path, "20261202-1431", "new")
    assert lint_adr_numbers.lint(tmp_path, now=_NOW) == 0


def test_stamped_file_is_not_read_as_a_huge_number(tmp_path):
    _write_adr(tmp_path, 305, "old")
    _write_stamped(tmp_path, "20261202-1431", "new")
    assert [n for n, _ in lint_adr_numbers.find_adrs(tmp_path)] == [305]
    assert len(lint_adr_numbers.find_stamped_adrs(tmp_path)) == 1


def test_stamped_title_stamp_must_match_filename(tmp_path, capsys):
    _write_stamped(tmp_path, "20261202-1431", "a-decision", title_stamp="20261202-1432")
    assert lint_adr_numbers.lint(tmp_path, now=_NOW) == 1
    assert "20261202-1432" in capsys.readouterr().err


def test_numbered_file_headed_with_a_stamp_fails(tmp_path):
    (tmp_path / "adr-007-a-thing.md").write_text("# ADR-20261202-1431: a thing\n")
    assert lint_adr_numbers.lint(tmp_path, now=_NOW) == 1


def test_invalid_stamp_fails(tmp_path, capsys):
    _write_stamped(tmp_path, "20261302-1431", "month-13")
    assert lint_adr_numbers.lint(tmp_path, now=_NOW) == 1
    assert "not a valid" in capsys.readouterr().err


def test_invalid_time_of_day_fails(tmp_path):
    _write_stamped(tmp_path, "20261202-2561", "hour-25")
    assert lint_adr_numbers.lint(tmp_path, now=_NOW) == 1


def test_future_stamp_fails(tmp_path, capsys):
    later = (_NOW + timedelta(hours=1)).strftime("%Y%m%d-%H%M")
    _write_stamped(tmp_path, later, "from-the-future")
    assert lint_adr_numbers.lint(tmp_path, now=_NOW) == 1
    assert "future" in capsys.readouterr().err


def test_stamp_within_clock_skew_passes(tmp_path):
    soon = (_NOW + timedelta(minutes=3)).strftime("%Y%m%d-%H%M")
    _write_stamped(tmp_path, soon, "skewed-clock")
    assert lint_adr_numbers.lint(tmp_path, now=_NOW) == 0


def test_same_minute_different_slug_is_distinct(tmp_path):
    _write_stamped(tmp_path, "20261202-1431", "one")
    _write_stamped(tmp_path, "20261202-1431", "two")
    assert lint_adr_numbers.lint(tmp_path, now=_NOW) == 0


def test_same_stamp_and_slug_is_a_collision():
    a = [(("20261202-1431", "same"), Path("x/adr-20261202-1431-same.md")),
         (("20261202-1431", "same"), Path("y/adr-20261202-1431-same.md"))]
    assert lint_adr_numbers.stamp_collisions(a)


def test_numbered_duplicate_still_fails_beside_stamped(tmp_path):
    _write_stamped(tmp_path, "20261202-1431", "new")
    _write_adr(tmp_path, 51, "a")
    _write_adr(tmp_path, 51, "b")
    assert lint_adr_numbers.lint(tmp_path, now=_NOW) == 1


def test_new_prints_a_well_formed_stamp(capsys):
    assert lint_adr_numbers.main(["--new"]) == 0
    out = capsys.readouterr().out.strip()
    assert re.fullmatch(r"\d{8}-\d{4}", out)
    datetime.strptime(out, "%Y%m%d-%H%M")


def test_new_with_slug_prints_the_full_path(tmp_path, capsys):
    assert lint_adr_numbers.main(["--new", "a-fine-slug", "--adr-dir", str(tmp_path)]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert re.fullmatch(r"\d{8}-\d{4}", lines[0])
    assert lines[1] == str(tmp_path.resolve() / f"adr-{lines[0]}-a-fine-slug.md")


def test_new_rejects_a_bad_slug(tmp_path, capsys):
    assert lint_adr_numbers.main(["--new", "Not A Slug!", "--adr-dir", str(tmp_path)]) == 1


def test_next_prints_a_notice_then_the_stamp(tmp_path, capsys):
    _write_adr(tmp_path, 305, "old")
    assert lint_adr_numbers.main(["--next", "--adr-dir", str(tmp_path)]) == 0
    cap = capsys.readouterr()
    assert "--new" in cap.err
    assert re.fullmatch(r"\d{8}-\d{4}", cap.out.strip())


def test_the_stamp_is_utc_now():
    s = lint_adr_numbers.new_stamp()
    got = datetime.strptime(s, "%Y%m%d-%H%M").replace(tzinfo=timezone.utc)
    assert abs((datetime.now(timezone.utc) - got).total_seconds()) < 120
