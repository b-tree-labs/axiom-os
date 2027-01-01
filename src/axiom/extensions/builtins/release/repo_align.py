# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Find new repositories, and repositories whose agent instructions or RIVET setup fell behind (#2463).

What an agent does before it pushes decides a large part of the CI bill, and the file it reads
is ``AGENTS.md``. Once a day a node that was armed reads every repository of the named owners
(one query per owner) and checks the ones its person mainly writes:

* ``instructions``: no instruction file, no "CI costs money" section or an old one, a CLAUDE.md
  that never mentions a separate AGENTS.md, an old copy of the repo standard's section.
* ``contradiction``: the file names a workflow that does not exist, or says to arm auto-merge
  where RIVET lands.
* ``rivet``: the landing workflow is on a bigger runner than it needs or starts on a bot's
  comment (#2977), or an action is both allowed and in need of approval (#2940).
* ``no-ci``: nothing checks a change (#2408).
* ``github``: where RIVET lands, the repository's GitHub settings (``github_settings``). The safe
  ones are set, and every change is logged; protection, rulesets and reviews are only reported.

The result is one issue in the home repository, rewritten in place and closed when all is well.
With ``propose`` it also opens one pull request per repository where RIVET lands, which adds or
refreshes the managed sections and the files generated from them. Text outside the markers is
the repository's own and is never touched. Repositories other people mainly write are never
judged and never written to.
"""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from axiom.extensions.builtins.context import generators, standard
from axiom.memory.rendering import splice_marked_block

BEGIN = "<!-- axiom:ci-cost:begin -->"
END = "<!-- axiom:ci-cost:end -->"
TITLE = "RIVET: repositories to line up"
MARKER = "<!-- rivet-repo-align -->"
BRANCH = "rivet/agent-instructions"
NEW_DAYS = 14
_LANDER = "rivet-lander.yml"
_REPEAT = timedelta(minutes=15)

#: The one source of these rules: the AGENTS.md section and the ``push_advice`` tool both use it.
#: The first four hold everywhere; the last two only where RIVET lands.
RULES = (
    "Open a pull request as a draft. Mark it ready once, when it is finished.",
    "Finish the change, then push once. Each push can run every check again.",
    "Let the pre-push checks run, and fix what they find. Do not use `--no-verify`.",
    "Read why a check failed before you run it again.",
    "RIVET lands ready pull requests. Do not merge by hand, and do not update a branch only because it is behind.",
    "Use the `urgent` label only for something that cannot wait for the next batch.",
)

BLOCK = f"""{BEGIN}
<!-- Managed by RIVET. Write your own text outside these markers. -->

## CI costs money: how to push here

{chr(10).join(f"- {rule}" for rule in RULES)}
{END}"""

QUERY = """query($owner:String!,$after:String){repositoryOwner(login:$owner){
 repositories(first:50,after:$after,ownerAffiliations:OWNER,isArchived:false,isFork:false){
 pageInfo{hasNextPage endCursor} nodes{nameWithOwner createdAt isEmpty isMirror defaultBranchRef{name}
 agents:object(expression:"HEAD:AGENTS.md"){... on Blob{text}}
 claude:object(expression:"HEAD:CLAUDE.md"){... on Blob{text}}
 flows:object(expression:"HEAD:.github/workflows"){... on Tree{entries{name}}}
 lander:object(expression:"HEAD:.github/workflows/rivet-lander.yml"){... on Blob{text}}
 config:object(expression:"HEAD:.axiom/release-lander.toml"){... on Blob{text}}}}}}"""

#: ``gh`` with arguments and optional JSON on stdin; returns stdout, raises :class:`Unread`.
Gh = Callable[[list[str], Any], str]


class Unread(RuntimeError):
    """GitHub did not answer, or refused."""


def gh(args: list[str], body: Any = None) -> str:
    done = subprocess.run(
        ["gh", *args, *(["--input", "-"] if body is not None else [])],
        input=json.dumps(body) if body is not None else None,
        capture_output=True, text=True, timeout=60, check=False,
    )
    if done.returncode:
        raise Unread((done.stderr.strip().splitlines() or ["gh failed"])[-1])
    return done.stdout


@dataclass(frozen=True)
class Finding:
    rule: str
    text: str


@dataclass
class Repo:
    name: str
    created: str = ""
    branch: str = "main"
    agents: str | None = None
    claude: str | None = None
    workflows: tuple[str, ...] = ()
    lander: str | None = None
    config: str | None = None
    empty: bool = False
    mirror: bool = False
    mine: bool = False
    findings: list[Finding] = field(default_factory=list)
    settled: Any = None

    @property
    def lands(self) -> bool:
        return self.lander is not None

    @property
    def file(self) -> str:
        """The instruction file an agent really reads: a link is followed, a lone CLAUDE.md is it."""
        if self.agents is not None and self.agents.strip() != "CLAUDE.md":
            return "AGENTS.md"
        return "CLAUDE.md" if self.claude is not None and self.claude.strip() != "AGENTS.md" else "AGENTS.md"

    @property
    def text(self) -> str | None:
        return self.agents if self.file == "AGENTS.md" else self.claude


# ------------------------------------------------------------------------ the rules


_NOTE = re.compile(r"^<!-- Managed by RIVET.*-->$", re.M)


def section_state(text: str) -> str:
    """``current`` | ``outdated`` | ``missing`` | ``unbalanced``."""
    begins, ends = text.count(BEGIN), text.count(END)
    if not begins and not ends:
        return "missing"
    if begins != 1 or ends != 1 or text.index(END) < text.index(BEGIN):
        return "unbalanced"
    # Only the rules count: a new wording of the note above them is not worth a pull request.
    held = text[text.index(BEGIN) : text.index(END) + len(END)]
    return "current" if _NOTE.sub("", held) == _NOTE.sub("", BLOCK) else "outdated"


def aligned(text: str | None, name: str) -> str:
    """The file with its managed sections current. Everything else is kept byte for byte."""
    if not text:
        return f"# {name.partition('/')[2]}\n\n{BLOCK}\n"
    text = standard.refresh_block(text)
    state = section_state(text)
    if state in ("unbalanced", "current"):
        return text
    if state == "missing":
        gap = "" if text.endswith("\n\n") else "\n" if text.endswith("\n") else "\n\n"
        return f"{text}{gap}{BLOCK}\n"
    return splice_marked_block(text, BLOCK, begin=BEGIN, end=END)


_WORKFLOW = re.compile(r"(?:\.github/workflows/|`)((?:\d\d-)?[\w-]+\.ya?ml)\b")
_NOT = re.compile(r"\b(not|never|don't|no longer|instead of|without)\b", re.I)


def _instructions(repo: Repo) -> Iterable[Finding]:
    text = repo.text
    if not text or not text.strip():
        yield Finding("instructions", "has no AGENTS.md")
        return
    if repo.lands:
        state = section_state(text)
        if state == "missing":
            yield Finding("instructions", f"{repo.file} says nothing about CI cost")
        elif state != "current":
            yield Finding("instructions", f"{repo.file}'s CI cost section is {state}")
    if standard.block_state(text) == "outdated":
        yield Finding("instructions", f"{repo.file} has an old copy of the repo standard's section")
    both = repo.file == "AGENTS.md" and repo.claude and repo.claude.strip() != "AGENTS.md"
    if both and "AGENTS.md" not in repo.claude and repo.claude != text:
        yield Finding("instructions", "CLAUDE.md is a separate file that never mentions AGENTS.md")
    if repo.workflows:
        gone = {
            m[1] for m in _WORKFLOW.finditer(text)
            if m[0].startswith(".github") or re.match(r"\d\d-", m[1])
        } - set(repo.workflows)
        if gone:
            yield Finding("contradiction", f"{repo.file} names workflows that do not exist: {', '.join(sorted(gone))}")
    if repo.lands and any("gh pr merge" in line and not _NOT.search(line) for line in text.splitlines()):
        yield Finding("contradiction", f"{repo.file} says to run `gh pr merge`, but RIVET lands here")


def _rivet(repo: Repo) -> Iterable[Finding]:
    if not repo.workflows:
        yield Finding("no-ci", "has no workflow, so nothing checks a change")
        return
    if not repo.lands:
        return
    lander = repo.lander or ""
    if "ubuntu-slim" not in lander:
        yield Finding("rivet", "RIVET runs on a bigger runner than it needs")
    if "issue_comment" in lander and not re.search(r"comment\.user\.type|startsWith\(github\.event\.comment\.body", lander):
        yield Finding("rivet", "a bot's comment starts a RIVET run")
    try:
        raci = tomllib.loads(repo.config or "").get("raci") or {}
        allowed, asks = set(raci.get("auto_allowed") or ()), raci.get("needs_approval")
        twice = sorted(allowed & set(asks or ()))
        # Without the second list, every other action asks. With it, one in neither is never done.
        never = [] if asks is None or "ci_start" in allowed | set(asks) else ["ci_start"]
    except (tomllib.TOMLDecodeError, AttributeError, TypeError):
        yield Finding("rivet", ".axiom/release-lander.toml cannot be read")
        return
    if twice:
        yield Finding("rivet", f"{', '.join(twice)} listed as both allowed and needing approval; allowed wins")
    if never:
        yield Finding("rivet", "ci_start is in neither list, so RIVET never starts missing checks")


def judge(repo: Repo) -> list[Finding]:
    return [] if repo.empty else [*_instructions(repo), *_rivet(repo)]


# ------------------------------------------------------------------------ reading


def _text(node: Any) -> str | None:
    return node.get("text") if isinstance(node, Mapping) else None


def read_owner(owner: str, run: Gh) -> list[Repo]:
    found: list[Repo] = []
    after = ""
    while True:
        args = ["api", "graphql", "-f", f"query={QUERY}", "-f", f"owner={owner}"]
        data = json.loads(run([*args, *(["-f", f"after={after}"] if after else [])], None))
        holder = (data.get("data") or {}).get("repositoryOwner")
        if not holder:
            raise Unread(f"{owner}: not found")
        page = holder["repositories"]
        for node in page["nodes"]:
            found.append(Repo(
                name=node["nameWithOwner"], created=str(node.get("createdAt") or ""),
                branch=(node.get("defaultBranchRef") or {}).get("name") or "main",
                agents=_text(node.get("agents")), claude=_text(node.get("claude")),
                workflows=tuple(e["name"] for e in (node.get("flows") or {}).get("entries") or ()),
                lander=_text(node.get("lander")), config=_text(node.get("config")),
                empty=bool(node.get("isEmpty")), mirror=bool(node.get("isMirror")),
            ))
        if not page["pageInfo"]["hasNextPage"]:
            return found
        after = page["pageInfo"]["endCursor"]


def mainly_mine(name: str, login: str, run: Gh) -> bool:
    """The person with the most commits, bots left out. Nobody yet: not judged."""
    raw = run(["api", f"repos/{name}/contributors?per_page=10"], None)
    people = [c for c in json.loads(raw or "[]") if c.get("type") != "Bot"]
    return bool(people) and str(people[0].get("login")).lower() == login.lower()


def repeat_pushes(name: str, run: Gh, *, now: datetime) -> tuple[int, int]:
    """(pushes that ran checks this week, those within 15 minutes of the one before).

    GitHub lists at most 1,000 runs, less than a busy repository starts in a week, so this
    follows one workflow: the one that ran most often in the week and still fits.
    """
    since = (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    tail = f"event=pull_request&created=%3E{since}&per_page=100"

    def ask(where: str) -> dict:
        return json.loads(run(["api", f"repos/{name}/actions/{where}"], None))

    commits: dict[Any, set[str]] = defaultdict(set)
    for item in ask(f"runs?{tail}").get("workflow_runs") or []:
        if not str(item.get("name") or "").upper().startswith("RIVET"):
            commits[item.get("workflow_id")].add(str(item.get("head_sha")))
    if not commits:
        return 0, 0
    likely = sorted(commits, key=lambda key: -len(commits[key]))[:6]
    totals = {key: int(ask(f"workflows/{key}/runs?{tail}&page=1").get("total_count") or 0) for key in likely}
    busiest = max(likely, key=lambda key: (totals[key] <= 1000, totals[key]))
    first: dict[tuple[str, str], datetime] = {}
    for page in range(1, 11):
        raw = ask(f"workflows/{busiest}/runs?{tail}&page={page}").get("workflow_runs") or []
        for item in raw:
            if item.get("conclusion") == "skipped":
                continue
            key = (str(item.get("head_branch")), str(item.get("head_sha")))
            when = datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
            first[key] = min(when, first.get(key, when))
        if len(raw) < 100:
            break
    pushes: dict[str, list[datetime]] = defaultdict(list)
    for (branch, _), when in first.items():
        pushes[branch].append(when)
    quick = sum(
        1 for times in pushes.values()
        for a, b in zip(sorted(times), sorted(times)[1:], strict=False) if b - a < _REPEAT
    )
    return len(first), quick


# ------------------------------------------------------------------------ this node's settings


@dataclass(frozen=True)
class Settings:
    owners: tuple[str, ...]
    home: str
    skip: tuple[str, ...] = ()
    propose: bool = False
    propose_skip: tuple[str, ...] = ()
    propose_per_run: int = 3
    github_settings: bool = True


def settings_path(state_dir: Path) -> Path:
    return Path(state_dir) / "agents" / "rivet" / "repo-align.toml"


def read_settings(state_dir: Path) -> Settings | None:
    """None when this node was never armed. A broken file raises: it is not the same as none."""
    path = settings_path(state_dir)
    if not path.exists():
        return None
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    if not data.get("owners") or "/" not in str(data.get("home") or ""):
        raise ValueError(f"{path}: needs owners = [...] and home = \"owner/name\"")
    return Settings(
        owners=tuple(data["owners"]), home=str(data["home"]), skip=tuple(data.get("skip") or ()),
        propose=data.get("propose") is True, propose_skip=tuple(data.get("propose_skip") or ()),
        propose_per_run=int(data.get("propose_per_run", 3)),
        github_settings=data.get("github_settings", True) is True,
    )


def _seen_path(state_dir: Path) -> Path:
    return Path(state_dir) / "agents" / "rivet" / "repo-align-seen.json"


# ------------------------------------------------------------------------ the report


def report(repos: list[Repo], new: list[Repo], pushes: Mapping[str, tuple[int, int]],
           proposed: Mapping[str, str], errors: list[str]) -> str:
    from . import github_settings

    lines = [MARKER, "RIVET rewrites this once a day and closes it when nothing is left.", ""]
    if new:
        lines += ["## New repositories", ""]
        for repo in new:
            has = "RIVET lands here" if repo.lands else "has CI, no RIVET" if repo.workflows else "no CI"
            lines.append(f"- {repo.name}: made {repo.created[:10]}, {has}")
        lines.append("")
    off = [repo for repo in repos if repo.findings]
    if off:
        lines += ["## Out of line", ""]
        for repo in off:
            lines.append(f"- **{repo.name}**" + (f" (fix proposed: {proposed[repo.name]})" if repo.name in proposed else ""))
            lines += [f"  - {item.text}" for item in repo.findings]
        lines.append("")
    busy = {name: count for name, count in pushes.items() if count[1]}
    if busy:
        lines += ["## Pushed again within 15 minutes, last 7 days", "", "| Repository | Pushes that ran checks | Soon after another |", "|---|---|---|"]
        lines += [f"| {n} | {a} | {q} ({100 * q // a}%) |" for n, (a, q) in sorted(busy.items(), key=lambda i: -i[1][1])]
        lines.append("")
    settled = [repo.settled for repo in repos if repo.settled]
    if changed := [item for item in settled if item.changed]:
        lines += ["## GitHub settings changed", ""]
        for item in changed:
            lines += [f"- **{item.name}**", *(f"  - {change}" for change in item.changed), f"  - undo: `{item.undo()}`"]
        lines.append("")
    if said := github_settings.no_admin(settled):
        lines += [said, ""]
    if errors:
        lines += ["## Not read", "", *[f"- {item}" for item in errors], ""]
    return "\n".join(lines).rstrip() + "\n"


def publish(home: str, body: str, *, clean: bool, new: list[Repo], run: Gh) -> str:
    """Keep the one issue. An edit notifies nobody, so a new repository also gets one comment."""
    found = json.loads(run(["issue", "list", "--repo", home, "--state", "open", "--search", f'in:title "{TITLE}"',
                            "--json", "number,title,body,url"], None) or "[]")
    mine = [i for i in found if i["title"] == TITLE and MARKER in (i.get("body") or "")]
    if clean:
        for item in mine:
            run(["issue", "close", str(item["number"]), "--repo", home, "--comment", "Every repository is in line."], None)
        return ""
    if not mine:
        return run(["issue", "create", "--repo", home, "--title", TITLE, "--body", body], None).strip()
    item = mine[0]
    if (item.get("body") or "").strip() != body.strip():
        run(["issue", "edit", str(item["number"]), "--repo", home, "--body", body], None)
    if new:
        named = ", ".join(repo.name for repo in new)
        run(["issue", "comment", str(item["number"]), "--repo", home, "--body", f"New: {named}"], None)
    return str(item["url"])


# ------------------------------------------------------------------------ the proposal


def _file(name: str, path: str, run: Gh) -> str | None:
    try:
        return run(["api", f"repos/{name}/contents/{path}", "-H", "Accept: application/vnd.github.raw"], None)
    except Unread as exc:
        if "404" in str(exc):
            return None
        raise


def changes(repo: Repo, run: Gh) -> list[dict[str, str]]:
    """The tree entries that bring the repository's instructions in line. Empty: nothing to do."""
    want = aligned(repo.text, repo.name)
    if want == repo.text:
        return []
    out = [{"path": repo.file, "mode": "100644", "type": "blob", "content": want}]
    if repo.text is None:
        out.append({"path": "CLAUDE.md", "mode": "120000", "type": "blob", "content": "AGENTS.md"})
    if repo.file == "AGENTS.md":
        for target in generators.TARGETS:
            have = _file(repo.name, target.relpath, run)
            if have and generators.GENERATED_MARKER in have:
                out.append({"path": target.relpath, "mode": "100644", "type": "blob", "content": target.render(want)})
    return out


PR_BODY = """Agents read this file before they push, and what they do then decides much of the CI bill.

- Adds or refreshes the short section between the `axiom:ci-cost` markers.{more}
- Text outside the markers is this repository's own and is unchanged.

Opened by `axi release repo-align`. Close it to say no: it is not opened again until the section's text changes.
"""


def propose(repo: Repo, login: str, user_id: int, run: Gh) -> str:
    """Open the pull request and return its address. Empty when there is nothing to do, or it was refused."""
    entries = changes(repo, run)
    if not entries:
        return ""
    owner = repo.name.partition("/")[0]
    earlier = json.loads(run(["api", f"repos/{repo.name}/pulls?state=all&head={owner}:{BRANCH}&per_page=10"], None) or "[]")
    for pull in earlier:
        if pull["state"] == "open":
            return str(pull["html_url"])
        if not pull.get("merged_at") and _stamp() in str(pull.get("body") or ""):
            return ""  # closed without merging: the answer was no
    head = json.loads(run(["api", f"repos/{repo.name}/git/ref/heads/{repo.branch}"], None))["object"]["sha"]
    tree = json.loads(run(["api", "-X", "POST", f"repos/{repo.name}/git/trees"], {"base_tree": head, "tree": entries}))["sha"]
    who = {"name": login, "email": f"{user_id}+{login}@users.noreply.github.com"}
    title = "docs: tell agents how to push without wasting CI"
    commit = json.loads(run(["api", "-X", "POST", f"repos/{repo.name}/git/commits"], {
        "message": f"{title}\n\nSigned-off-by: {who['name']} <{who['email']}>",
        "tree": tree, "parents": [head], "author": who,
    }))["sha"]
    if earlier:
        # The branch of a landed proposal may be left over. Only this tool writes to it.
        try:
            run(["api", "-X", "DELETE", f"repos/{repo.name}/git/refs/heads/{BRANCH}"], None)
        except Unread:
            pass
    run(["api", "-X", "POST", f"repos/{repo.name}/git/refs"], {"ref": f"refs/heads/{BRANCH}", "sha": commit})
    more = f"\n- Refreshes the files generated from it: {len(entries) - 1}." if len(entries) > 1 and repo.text else ""
    if repo.text is None:
        more = "\n- Creates the file, with CLAUDE.md as a link to it, because there was none."
    made = json.loads(run(["api", "-X", "POST", f"repos/{repo.name}/pulls"], {
        "title": title, "head": BRANCH, "base": repo.branch, "body": PR_BODY.format(more=more) + "\n" + _stamp(),
    }))
    return str(made["html_url"])


def _stamp() -> str:
    import hashlib

    return f"<!-- repo-align {hashlib.sha256((BLOCK + standard.render_block()).encode()).hexdigest()[:12]} -->"


# ------------------------------------------------------------------------ one pass


def judged(repos: Iterable[Repo], settings: Settings) -> list[Repo]:
    """The repositories worth reading further: not empty, not a mirror, not named in ``skip``."""
    skip = {name.lower() for name in settings.skip}
    return [repo for repo in repos
            if not (repo.empty or repo.mirror or repo.name.lower() in skip or repo.name.endswith("/.github"))]


def landing(settings: Settings, run: Gh) -> list[str]:
    """The names of this node's repositories where RIVET lands and its person mainly writes."""
    login = str(json.loads(run(["api", "user"], None))["login"])
    repos = [repo for owner in settings.owners for repo in read_owner(owner, run)]
    return [repo.name for repo in judged(repos, settings) if repo.lands and mainly_mine(repo.name, login, run)]


def survey(settings: Settings, state_dir: Path, *, run: Gh = gh, now: datetime | None = None,
           write: bool = True) -> dict[str, Any]:
    """Read, judge, and (with ``write``) report and propose."""
    from . import github_settings

    now = now or datetime.now(UTC)
    me = json.loads(run(["api", "user"], None))
    login, errors, repos = str(me["login"]), [], []
    for owner in settings.owners:
        try:
            repos += read_owner(owner, run)
        except (Unread, KeyError, ValueError) as exc:
            errors.append(f"{owner}: {exc}")
    if not repos:
        raise Unread("; ".join(errors) or "no repository found")
    path = _seen_path(state_dir)
    try:
        seen: dict[str, str] | None = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        seen = None  # the first pass: every repository is known from here on
    hands_off = {name.lower() for name in settings.propose_skip}
    fresh, recent, pushes = [], [], {}
    known = dict(seen or {})
    for repo in repos:
        if repo.name not in known:
            known[repo.name] = now.isoformat() if seen is not None else ""
            if seen is not None:
                fresh.append(repo)
        first = known[repo.name]
        if first and now - datetime.fromisoformat(first) < timedelta(days=NEW_DAYS):
            recent.append(repo)

    def look(repo: Repo) -> str:
        try:
            repo.mine = mainly_mine(repo.name, login, run)
            if repo.mine:
                repo.findings = judge(repo)
                if repo.lands:
                    pushes[repo.name] = repeat_pushes(repo.name, run, now=now)
                    act = write and settings.github_settings and repo.name.lower() not in hands_off
                    repo.settled = done = github_settings.settle(repo.name, state_dir, run=run, act=act)
                    repo.findings += [Finding("github", item) for item in done.findings]
                    if done.admin and not act:
                        repo.findings += [Finding("github", f"would set {item}") for item in done.left]
                    return done.error
        except (Unread, KeyError, ValueError, subprocess.TimeoutExpired) as exc:
            return f"{repo.name}: {exc}"
        return ""

    wanted = judged(repos, settings)
    with ThreadPoolExecutor(6) as pool:
        errors += [why for why in pool.map(look, wanted) if why]
    mine = [repo for repo in repos if repo.mine]
    proposed: dict[str, str] = {}
    if write and settings.propose:
        for repo in mine:
            wrong = any(item.rule == "instructions" for item in repo.findings)
            if not (repo.lands and wrong) or repo.name.lower() in hands_off or len(proposed) >= settings.propose_per_run:
                continue
            try:
                url = propose(repo, login, int(me["id"]), run)
            except (Unread, KeyError, ValueError) as exc:
                errors.append(f"{repo.name}: no pull request: {exc}")
                continue
            if url:
                proposed[repo.name] = url
    text = report(mine, recent, pushes, proposed, errors)
    clean = not errors and not recent and not any(repo.findings for repo in mine)
    url = ""
    if write:
        url = publish(settings.home, text, clean=clean, new=fresh, run=run)
        # Last: a pass that could not report a new repository finds it again.
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(known, indent=1, sort_keys=True), encoding="utf-8")
    return {
        "read": len(repos), "judged": len(mine), "new": [r.name for r in fresh], "proposed": proposed,
        "settings_changed": {r.name: [str(c) for c in r.settled.changed] for r in mine if r.settled and r.settled.changed},
        "findings": {r.name: [f.text for f in r.findings] for r in mine if r.findings},
        "pushes": {n: list(c) for n, c in pushes.items()}, "errors": errors, "issue": url, "text": text,
    }
