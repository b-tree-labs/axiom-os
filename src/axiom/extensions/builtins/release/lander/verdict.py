# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""One pull request's verdict in plain words: held or not, why, and who acts next (#2246).

The backlog report speaks in reason codes (``dependency``, ``try-cap``) because a
program reads it. A person reads the note on a pull request and the run summary,
so those say what the code means and what to do about it. Everything here reads
the report's JSON form (``BacklogReport.to_dict``), so the workflow's comment
script can use it without building the report again.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace

#: The hidden marker on RIVET's one comment per pull request. The verdict key
#: rides inside it, so a later run can tell whether the note is still current.
MARKER = "<!-- rivet-lander:warn-only -->"
_KEY = re.compile(r"<!-- rivet-lander:warn-only(?: key=([0-9a-z-]+))? -->")

_CATEGORY = {
    "dependency": "It changes dependency files (a manifest, a lock file or a Dockerfile), and a person approves dependency changes.",
    "workflow": "It changes CI workflow files, and a person approves CI changes.",
    "test-setup": "It changes test setup (conftest, pytest or tox settings, or CI config), and a person approves those.",
    "data": "It changes a migration, a schema or SQL, and a person approves data changes.",
    "security": "It touches security, authentication or secrets paths, and a person approves those.",
    "pricing": "It touches pricing or billing, and a person approves those.",
    "behavior": "It changes an agent behavior file, and a person approves those.",
}
_OTHER = {
    "draft": "It is a draft.",
    "conflict": "It conflicts with main.",
    "failing_checks": "A check is failing, and RIVET is trying to repair it.",
    "try-cap": "A check still fails after RIVET used its repair attempts.",
    "checks_unknown": "RIVET cannot read its checks yet.",
    "held_for_owner_review": "It is held for its owner's review: a hold label, or a review request to an owner that is still open.",
    "approval_reset": "Its approval was for an older commit, and new commits reset it.",
    "review_refused": "No reviewer on the roster may review a change from this author.",
}
#: How an owner approves, the author included: GitHub never lets an author approve their own pull
#: request, so a GitHub review is not the way. The lander reads these (rivet_approval.py).
_APPROVE = (
    "An owner approves it: a comment that starts `Approved: <reason>` (or `/rivet approve <reason>`), "
    "or the label approved-by-owner. The author may approve their own. "
    "RIVET lands it on its next run once its checks are green."
)
_STEP = {
    "category": _APPROVE,
    "draft": "The author marks it ready for review when it is done.",
    "conflict": "The author merges main into the branch and resolves the conflict.",
    "try-cap": "A person reads the failing check and fixes it, or closes the pull request.",
    "approval_reset": "A person approves the current commit.",
    "review_refused": "A person reviews it, or adds a reviewer to the roster.",
}


def explain(reason: str) -> str:
    """One reason code as a sentence."""
    if reason.startswith("tests_not_run"):
        return "Tests: not run. No required check has a run that counts on this commit."
    if reason in _CATEGORY:
        return _CATEGORY[reason]
    if reason in _OTHER:
        return _OTHER[reason]
    if reason.startswith("file_overlap:"):
        numbers = ", ".join(f"#{n}" for n in reason.split(":", 1)[1].split(",") if n)
        return f"It changes the same files as {numbers}, so RIVET lands them one at a time."
    if reason.startswith(("stacked on ", "wrong base: ")):
        text = reason.removeprefix("wrong base: ")
        return f"{text[:1].upper()}{text[1:]}."
    if reason.startswith("waiting on "):
        return f"A review is requested from {reason[len('waiting on ') :]}."
    if reason.startswith("changes requested by "):
        return f"{reason[len('changes requested by ') :]} requested changes."
    return f'It touches paths this repository marks as "{reason}", and a person approves those.'


@dataclass(frozen=True)
class Verdict:
    number: int
    title: str
    #: ``lands``, ``checks``, ``rivet``, ``author``, ``person`` or ``superseded``.
    state: str
    headline: str
    why: tuple[str, ...]
    next_steps: tuple[str, ...]
    #: Who acts next: a login, ``the author``, ``a person with approval rights``,
    #: ``RIVET`` or ``nobody``.
    who: str
    draft: bool
    key: str


