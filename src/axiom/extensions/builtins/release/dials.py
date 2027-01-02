"""``axi release dials``: a repository's velocity, quality and cost, what they do, and changing them.

The three words live in the repository, under ``[dials]`` in ``.axiom/release-lander.toml``.
RIVET on GitHub reads them from the default branch each time it runs, so a change here is a
pull request and works when that lands. This module reads GitHub and shows what is set, what it
comes to, and what CI has cost this month; with a new level it shows the difference.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from .push_advice import _MONTH, _SPEND, DAILY
from .repo_align import Gh, Unread, gh

CONFIG = ".axiom/release-lander.toml"
NAMES = ("velocity", "quality", "cost")
LEVELS = ("low", "normal", "high")
MEANING = {
    "velocity": "how soon a ready pull request lands",
    "quality": "how much is tested again",
    "cost": "how hard RIVET works to spend less CI",
}

# ---- what the levels come to. The landing action has its own copy (it ships without this
# package): actions/rivet-land/scripts/rivet_dials.py. A test holds the two together.


@dataclass(frozen=True)
class Settings:
    batch_fill: int = 1
    batch_fill_minutes: float = 0
    budget_warn_pct: float = 80
    land_unrelated: str = "parts"
    full_suite_hours: float = 3


def settings(levels: Mapping[str, str]) -> Settings:
    velocity, quality, cost = (levels[name] for name in NAMES)
    wait = {"low": 30, "normal": 20, "high": 0}[velocity] + {"low": -20, "normal": 0, "high": 10}[cost]
    return Settings(
        batch_fill={"low": 2, "normal": 4, "high": 6}[cost] if wait > 0 else 1,
        batch_fill_minutes=max(wait, 0),
        budget_warn_pct={"low": 90, "normal": 80, "high": 60}[cost],
        land_unrelated="files" if quality == "low" else "parts",
        full_suite_hours={"low": 6, "normal": 3, "high": 1}[quality],
    )


def read_levels(data: Mapping[str, Any]) -> dict[str, str] | None:
    """The levels set, or None when the repository has no ``[dials]``."""
    table = data.get("dials")
    if not isinstance(table, Mapping) or not table:
        return None
    found = {name: str(table.get(name, "normal")).strip().lower() for name in NAMES}
    return {name: level if level in LEVELS else "normal" for name, level in found.items()}


def effect(levels: Mapping[str, str] | None, queue: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """What RIVET will do. A setting named in ``[queue]`` wins over the dials, as it does there."""
    chosen = asdict(settings(levels) if levels else Settings())
    for key in ("batch_fill", "batch_fill_minutes", "budget_warn_pct", "land_unrelated"):
        if queue and key in queue:
            chosen[key] = queue[key]
    return chosen


def in_words(chosen: Mapping[str, Any]) -> list[str]:
    waits = chosen["batch_fill_minutes"] and chosen["batch_fill"] > 1
    return [
        (f"Batches: fewer than {chosen['batch_fill']} ready pull requests wait up to {chosen['batch_fill_minutes']:g} "
         "minutes while others finish their checks." if waits else "Batches: start as soon as one pull request is ready."),
        f"Budget: landing slows from {chosen['budget_warn_pct']:g}% of the month's CI budget.",
        ("Main moved in unrelated files: " + ("only the checks those files need must have run."
         if chosen["land_unrelated"] == "files" else "every batch check must have run.")),
        f"Full suite on main: at most every {chosen['full_suite_hours']:g} hours, where the test workflow reads this.",
    ]


# ------------------------------------------------------------------------ the file


def edited(text: str, want: Mapping[str, str]) -> str:
    """The config with these levels, every other line as it was. Raises ValueError if that fails."""
    before = tomllib.loads(text)
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if re.match(r"\s*\[\s*dials\s*\]\s*(#.*)?$", line)), None)
    if start is None:
        if "dials" in before:
            raise ValueError("[dials] is not written as a table of its own; change it by hand")
        lines += ["", "# Velocity, quality and cost: low, normal or high (`axi release dials`).", "[dials]"]
        start = len(lines) - 1
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"\s*\[", lines[i])), len(lines))
    for name, level in want.items():
        at = next((i for i in range(start + 1, end) if re.match(rf"\s*{name}\s*=", lines[i])), None)
        if at is None:
            lines.insert(start + 1, f'{name} = "{level}"')
            end += 1
        else:
            note = re.search(r"\s+#.*$", lines[at])
            lines[at] = f'{name} = "{level}"{note[0] if note else ""}'
    after = "\n".join(lines) + "\n"
    expected = {**before, "dials": {**before.get("dials", {}), **want}}
    if tomllib.loads(after) != expected:
        raise ValueError("the file could not be changed without touching something else; change it by hand")
    return after


# ------------------------------------------------------------------------ GitHub


def month_spend(repo: str, run: Gh, now: datetime) -> str:
    """The newest CI spend line from the repository's budget issue, or why there is none."""
    try:
        issues = json.loads(run(["api", f"repos/{repo}/issues?labels=ci-budget&state=open&per_page=5"], None) or "[]")
    except (Unread, ValueError):
        return "could not be read"
    for item in issues:
        body = str(item.get("body") or "")
        if DAILY in body:
            continue  # a daily cap that is used up, not the month's figure
        month, spend = _MONTH.search(body), _SPEND.search(body)
        if month and spend:
            old = "" if month[1] == f"{now:%Y-%m}" else " (no report for this month yet)"
            return f"${spend[1]} of ${spend[2]} in {month[1]}{old}"
    return "no budget report in this repository (`axi release ci-health` measures it)"


