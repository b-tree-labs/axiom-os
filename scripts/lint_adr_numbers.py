#!/usr/bin/env python3
# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Lint ADR identifiers and mint new ones.

Since 2026-12-02 a NEW ADR is identified by its creation time, not a number:
``docs/adrs/adr-YYYYMMDD-HHMM-<slug>.md`` (UTC), cited ``ADR-YYYYMMDD-HHMM``,
headed ``# ADR-YYYYMMDD-HHMM: <decision>``. Two sessions can then never pick
the same identifier. ADRs numbered up to 305 (``adr-NNN-<slug>.md``) keep
their numbers; nothing is renamed. The lint accepts both forms.

Two failure modes this catches that have hit us twice in one week:

1. **Collision** — two parallel sessions both grab the next ADR number.
   Both PRs merge; main ends up with two ``adr-NNN-*.md`` files for the
   same NNN. Lint mode (default) detects this and exits non-zero.

2. **Drift** — author hand-picks an ADR number from memory ("I think
   047 was last") that's already taken. ``--next`` mode prints the
   next available number, so authors stop guessing.

Usage::

    python scripts/lint_adr_numbers.py                  # lint mode (CI/pre-commit)
    python scripts/lint_adr_numbers.py --new            # print the stamp for now
    python scripts/lint_adr_numbers.py --new my-slug    # stamp + full path to create
    python scripts/lint_adr_numbers.py --next           # legacy: notice, then the stamp

The lint mode is the load-bearing one — wire it into pre-commit + CI so
collisions never reach main again.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

ADR_DIR = Path(__file__).parent.parent / "docs" / "adrs"
# Matches ``adr-NNN-<rest>.md``; NNN is the captured 3 to 7 digit number. Seven at
# most so an eight-digit stamp date is never read as a (huge) number.
ADR_FILE_RE = re.compile(r"^adr-(\d{3,7})-.+\.md$")
# Matches ``adr-YYYYMMDD-HHMM-<slug>.md``; groups: stamp ``YYYYMMDD-HHMM``, slug.
STAMP_FILE_RE = re.compile(r"^adr-(\d{8}-\d{4})-(.+)\.md$")
#: How far ahead of this machine's clock a stamp may be (another machine's skew).
CLOCK_SKEW = timedelta(minutes=5)
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*$")


def remote_adr_numbers(repo_root: Path) -> set[int]:
    """ADR numbers visible on ``origin/*`` — the reservation set.

    ``--next`` computed from the LOCAL tree told two parallel branches the
    same number three times in one day (110, 109, 119): the number was
    effectively allocated at push time by whoever won the race, on a file
    written days earlier. Scanning every remote ref closes that window for
    any branch that has been pushed; two never-pushed worktrees can still
    collide, and the pre-push lint remains the backstop for that.

    Fail-soft: no git / no remote → empty set (never break ``--next``),
    but say so, because a silent fallback would quietly reopen the race.
    """
    try:
        subprocess.run(
            ["git", "-C", str(repo_root), "fetch", "origin", "--quiet"],
            check=False,
            capture_output=True,
            timeout=30,
        )
        refs = subprocess.run(
            ["git", "-C", str(repo_root), "for-each-ref", "--format=%(refname)", "refs/remotes/origin"],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.split()
        numbers: set[int] = set()
        for ref in refs:
            listing = subprocess.run(
                ["git", "-C", str(repo_root), "ls-tree", "--name-only", ref, "docs/adrs/"],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            ).stdout
            for line in listing.splitlines():
                m = ADR_FILE_RE.match(Path(line).name)
                if m:
                    numbers.add(int(m.group(1)))
        return numbers
    except Exception as exc:  # noqa: BLE001 — reservation is best-effort; the lint backstops
        print(
            f"⚠️  could not scan origin for reserved ADR numbers ({exc}); "
            "using the local tree only — a parallel pushed branch may hold "
            "the number this prints.",
            file=sys.stderr,
        )
        return set()


def worktree_adr_numbers(repo_root: Path, rel: Path = Path("docs/adrs")) -> dict[int, str]:
    """ADR numbers held by SIBLING WORKTREES on this machine — number → where.

    The third place a number can already be taken, and the only one neither of
    the other two scans can reach. ``find_adrs`` reads the local checkout;
    ``remote_adr_numbers`` reads every pushed ref. A draft that has been
    written and never ``git add``ed is in neither, and git — asked from any
    other worktree — will honestly tell you the number is free.

    That is not a hypothetical. ADR-142 through ADR-147 sat untracked in a
    sibling worktree while this checkout was told 142 was next, and the
    collision was found by hand afterwards. The docstring on
    ``remote_adr_numbers`` already named this case and left it to "the
    pre-push lint", which cannot see a sibling worktree either.

    So it reads the DIRECTORY, not git. Anything on disk in a worktree's
    ``docs/adrs`` counts, tracked or not, because what makes a number taken is
    that somebody is using it — not that they have committed yet.

    Returns where each one came from as well as which, because a number you
    cannot account for is a number the next session re-derives by hand.

    Fail-soft, like its sibling: no git, no worktrees, not a repo → ``{}``.
    A reservation scan that raised would make ``--next`` unusable on the
    machines that need it least.
    """
    try:
        listing = subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "list", "--porcelain"],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout
    except Exception:  # noqa: BLE001 — see docstring; the lint backstops
        return {}

    here = repo_root.resolve()
    held: dict[int, str] = {}
    for line in listing.splitlines():
        if not line.startswith("worktree "):
            continue
        tree = Path(line[len("worktree ") :]).resolve()
        if tree == here:
            continue
        for number, path in find_adrs(tree / rel):
            # First writer wins the attribution; the number is taken either way.
            held.setdefault(number, f"{tree.name}/{path.name}")
    return held


def find_adrs(adr_dir: Path) -> list[tuple[int, Path]]:
    """Return ``[(number, path), ...]`` for every adr-NNN-*.md in ``adr_dir``."""
    out: list[tuple[int, Path]] = []
    if not adr_dir.is_dir():
        return out
    for p in sorted(adr_dir.iterdir()):
        if not p.is_file():
            continue
        m = ADR_FILE_RE.match(p.name)
        if m:
            out.append((int(m.group(1)), p))
    return out


def find_stamped_adrs(adr_dir: Path) -> list[tuple[tuple[str, str], Path]]:
    """Return ``[((stamp, slug), path), ...]`` for every adr-YYYYMMDD-HHMM-*.md."""
    out: list[tuple[tuple[str, str], Path]] = []
    if not adr_dir.is_dir():
        return out
    for p in sorted(adr_dir.iterdir()):
        if not p.is_file():
            continue
        m = STAMP_FILE_RE.match(p.name)
        if m:
            out.append(((m.group(1), m.group(2)), p))
    return out


def new_stamp(now: datetime | None = None) -> str:
    """The identifier for an ADR created now: UTC ``YYYYMMDD-HHMM``."""
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y%m%d-%H%M")


def parse_stamp(stamp: str) -> datetime | None:
    """The UTC moment a ``YYYYMMDD-HHMM`` stamp names, or ``None`` if it is not a date-time."""
    try:
        return datetime.strptime(stamp, "%Y%m%d-%H%M").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def stamp_collisions(
    adrs: Iterable[tuple[tuple[str, str], Path]],
) -> dict[tuple[str, str], list[Path]]:
    """Stamped ADRs sharing both stamp AND slug. Same minute, different slug is fine."""
    by_key: dict[tuple[str, str], list[Path]] = defaultdict(list)
    for (stamp, slug), p in adrs:
        by_key[(stamp, slug.lower())].append(p)
    return {k: v for k, v in by_key.items() if len(v) > 1}


def invalid_stamps(
    adrs: Iterable[tuple[tuple[str, str], Path]], now: datetime
) -> list[tuple[Path, str, str]]:
    """``[(path, stamp, reason), ...]`` for stamps that are not real or are in the future."""
    out: list[tuple[Path, str, str]] = []
    for (stamp, _slug), p in adrs:
        when = parse_stamp(stamp)
        if when is None:
            out.append((p, stamp, "not a valid UTC date-time"))
        elif when > now + CLOCK_SKEW:
            out.append((p, stamp, "in the future (beyond clock skew)"))
    return out


def collisions(adrs: Iterable[tuple[int, Path]]) -> dict[int, list[Path]]:
    """Return ``{NNN: [path, path, ...]}`` for any NNN with >1 file."""
    by_n: dict[int, list[Path]] = defaultdict(list)
    for n, p in adrs:
        by_n[n].append(p)
    return {n: paths for n, paths in by_n.items() if len(paths) > 1}


#: The identifier in the first heading: ``# ADR-054 — ...`` or ``# ADR-20261202-1431: ...``.
ADR_TITLE_RE = re.compile(r"^#\s*ADR[-\s](\d{8}-\d{4}|\d+)", re.IGNORECASE)


def _fmt_id(x: int | str) -> str:
    return f"{x:03d}" if isinstance(x, int) else x


def stamped_title_mismatches(
    adrs: Iterable[tuple[tuple[str, str], Path]],
) -> list[tuple[Path, str, str]]:
    """``[(path, filename_stamp, heading_id), ...]`` where a stamped ADR's heading disagrees."""
    out: list[tuple[Path, str, str]] = []
    for (stamp, _slug), path in adrs:
        try:
            first = path.read_text(encoding="utf-8").lstrip().splitlines()[0]
        except (OSError, IndexError):
            continue
        m = ADR_TITLE_RE.match(first)
        if m and m.group(1) != stamp:
            out.append((path, stamp, m.group(1)))
    return out


def title_mismatches(adrs: Iterable[tuple[int, Path]]) -> list[tuple[Path, int, int | str]]:
    """``[(path, filename_number, heading_number), ...]`` where they disagree.

    A collision check asks whether two files claim one number. This asks the
    other question: whether one file claims two. Both make a citation
    ambiguous, and this one is the quieter of the two — the file sorts
    correctly, the index looks right, and only a reader following
    "see ADR-054" into a document headed ADR-035 ever notices.

    It happens on renumbering: the file is renamed and the heading is not.
    Two ADRs in this tree were in that state when the check was added.
    """
    out: list[tuple[Path, int, int | str]] = []
    for number, path in adrs:
        try:
            first = path.read_text(encoding="utf-8").lstrip().splitlines()[0]
        except (OSError, IndexError):
            continue
        m = ADR_TITLE_RE.match(first)
        if not m:
            continue
        titled: int | str = m.group(1)
        if titled.isdigit():
            titled = int(titled)  # a stamp (with its hyphen) stays a string: always a mismatch
        if titled != number:
            out.append((path, number, titled))
    return out


def next_available(adrs: Iterable[tuple[int, Path]]) -> int:
    """Return ``max(NNN) + 1`` over the set, or ``1`` if empty.

    Intentionally does **not** fill gaps from deleted/renumbered ADRs —
    monotonically increasing numbers are easier to reason about than
    "the next gap." If you need to reuse a deleted number, do it
    explicitly.
    """
    nums = [n for n, _ in adrs]
    return max(nums) + 1 if nums else 1


def lint(adr_dir: Path = ADR_DIR, now: datetime | None = None) -> int:
    """Exit-code-style lint: 0 = clean, 1 = a problem was found."""
    now = now or datetime.now(timezone.utc)
    adrs = find_adrs(adr_dir)
    stamped = find_stamped_adrs(adr_dir)

    bad_stamps = invalid_stamps(stamped, now)
    if bad_stamps:
        print(f"❌ ADR stamp is not usable in {adr_dir}:\n", file=sys.stderr)
        for path, stamp, reason in bad_stamps:
            print(f"   {path.name}: stamp {stamp} is {reason}", file=sys.stderr)
        print(
            "\n   Fix: a stamp is the UTC time the ADR was created; "
            "get one with `python scripts/lint_adr_numbers.py --new`.\n",
            file=sys.stderr,
        )
        return 1

    stamp_clash = stamp_collisions(stamped)
    if stamp_clash:
        print(f"❌ Two ADRs share a stamp and a slug in {adr_dir}:\n", file=sys.stderr)
        for (stamp, slug), paths in sorted(stamp_clash.items()):
            for p in paths:
                print(f"   - {p.name}", file=sys.stderr)
        print("\n   Fix: give one a different slug, or its own creation time.\n", file=sys.stderr)
        return 1

    mismatched = title_mismatches(adrs)
    if mismatched:
        print(f"❌ ADR heading does not match its filename in {adr_dir}:\n", file=sys.stderr)
        for path, filed, titled in mismatched:
            print(f"   {path.name} is headed 'ADR-{_fmt_id(titled)}'", file=sys.stderr)
            print(f"     → fix the heading to ADR-{_fmt_id(filed)}, or rename the file", file=sys.stderr)
        print(
            "\n   One document claiming two numbers makes every citation to it "
            "ambiguous.\n", file=sys.stderr
        )
        return 1

    stamp_mismatched = stamped_title_mismatches(stamped)
    if stamp_mismatched:
        print(f"❌ ADR heading does not match its filename in {adr_dir}:\n", file=sys.stderr)
        for path, filed, titled in stamp_mismatched:
            print(f"   {path.name} is headed 'ADR-{titled}'", file=sys.stderr)
            print(f"     → fix the heading to ADR-{filed}, or rename the file", file=sys.stderr)
        return 1

    coll = collisions(adrs)
    if coll:
        print(
            f"❌ ADR number collision detected in {adr_dir}:\n", file=sys.stderr
        )
        for n, paths in sorted(coll.items()):
            print(f"   ADR-{n:03d} has {len(paths)} files:", file=sys.stderr)
            for p in paths:
                print(f"     - {p.name}", file=sys.stderr)
        print(
            "\n   Fix: rename the loser to a creation stamp "
            "(`python scripts/lint_adr_numbers.py --new <slug>`); update every "
            "in-repo reference; bump CHANGELOG.\n",
            file=sys.stderr,
        )
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument(
        "--new",
        nargs="?",
        const="",
        default=None,
        metavar="SLUG",
        help="Print the stamp for now (UTC YYYYMMDD-HHMM); with a SLUG, also the full path to create.",
    )
    p.add_argument(
        "--next",
        action="store_true",
        help="Legacy: prints a notice that new ADRs use --new, then the stamp (never a number).",
    )
    p.add_argument(
        "--adr-dir",
        type=Path,
        default=ADR_DIR,
        help=f"Path to docs/adrs (default: {ADR_DIR}).",
    )
    args = p.parse_args(argv)

    if args.new is not None:
        stamp = new_stamp()
        print(stamp)
        if args.new:
            if not SLUG_RE.match(args.new):
                print(
                    f"❌ slug {args.new!r} must be lowercase kebab-case (a-z, 0-9, '.', '-').",
                    file=sys.stderr,
                )
                return 1
            path = args.adr_dir.resolve() / f"adr-{stamp}-{args.new}.md"
            if path.exists():
                print(f"❌ {path} already exists; wait a minute or change the slug.", file=sys.stderr)
                return 1
            print(path)
        return 0

    if args.next:
        # A number is claimed only when a pull request lands, and every scan here sees one
        # checkout. A creation time cannot collide, so the old advice now yields one.
        print(
            "note: new ADRs are identified by creation time, not a number; "
            "use `--new [slug]`. Printing the stamp to use:",
            file=sys.stderr,
        )
        print(new_stamp())
        return 0

    return lint(args.adr_dir)


if __name__ == "__main__":
    raise SystemExit(main())