def _key(state: str, reasons: tuple[str, ...]) -> str:
    return hashlib.sha256((state + "|" + "|".join(sorted(reasons))).encode("utf-8")).hexdigest()[
        :12
    ]


def _review_who(reasons: tuple[str, ...]) -> tuple[str, str]:
    for reason in reasons:
        if reason.startswith("changes requested by "):
            who = reason[len("changes requested by ") :]
            return "the author", f"The author addresses {who}'s review and pushes the changes."
    for reason in reasons:
        if reason.startswith("waiting on "):
            who = reason[len("waiting on ") :]
            return who, f"{who} reviews it on GitHub."
    return "", ""


def _not_run_row(report: dict, number: int) -> dict | None:
    for row in report.get("tests_not_run") or ():
        if int(row.get("number", 0)) == number:
            return row
    return None


def _split_row(report: dict, number: int) -> dict | None:
    """The pull request's failing checks, required and advisory apart (#2290)."""
    for row in report.get("failing_split") or ():
        if int(row.get("number", 0)) == number and row.get("sentence"):
            return row
    return None


def _with_split(verdict: Verdict, row: dict | None) -> Verdict:
    """Add the split failing list to a verdict's reasons. The key changes with the list, so a
    note is edited when an advisory check turns red or green; with no row nothing changes."""
    if row is None:
        return verdict
    names = [*(row.get("required") or ()), "|", *(row.get("advisory") or ())]
    return replace(
        verdict,
        why=(*verdict.why, str(row["sentence"])),
        key=_key(verdict.key, tuple(str(name) for name in names)),
    )


def verdict_for(report: dict, number: int) -> Verdict | None:
    """The verdict for ``number`` in a report's JSON form. None when it is not listed."""
    found = _verdict_for(report, number)
    if found is None or found.state == "superseded":
        return found
    found = _with_split(found, _split_row(report, number))
    for row in report.get("approvals") or ():
        if int(row.get("number", 0)) == number:
            said = str(row["sentence"])
            found = replace(found, why=(*found.why, said), key=_key(found.key, (said,)))
    return found


def _person(number: int, title: str, reasons: tuple[str, ...], not_run: dict | None = None) -> Verdict:
    steps: list[str] = []
    who = ""
    review_who, review_step = _review_who(reasons)
    if review_step:
        steps.append(review_step)
        who = review_who
    plain = [
        r
        for r in reasons
        if r not in _OTHER
        and not r.startswith(("file_overlap:", "waiting on ", "changes requested by ", "tests_not_run", "ci_never_ran"))
    ]
    if plain and review_step and who != "the author":
        # The requested reviewer is the person who approves: one step, not two.
        steps = [f"{who} reviews the change. {_APPROVE}"]
    elif plain:
        steps.append(_STEP["category"])
        who = who or "a person with approval rights"
    for code in ("try-cap", "approval_reset", "review_refused", "conflict", "draft"):
        if code in reasons:
            steps.append(_STEP[code])
            who = who or ("the author" if code in {"conflict", "draft"} else "a person")
    why = tuple(explain(r) for r in reasons if not r.startswith("tests_not_run"))
    if not_run is not None:
        # The missing run leads: it is what a person approving would otherwise not see.
        why = (str(not_run["sentence"]),) + why
        steps.insert(0, str(not_run["fix"]))
        who = who or "a person with approval rights"
    return Verdict(
        number=number,
        title=title,
        state="person",
        headline="Held: this needs a person before RIVET can land it.",
        why=why,
        next_steps=tuple(dict.fromkeys(steps)) or ("A person looks at it.",),
        who=who or "a person",
        draft="draft" in reasons,
        key=_key("person", reasons),
    )