def dials(repo: str, want: Mapping[str, str], *, run: Gh = gh, now: datetime | None = None) -> dict[str, Any]:
    """What is set and what it does; with ``want``, also what would change. Reads only."""
    info = json.loads(run(["api", f"repos/{repo}"], None))
    branch = info["default_branch"]
    try:
        text = run(["api", "-H", "Accept: application/vnd.github.raw", f"repos/{repo}/contents/{CONFIG}?ref={branch}"], None)
    except Unread as exc:
        if "404" not in str(exc):
            raise
        raise Unread(f"{repo} has no {CONFIG}: RIVET does not land there") from exc
    data = tomllib.loads(text)
    queue = data.get("queue") if isinstance(data.get("queue"), Mapping) else {}
    now_levels = read_levels(data)
    value: dict[str, Any] = {
        "repo": repo, "branch": branch, "levels": now_levels, "effect": effect(now_levels, queue),
        "set_by_hand": sorted(k for k in asdict(Settings()) if k in queue),
        "spend": month_spend(repo, run, now or datetime.now(UTC)),
    }
    lines = [f"{repo}" + ("" if now_levels else ": no dials set, so RIVET uses its defaults")]
    for name in NAMES:
        lines.append(f"  {name:<9} {(now_levels or {}).get(name, '-'):<7} {MEANING[name]}")
    lines += ["", *(f"  {line}" for line in in_words(value["effect"]))]
    if value["set_by_hand"]:
        lines.append(f"  Set in [queue], which wins over the dials: {', '.join(value['set_by_hand'])}.")
    lines += ["", f"  CI spend: {value['spend']}"]
    changed = {name: level for name, level in want.items() if (now_levels or {}).get(name) != level}
    if want and not changed:
        lines += ["", "Already set that way."]
    elif changed:
        new_levels = {**dict.fromkeys(NAMES, "normal"), **(now_levels or {}), **changed}
        new = effect(new_levels, queue)
        value |= {"new_levels": new_levels, "new_effect": new, "changed": changed, "new_text": edited(text, new_levels)}
        was = in_words(value["effect"])
        differs = [f"  {line}" for line in in_words(new) if line not in was]
        asked = " ".join(f"--{name} {level}" for name, level in changed.items())
        lines += ["", "With " + ", ".join(f"{name} {level}" for name, level in changed.items()) + ":",
                  *(differs or ["  Nothing RIVET does would change."]),
                  "", f"To ask for it in a pull request: axi release dials --repo {repo} {asked} --act"]
    value["text"] = "\n".join(lines)
    return value


def propose(value: Mapping[str, Any], run: Gh = gh) -> str:
    """Open the pull request that changes the levels, or return the one already open."""
    import hashlib

    repo, text = value["repo"], value["new_text"]
    branch = f"rivet/dials-{hashlib.sha256(text.encode()).hexdigest()[:10]}"
    open_now = json.loads(run(["api", f"repos/{repo}/pulls?state=open&head={repo.split('/')[0]}:{branch}"], None) or "[]")
    if open_now:
        return str(open_now[0]["html_url"])
    me = json.loads(run(["api", "user"], None))
    who = {"name": me["login"], "email": f"{me['id']}+{me['login']}@users.noreply.github.com"}
    head = json.loads(run(["api", f"repos/{repo}/git/ref/heads/{value['branch']}"], None))["object"]["sha"]
    tree = json.loads(run(["api", "-X", "POST", f"repos/{repo}/git/trees"], {
        "base_tree": head, "tree": [{"path": CONFIG, "mode": "100644", "type": "blob", "content": text}]}))["sha"]
    said = ", ".join(f"{name} {level}" for name, level in value["changed"].items())
    title = f"ci: RIVET dials: {said}"
    commit = json.loads(run(["api", "-X", "POST", f"repos/{repo}/git/commits"], {
        "message": f"{title}\n\nSigned-off-by: {who['name']} <{who['email']}>", "tree": tree, "parents": [head], "author": who,
    }))["sha"]
    try:
        run(["api", "-X", "POST", f"repos/{repo}/git/refs"], {"ref": f"refs/heads/{branch}", "sha": commit})
    except Unread:  # left over from an earlier, closed proposal; only this command writes to it
        run(["api", "-X", "PATCH", f"repos/{repo}/git/refs/heads/{branch}"], {"sha": commit, "force": True})
    rows = "\n".join(f"| {n} | {(value['levels'] or {}).get(n, 'not set')} | {value['new_levels'][n]} |" for n in NAMES)
    body = (f"Changes how RIVET balances velocity, quality and cost here.\n\n| Dial | Now | New |\n| --- | --- | --- |\n{rows}\n\n"
            + "\n".join(f"- {line}" for line in in_words(value["new_effect"]))
            + "\n\nOpened by `axi release dials`. It works from the next RIVET run after this lands.")
    made = json.loads(run(["api", "-X", "POST", f"repos/{repo}/pulls"], {
        "title": title, "head": branch, "base": value["branch"], "body": body}))
    return str(made["html_url"])