def _verdict_for(report: dict, number: int) -> Verdict | None:
    for item in report.get("superseded") or ():
        if int(item.get("number", 0)) == number:
            keeper = item.get("keeper")
            why = str(item.get("reason") or "")
            return Verdict(
                number,
                "",
                "superseded",
                f"Superseded by #{keeper}: RIVET suggests closing this one.",
                (f"{why[:1].upper()}{why[1:]}." if why and not why.endswith(".") else why,)
                if why
                else (),
                (f"The author closes it if #{keeper} covers the change.",),
                "the author",
                False,
                _key("superseded", (str(keeper),)),
            )
    sections = (
        ("ready", "lands"),
        ("waiting_on_ci", "checks"),
        ("rivet_handling", "rivet"),
        ("with_author", "author"),
        ("needs_human", "person"),
    )
    for section, state in sections:
        for item in report.get(section) or ():
            if int(item.get("number", 0)) != number:
                continue
            title = str(item.get("title") or "")
            reasons = tuple(str(r) for r in item.get("reasons") or ())
            not_run = _not_run_row(report, number)
            waiting = next((r for r in report.get("waiting_for_run") or () if int(r.get("number", 0)) == number), None)
            if state == "person":
                return _person(number, title, reasons, not_run)
            why = tuple(explain(r) for r in reasons)
            if waiting is not None and state == "checks":
                why = (str(waiting["sentence"]),) + why
            if not_run is not None and state in {"checks", "author"}:
                why = (str(not_run["sentence"]),) + tuple(w for w in why if not w.startswith("Tests: not run"))
            batch_wait = report.get("batch_wait") or {}
            if state == "lands" and number in {int(n) for n in batch_wait.get("numbers") or ()}:
                # Ready, and waiting for main's run so one run covers the batch. The key leaves
                # the time out, so the note is not rewritten on every pass.
                return Verdict(
                    number,
                    title,
                    state,
                    "Ready: waiting for main's run to finish, then RIVET lands it with the other ready pull requests.",
                    (*why, str(batch_wait.get("sentence") or "")),
                    ("Nothing; RIVET merges it when main's run finishes, or at the time above.",),
                    "nobody",
                    False,
                    _key("lands-batch-wait", reasons),
                )
            if state == "lands":
                return Verdict(
                    number,
                    title,
                    state,
                    "Ready: RIVET lands this on its next run.",
                    why,
                    ("Nothing; RIVET merges it after the next merge to main or within six hours.",),
                    "nobody",
                    False,
                    _key(state, reasons),
                )
            if state == "checks":
                return Verdict(
                    number,
                    title,
                    state,
                    (
                        "Tests: not run. Waiting for the run that counts to start."
                        if not_run is not None
                        else "Waiting for its checks to finish. Nobody needs to do anything."
                    ),
                    why,
                    (str(not_run["fix"]),) if not_run is not None else ("Nothing yet.",),
                    "nobody",
                    False,
                    _key(state, reasons),
                )
            if state == "rivet":
                return Verdict(
                    number,
                    title,
                    state,
                    "RIVET is handling this. Nobody needs to do anything yet.",
                    why,
                    ("Nothing yet; RIVET says here if it needs a person.",),
                    "RIVET",
                    False,
                    _key(state, reasons),
                )
            return Verdict(
                number,
                title,
                state,
                "With the author: it is a draft.",
                why,
                (_STEP["draft"],) if not_run is None else (str(not_run["fix"]),),
                "the author",
                True,
                _key(state, reasons),
            )
    return None


def key_in(body: str) -> str:
    """The verdict key a note carries in its marker. Empty for an older note."""
    found = _KEY.search(body or "")
    return (found.group(1) or "") if found else ""


def marker(verdict: Verdict | None) -> str:
    return f"<!-- rivet-lander:warn-only key={verdict.key} -->" if verdict else MARKER


def note_lines(verdict: Verdict) -> list[str]:
    """The note's opening: the verdict, why, what to do, and who."""
    lines = [f"**RIVET: {verdict.headline}**", ""]
    if verdict.why:
        lines.append("**Why:** " + " ".join(verdict.why))
        lines.append("")
    if verdict.who not in {"nobody", "RIVET"}:
        lines.append(f"**Who acts next:** {verdict.who}")
        lines.append("")
    if len(verdict.next_steps) == 1:
        lines.append("**What to do:** " + verdict.next_steps[0])
    else:
        lines.append("**What to do:**")
        lines.extend(f"- {step}" for step in verdict.next_steps)
    return lines


_HELD_STATES = frozenset({"person", "superseded"})


def all_verdicts(report: dict) -> list[Verdict]:
    numbers: list[int] = []
    for section in (
        "superseded",
        "needs_human",
        "rivet_handling",
        "with_author",
        "waiting_on_ci",
        "ready",
    ):
        for item in report.get(section) or ():
            number = int(item.get("number", 0))
            if number and number not in numbers:
                numbers.append(number)
    found = (verdict_for(report, n) for n in numbers)
    return [v for v in found if v is not None]


def refresh_plan(report: dict, existing: dict[int, str]) -> list[tuple[int, str]]:
    """``(number, "post" | "edit")`` for each note a refresh should write.

    ``existing`` maps a pull request that already has a note to the key that
    note carries. A note whose key still matches is left alone. A held pull
    request with no note gets one, unless it is a draft. Nothing else is posted.
    """
    plan: list[tuple[int, str]] = []
    for verdict in all_verdicts(report):
        if verdict.number in existing:
            if existing[verdict.number] != verdict.key:
                plan.append((verdict.number, "edit"))
        elif verdict.state in _HELD_STATES and not verdict.draft:
            plan.append((verdict.number, "post"))
    return plan


def _row(verdict: Verdict) -> str:
    title = verdict.title.replace("|", "\\|")
    if len(title) > 70:
        title = title[:69] + "…"
    why = " ".join(verdict.why).replace("|", "\\|") or "-"
    return f"| #{verdict.number} | {title} | {why} | {verdict.who} |"


def _not_run_summary(report: dict) -> list[str]:
    """A red block above everything else: tests have not run on these pull requests (#2354)."""
    rows = report.get("tests_not_run") or []
    if not rows:
        return []
    lines = ["> [!CAUTION]", f"> **tests: not run** on {len(rows)} pull request(s). No pass count below covers them.", ">"]
    for row in rows:
        lines.append(f"> - #{row['number']}: {row['sentence']} **Fix:** {row['fix']}")
    return [*lines, ""]


def _advisory_summary(report: dict) -> list[str]:
    """Checks that are red and do not block: reported, so a landing does not hide them (#2290)."""
    rows = [r for r in report.get("failing_split") or () if not r.get("advisory_blocks") and r.get("advisory")]
    if not rows:
        return []
    lines = ["", f"### Advisory checks failing, not blocking ({len(rows)})"]
    lines += [f"- #{row['number']}: {', '.join(str(name) for name in row['advisory'])}" for row in rows]
    return lines


def summary_markdown(report: dict, backlog_text: str = "") -> str:
    """The run summary: who must act first, then what lands, then counts."""
    verdicts = all_verdicts(report)
    held = [v for v in verdicts if v.state in _HELD_STATES and not v.draft]
    posture = (report.get("posture") or {}).get("line")
    lines = ([str(posture), ""] if posture else []) + ["## RIVET lander", ""]
    lines += _not_run_summary(report)
    lines.append(f"### Needs a person ({len(held)})")
    if held:
        lines += [
            "",
            "| Pull request | Title | Why it is held | Who acts next |",
            "|---|---|---|---|",
        ]
        lines += [_row(v) for v in held]
    else:
        lines.append("Nothing is waiting on a person.")
    ready = [v for v in verdicts if v.state == "lands"]
    lines += ["", f"### Ready to land ({len(ready)})"]
    lines.append(", ".join(f"#{v.number}" for v in ready) if ready else "None.")
    lines += _advisory_summary(report)
    rivet = [v for v in verdicts if v.state == "rivet"]
    checks = [v for v in verdicts if v.state == "checks"]
    drafts = [v for v in verdicts if v.draft]
    counts = []
    if rivet:
        counts.append(
            f"RIVET is handling {len(rivet)} ({', '.join(f'#{v.number}' for v in rivet)})"
        )
    if checks:
        counts.append(f"{len(checks)} waiting on checks")
    if drafts:
        counts.append(f"{len(drafts)} drafts with their authors")
    if counts:
        lines += ["", "### Everything else", "; ".join(counts) + "."]
    if backlog_text.strip():
        lines += [
            "",
            "<details><summary>Full backlog report</summary>",
            "",
            "```",
            backlog_text.strip(),
            "```",
            "",
            "</details>",
        ]
    return "\n".join(lines) + "\n"
