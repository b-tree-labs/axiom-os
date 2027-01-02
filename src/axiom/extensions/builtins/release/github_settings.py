# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Set a repository's GitHub settings to what RIVET needs, and keep them there.

``differences`` is pure: facts in, a list of changes out, each with its reason. Those are the
repository's own merge settings, which one call puts back, so ``--act`` and the daily align run
apply them. ``findings`` is what a person has to decide: branch protection, rulesets, reviews and
other tools that merge. Nothing here ever writes to those.

A repository says otherwise in ``.axiom/release-lander.toml``::

    [github_settings]
    enabled = true                    # false: change nothing and report nothing
    allow_update_branch = "leave"     # leave this one alone
    delete_branch_on_merge = false    # or ask for another value

A merge method RIVET or a workflow uses is never switched off, whatever that table says. The
lander merges with a merge commit and ``/rivet merge`` squashes, so both stay on.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import product
from pathlib import Path
from typing import Any

import yaml

from .lander.checks import required_contexts
from .repo_align import Gh, Unread, gh

CONFIG = ".axiom/release-lander.toml"
LANDER = "rivet-lander.yml"
TITLE, MESSAGE = "squash_merge_commit_title", "squash_merge_commit_message"
_METHOD = {"squash": "allow_squash_merge", "merge": "allow_merge_commit", "rebase": "allow_rebase_merge"}
_VALUES: dict[str, tuple] = {
    **{name: (True, False) for name in _METHOD.values()},
    "delete_branch_on_merge": (True, False),
    "allow_update_branch": (True, False),
    "allow_auto_merge": (True, False),
    TITLE: ("PR_TITLE", "COMMIT_OR_PR_TITLE"),
    MESSAGE: ("PR_BODY", "COMMIT_MESSAGES", "BLANK"),
}
#: Branches that outlive a pull request merged from them. ``release/1.2.3`` is not one: it carries
#: one version change and the tag keeps the commit.
LONG_LIVED = re.compile(r"^(main|master|dev|develop|development|trunk|next|staging|production|(release|hotfix)[/-].*\bx)$")
_FIXED = ("main", "master", "dev", "develop", "development", "trunk", "next", "staging", "production")
_ACTIONS_APP = 15368  # GitHub Actions' own app id, the same everywhere
_BOT_FILE = re.compile(r"^(\.?mergify\.yml|\.mergify|\.kodiak\.toml|bors\.toml|(auto-?merge)\.ya?ml)$", re.I)
_BOT_LABEL = re.compile(r"^(auto-?merge|kodiak.*|mergify.*|bors.*|ready-to-merge|merge-queue)$", re.I)
_MERGES = re.compile(
    r"gh pr merge|enablePullRequestAutoMerge|enable-pull-request-automerge|automerge-action|/pulls/\S+/merge\b", re.I)
_AUTO = re.compile(r"gh pr merge.*--auto\b|enablePullRequestAutoMerge|enable-pull-request-automerge", re.I)


class Unclear(ValueError):
    """The repository's config does not say clearly what it wants."""


@dataclass(frozen=True)
class Difference:
    setting: str
    old: Any
    new: Any
    reason: str

    def __str__(self) -> str:
        return f"{self.setting}: {_say(self.old)} -> {_say(self.new)} ({self.reason})"


@dataclass(frozen=True)
class Facts:
    """What GitHub says about one repository. None means it could not be read."""

    name: str
    admin: bool = True
    settings: Mapping[str, Any] = field(default_factory=dict)
    config: str = ""
    workflows: Mapping[str, str] = field(default_factory=dict)
    protection: Mapping[str, Any] | None = None
    protection_read: bool = True
    rules: Sequence[Mapping[str, Any]] = ()
    rules_read: bool = True
    #: Check names the last pull requests reported.
    reported: frozenset[str] | None = frozenset()
    #: Whether RIVET's app may pass a review rule, by ruleset id, or ``"classic"``.
    bypass: Mapping[Any, bool | None] = field(default_factory=dict)
    files: tuple[str, ...] = ()
    labels: tuple[str, ...] = ()
    #: Long-lived branches a pull request was opened from, with nothing against their deletion.
    long_lived: tuple[str, ...] = ()


def _say(value: Any) -> str:
    return str(value).lower() if isinstance(value, bool) else str(value)


# ------------------------------------------------------------------------ what the repository wants


def _config(facts: Facts) -> tuple[dict, dict]:
    """The lander config and its ``[github_settings]``. Raises :class:`Unclear`."""
    try:
        data = tomllib.loads(facts.config or "")
    except tomllib.TOMLDecodeError as exc:
        raise Unclear(f"{CONFIG} cannot be read") from exc
    table = data.get("github_settings", {})
    if not isinstance(table, dict):
        raise Unclear(f"{CONFIG}: github_settings must be a table")
    if not isinstance(table.get("enabled", True), bool):
        raise Unclear(f"{CONFIG}: [github_settings] enabled must be true or false")
    for key, value in table.items():
        if key != "enabled" and (key not in _VALUES or not any(value is v or value == v and isinstance(v, str)
                                                               for v in (*_VALUES[key], "leave"))):
            raise Unclear(f"{CONFIG}: [github_settings] {key} = {_say(value)} is not a setting or value RIVET knows")
    return data, table


def _lines(text: str) -> list[str]:
    """A workflow's lines without comments, with continued shell lines joined."""
    kept = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    return re.sub(r"\\\n\s*", " ", kept).splitlines()


def _allowed(data: Mapping) -> set[str]:
    raci = data.get("raci")
    names = raci.get("auto_allowed") if isinstance(raci, Mapping) else None
    return {str(n) for n in names} if isinstance(names, list) else set()


def methods_in_use(facts: Facts) -> set[str] | None:
    """The merge methods something here uses. None: a merge queue decides, so nobody can say."""
    data, _ = _config(facts)
    if str(data.get("land_method") or "merge") != "merge":
        return None
    used = {"merge", "squash"}  # the lander's own merge, and `/rivet merge`
    for text in facts.workflows.values():
        for line in _lines(text):
            if _MERGES.search(line) or "merge_method" in line:
                used |= {m for m in _METHOD if re.search(rf"--{m}\b|merge_method\W+{m}\b", line)}
    return used


def _uses_auto_merge(facts: Facts, data: Mapping) -> bool:
    if data.get("land_method") == "enqueue" or "drift_repair" in _allowed(data):
        return True
    return any(_AUTO.search(line) for text in facts.workflows.values() for line in _lines(text))


def _wanted(facts: Facts) -> dict[str, tuple[Any, str]]:
    data, table = _config(facts)
    if not table.get("enabled", True):
        return {}
    used = methods_in_use(facts)
    want: dict[str, tuple[Any, str]] = {}
    if used is not None:
        for method, setting in _METHOD.items():
            if method in used:
                want[setting] = (True, "RIVET or a workflow here merges this way")
            else:
                want[setting] = (False, "nothing here merges this way, and one way less keeps history even")
    want[TITLE] = ("PR_TITLE", "a squashed commit reads like its pull request")
    want[MESSAGE] = ("PR_BODY", "a squashed commit reads like its pull request")
    if data.get("delete_head_on_land", True) is not False and not facts.long_lived:
        want["delete_branch_on_merge"] = (True, "merged branches pile up otherwise")
    want["allow_update_branch"] = (True, "a branch that is behind can be updated with one click")
    if _uses_auto_merge(facts, data):
        want["allow_auto_merge"] = (True, "RIVET or a workflow here arms auto-merge")
    for key, value in table.items():
        if key == "enabled":
            continue
        if value == "leave":
            want.pop(key, None)
        elif not (value is False and key in _METHOD.values() and want.get(key, (False,))[0] is True):
            want[key] = (value, f"asked for in {CONFIG}")
    return want


def differences(facts: Facts) -> list[Difference]:
    """The settings to change, each with its reason. Empty when the config is not clear."""
    try:
        want = _wanted(facts)
    except Unclear:
        return []
    have = facts.settings
    return [Difference(key, have[key], new, why) for key, (new, why) in want.items()
            if have.get(key) is not None and have[key] != new]


# ------------------------------------------------------------------------ what a person decides


_EXPR = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")


def _axis(matrix: Any, key: str) -> list[str] | None:
    """The values one matrix key can take, or None when they are worked out in the run."""
    if not isinstance(matrix, dict) or any(isinstance(matrix.get(k), str) for k in (key, "include")):
        return None
    rows = [*(matrix.get(key) or []), *(r[key] for r in matrix.get("include") or [] if isinstance(r, dict) and key in r)]
    return [_say(v) for v in rows] if rows and all(isinstance(v, str | int | float) for v in rows) else None


def _names(job_id: str, job: Mapping) -> str:
    """A pattern for the check names one job reports."""
    matrix = (job.get("strategy") or {}).get("matrix") if isinstance(job.get("strategy"), dict) else None
    name = str(job.get("name") or job_id)

    def fill(match: re.Match) -> str:
        key = re.fullmatch(r"matrix\.([\w-]+)", match[1])
        values = _axis(matrix, key[1]) if key else None
        return f"(?:{'|'.join(map(re.escape, values))})" if values else ".*"

    parts, at = [], 0
    for match in _EXPR.finditer(name):
        parts += [re.escape(name[at : match.start()]), fill(match)]
        at = match.end()
    pattern = "".join([*parts, re.escape(name[at:])])
    if matrix and not parts:
        axes = [_axis(matrix, k) for k in matrix] if isinstance(matrix, dict) and "include" not in matrix else [None]
        if any(a is None for a in axes):
            pattern += r"(?: \(.*\))?"
        else:
            pattern += rf" \((?:{'|'.join(re.escape(', '.join(row)) for row in product(*axes))})\)"
    return pattern + (" / .*" if job.get("uses") else "")


def _made(workflows: Mapping[str, str]) -> list[str] | None:
    """Patterns for every check name the workflows make on a change. None: one cannot be read."""
    found: list[str] = []
    for text in workflows.values():
        try:
            doc = yaml.safe_load(text) or {}
            on = doc.get("on", doc.get(True)) or ()
            events = {on} if isinstance(on, str) else set(on)
            if events and events <= {"schedule", "workflow_dispatch"}:
                continue
            found += [_names(str(key), job) for key, job in (doc.get("jobs") or {}).items()]
        except (yaml.YAMLError, AttributeError, TypeError):
            return None
    return found


def _gone(facts: Facts) -> list[str]:
    """Required checks that no workflow makes and no recent pull request reported."""
    made = _made(facts.workflows)
    if made is None or facts.reported is None:
        return []
    others = {str(row.get("context")) for kind, params in _parameters(facts) if kind == "required_status_checks"
              for row in params.get("checks") or params.get("required_status_checks") or []
              if (row.get("app_id") or row.get("integration_id") or _ACTIONS_APP) != _ACTIONS_APP}
    text = "\n".join(line for body in facts.workflows.values() for line in _lines(body))
    out = []
    for name in required_contexts(facts.protection, facts.rules):
        if name in facts.reported or (name in others and not facts.reported):
            continue
        if any(re.fullmatch(p, name) for p in made):
            continue
        # A step can post a check by name. A job's own name was judged above, trigger included.
        if re.search(rf"(?:context|name)[=:\"' ]+{re.escape(name)}(?:[\"'\s]|$)", text) and not _job_named(facts, name):
            continue
        out.append(name)
    return out


def _job_named(facts: Facts, name: str) -> bool:
    for body in facts.workflows.values():
        jobs = (yaml.safe_load(body) or {}).get("jobs") or {}
        if any(name in (str(key), str(job.get("name"))) for key, job in jobs.items()):
            return True
    return False


def _parameters(facts: Facts) -> Iterable[tuple[str, Mapping]]:
    classic = facts.protection or {}
    if isinstance(classic.get("required_status_checks"), Mapping):
        yield "required_status_checks", classic["required_status_checks"]
    for rule in facts.rules:
        yield str(rule.get("type")), rule.get("parameters") or {}


def _reviews(params: Mapping) -> bool:
    return bool((params.get("required_approving_review_count") or 0) > 0 or params.get("require_code_owner_review")
                or params.get("require_code_owner_reviews") or params.get("require_last_push_approval")
                or params.get("required_reviewers"))


def _review_rules(protection: Mapping | None, rules: Sequence[Mapping]) -> list[tuple[Any, str]]:
    """The rules that ask for a person's review: how ``bypass`` names each, and where it is."""
    out: list[tuple[Any, str]] = []
    if _reviews((protection or {}).get("required_pull_request_reviews") or {}):
        out.append(("classic", "branch protection"))
    out += [(r.get("ruleset_id"), "a ruleset") for r in rules
            if r.get("type") == "pull_request" and _reviews(r.get("parameters") or {})]
    return out


def _twice(facts: Facts) -> list[str]:
    classic, kinds = facts.protection or {}, {str(r.get("type")) for r in facts.rules}

    def on(key: str) -> bool:
        held = classic.get(key)
        return bool(held.get("enabled")) if isinstance(held, Mapping) and "enabled" in held else bool(held)

    both = sorted(set(required_contexts(classic, ())) & set(required_contexts(None, facts.rules)))
    out = [f"required check `{name}`" for name in both]
    out += [text for key, kind, text in (
        ("required_pull_request_reviews", "pull_request", "the pull request rule"),
        ("required_linear_history", "required_linear_history", "linear history"),
        ("required_signatures", "required_signatures", "signed commits"),
    ) if on(key) and kind in kinds]
    return out


def findings(facts: Facts) -> list[str]:
    """What is wrong and only a person may change. Plain sentences."""
    try:
        data, table = _config(facts)
        if not table.get("enabled", True):
            return []
        used, want = methods_in_use(facts), _wanted(facts)
    except Unclear as exc:
        return [f"{exc}, so no setting is changed"]
    out = [f"`{key}` = false is ignored: RIVET or a workflow here uses that way to merge"
           for key, value in table.items() if value is False and want.get(key, (False,))[0] is True]
    out += [f"required check `{name}` is made by no workflow, so it blocks every landing for ever; "
            "remove it from the rule or bring the job back" for name in _gone(facts)]
    if twice := _twice(facts):
        out.append(f"both branch protection and a ruleset hold {', '.join(twice)}; keep one, or a change to one does nothing")
    known = facts.rules_read and facts.protection_read and facts.admin
    if known and not required_contexts(facts.protection, facts.rules):
        out.append("no required checks, so GitHub lets anyone merge a red change; require the real CI job")
    for key, where in _review_rules(facts.protection, facts.rules):
        can = facts.bypass.get(key)
        if can is False:
            out.append(f"{where} asks for a review and RIVET's app is not on its bypass list, so RIVET cannot land without a person")
        elif can is None:
            out.append(f"{where} asks for a review; whether RIVET may bypass it could not be read")
    kinds = {kind for kind, _ in _parameters(facts)}
    linear = (facts.protection or {}).get("required_linear_history")
    if used and "merge" in used:
        if "required_linear_history" in kinds or (isinstance(linear, Mapping) and linear.get("enabled")):
            out.append("linear history is required, but RIVET lands with a merge commit, so nothing lands")
        if any(p.get("allowed_merge_methods") and "merge" not in p["allowed_merge_methods"]
               for k, p in _parameters(facts) if k == "pull_request"):
            out.append("a ruleset does not allow a merge commit, which is how RIVET lands")
    if any(p.get("strict") or p.get("strict_required_status_checks_policy")
           for k, p in _parameters(facts) if k == "required_status_checks"):
        out.append("branches must be up to date before merging, so every merge reruns every open pull request; "
                   "RIVET tests batches, so switch that off")
    if "merge_queue" in kinds and data.get("land_method") != "enqueue":
        out.append("GitHub's merge queue is on while RIVET lands its own batches; use one of them")
    out += [f"`{name}` sets up another tool that merges; remove it" for name in facts.files if _BOT_FILE.match(Path(name).name)]
    out += [f"`{name}` merges pull requests outside RIVET" for name, text in sorted(facts.workflows.items())
            if name != LANDER and any(_MERGES.search(line) for line in _lines(text))]
    old = [f"`{name}`" for name in facts.labels if _BOT_LABEL.match(name) and name not in facts.config]
    if old:
        out.append(f"label {', '.join(old)} belongs to another way of merging; delete it if nothing uses it")
    if facts.long_lived and table.get("delete_branch_on_merge") not in (False, True, "leave"):
        out.append(f"{', '.join(facts.long_lived)}: GitHub would delete this long-lived branch after a merge from it. "
                   "Protect it from deletion; until then delete_branch_on_merge is not switched on")
    return out


# ------------------------------------------------------------------------ reading


_FIELDS = "name associatedPullRequests(first:1){totalCount} branchProtectionRule{allowsDeletions}"
QUERY = """query($owner:String!,$name:String!){repository(owner:$owner,name:$name){
 config:object(expression:"HEAD:.axiom/release-lander.toml"){... on Blob{text}}
 lander:object(expression:"HEAD:.github/workflows/rivet-lander.yml"){... on Blob{text}}
 flows:object(expression:"HEAD:.github/workflows"){... on Tree{entries{name object{... on Blob{text}}}}}
 root:object(expression:"HEAD:"){... on Tree{entries{name}}}
 dotgithub:object(expression:"HEAD:.github"){... on Tree{entries{name}}}
 labels(first:100){nodes{name}}
 pullRequests(last:10){nodes{commits(last:1){nodes{commit{statusCheckRollup{contexts(first:100){totalCount
  nodes{... on CheckRun{name} ... on StatusContext{context}}}}}}}}}
 releases:refs(refPrefix:"refs/heads/",query:"release",first:100){nodes{%s}}
 hotfixes:refs(refPrefix:"refs/heads/",query:"hotfix",first:100){nodes{%s}}
 %s}}""" % (_FIELDS, _FIELDS, " ".join(f'b{i}:ref(qualifiedName:"refs/heads/{n}"){{{_FIELDS}}}' for i, n in enumerate(_FIXED)))


def _reported(pulls: Iterable[Mapping]) -> frozenset[str] | None:
    names: set[str] = set()
    for pull in pulls:
        for item in pull["commits"]["nodes"]:
            contexts = (item["commit"].get("statusCheckRollup") or {}).get("contexts") or {}
            if (contexts.get("totalCount") or 0) > 100:
                return None  # part of a list proves nothing about a name that is not in it
            names |= {str(n.get("name") or n.get("context")) for n in contexts.get("nodes") or []}
    return frozenset(names)


def _app_id(name: str, run: Gh) -> str:
    """The id of RIVET's app, from the variable the lander workflow reads. Empty: not known."""
    for path in (f"repos/{name}/actions/variables/RIVET_APP_ID", f"repos/{name}/actions/organization-variables?per_page=100"):
        try:
            data = json.loads(run(["api", path], None))
        except (Unread, ValueError):
            continue
        for row in data.get("variables") or [data]:
            if row.get("name") == "RIVET_APP_ID":
                return str(row.get("value") or "").strip()
    return ""


def _bypass(name: str, key: Any, app: str, protection: Mapping | None, run: Gh) -> bool | None:
    if not app:
        return None
    if key == "classic":
        allowed = ((protection or {}).get("required_pull_request_reviews") or {}).get("bypass_pull_request_allowances") or {}
        return any(str(a.get("id")) == app for a in allowed.get("apps") or [])
    try:
        actors = json.loads(run(["api", f"repos/{name}/rulesets/{key}"], None)).get("bypass_actors")
    except (Unread, ValueError):
        return None
    if actors is None:
        return None
    return any(a.get("actor_type") == "Integration" and str(a.get("actor_id")) == app for a in actors)


def read(name: str, run: Gh = gh) -> Facts:
    """Everything the two judgements need. Raises :class:`Unread` when the repository cannot be read."""

    def api(path: str) -> tuple[Any, str]:
        try:
            return json.loads(run(["api", path], None)), ""
        except (Unread, ValueError) as exc:
            return None, str(exc) or "unread"

    repo = json.loads(run(["api", f"repos/{name}"], None))
    owner, _, short = name.partition("/")
    held = json.loads(run(["api", "graphql", "-f", f"query={QUERY}", "-f", f"owner={owner}", "-f", f"name={short}"], None))
    held = (held.get("data") or {}).get("repository")
    if not held:
        raise Unread("not found")
    default = str(repo.get("default_branch") or "main")
    admin = bool((repo.get("permissions") or {}).get("admin"))
    protection, why = api(f"repos/{name}/branches/{default}/protection")
    rules, unread = api(f"repos/{name}/rules/branches/{default}?per_page=100")
    rules = rules if isinstance(rules, list) else []

    def text(key: str) -> str:
        return str((held.get(key) or {}).get("text") or "")

    config = text("config")
    other = re.search(r"^\s+config:\s*[\"']?([^\s\"'#]+)", "\n".join(_lines(text("lander"))), re.M)
    if other and other[1] != CONFIG:
        config = run(["api", f"repos/{name}/contents/{other[1]}", "-H", "Accept: application/vnd.github.raw"], None)
    refs = [*(held.get("releases") or {}).get("nodes", ()), *(held.get("hotfixes") or {}).get("nodes", ()),
            *(held.get(f"b{i}") for i in range(len(_FIXED)))]
    lasting = []
    for ref in refs:
        if not ref or ref["name"] == default or not LONG_LIVED.match(ref["name"]) or ref["name"] in lasting:
            continue
        if not ref["associatedPullRequests"]["totalCount"] or (ref.get("branchProtectionRule") or {}).get("allowsDeletions") is False:
            continue
        kept, _ = api(f"repos/{name}/rules/branches/{ref['name']}")
        if not any(r.get("type") == "deletion" for r in kept or []):
            lasting.append(ref["name"])
    asks = _review_rules(protection, rules)
    app = _app_id(name, run) if asks else ""
    return Facts(
        name=name, admin=admin, settings={key: repo.get(key) for key in _VALUES}, config=config,
        workflows={e["name"]: str((e.get("object") or {}).get("text") or "")
                   for e in (held.get("flows") or {}).get("entries") or () if e["name"].endswith((".yml", ".yaml"))},
        protection=protection, protection_read=not why or "not protected" in why.lower(),
        rules=rules, rules_read=not unread,
        reported=_reported((held.get("pullRequests") or {}).get("nodes") or ()),
        bypass={key: _bypass(name, key, app, protection, run) for key, _ in asks},
        files=tuple(e["name"] for key in ("root", "dotgithub") for e in (held.get(key) or {}).get("entries") or ()),
        labels=tuple(n["name"] for n in (held.get("labels") or {}).get("nodes") or ()),
        long_lived=tuple(lasting),
    )


# ------------------------------------------------------------------------ writing


def log_path(state_dir: Path) -> Path:
    return Path(state_dir) / "agents" / "rivet" / "github-settings.jsonl"


@dataclass
class Result:
    name: str
    admin: bool = True
    differences: list[Difference] = field(default_factory=list)
    findings: list[str] = field(default_factory=list)
    changed: list[Difference] = field(default_factory=list)
    before: Mapping[str, Any] = field(default_factory=dict)
    error: str = ""

    @property
    def left(self) -> list[Difference]:
        return [d for d in self.differences if d not in self.changed]

    def undo(self) -> str:
        """The command that puts the old values back."""
        values = {d.setting: d.old for d in self.changed}
        if values.keys() & {TITLE, MESSAGE}:  # GitHub takes the two only together
            values = {TITLE: self.before.get(TITLE), MESSAGE: self.before.get(MESSAGE), **values}
        fields = " ".join(f"-F {key}={_say(value)}" for key, value in values.items())
        return f"gh api -X PATCH repos/{self.name} {fields}"


def apply(facts: Facts, wanted: list[Difference], state_dir: Path, *, run: Gh = gh) -> list[Difference]:
    """Write the differences, and log and return the ones GitHub really made."""
    body = {d.setting: d.new for d in wanted}
    if body.keys() & {TITLE, MESSAGE}:
        body = {TITLE: facts.settings.get(TITLE), MESSAGE: facts.settings.get(MESSAGE), **body}
    path = log_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as log:  # opened first: a change that cannot be logged is not made
        now = json.loads(run(["api", "-X", "PATCH", f"repos/{facts.name}"], body))
        done = [d for d in wanted if now.get(d.setting) == d.new]
        at = datetime.now(UTC).isoformat(timespec="seconds")
        log.write("".join(json.dumps({"at": at, "repo": facts.name, "setting": d.setting, "old": d.old, "new": d.new,
                                      "reason": d.reason}) + "\n" for d in done))
    return done


def settle(name: str, state_dir: Path, *, run: Gh = gh, act: bool = False) -> Result:
    """Read one repository, judge it, and with ``act`` apply the safe settings."""
    facts = read(name, run)
    out = Result(name, facts.admin, differences(facts), findings(facts), before=facts.settings)
    if act and facts.admin and out.differences:
        try:
            out.changed = apply(facts, out.differences, state_dir, run=run)
        except (Unread, OSError, ValueError) as exc:
            out.error = f"{name}: settings not changed: {exc}"
        else:
            out.findings += [f"GitHub kept {d.setting} at {_say(d.old)}" for d in out.left]
    return out


def no_admin(results: Iterable[Result]) -> str:
    names = [r.name for r in results if not r.admin]
    return (f"No admin rights, so settings were not checked or changed: {', '.join(names)}. "
            f"Someone who has them runs `axi release github-settings --repo {names[0]} --act`.") if names else ""


def text(results: list[Result], errors: list[str], *, act: bool) -> str:
    lines: list[str] = []
    for result in results:
        rows = [f"  set {d}" for d in result.changed]
        rows += [f"  would set {d}" for d in ([] if act else result.left)]
        rows += [f"  for a person: {item}" for item in result.findings]
        if result.changed:
            rows.append(f"  undo: {result.undo()}")
        if rows:
            lines += [result.name, *rows]
        elif result.admin and not result.error:
            lines.append(f"{result.name}: in line")
    lines += [f"not done: {item}" for item in errors]
    if said := no_admin(results):
        lines.append(said)
    if not act and any(r.admin and r.differences for r in results):
        lines.append("Nothing was changed. Add --act to apply the lines that say `would set`.")
    return "\n".join(lines)


def align(names: Sequence[str], state_dir: Path, *, run: Gh = gh, act: bool = False,
          keep: Iterable[str] = ()) -> dict[str, Any]:
    """Settle each repository. ``keep``: read these, never write to them."""
    hands_off = {name.lower() for name in keep}

    def one(name: str) -> Result:
        try:
            return settle(name, state_dir, run=run, act=act and name.lower() not in hands_off)
        except Exception as exc:  # noqa: BLE001 - one repository that cannot be read must not stop the rest
            return Result(name, error=f"{name}: {type(exc).__name__}: {exc}")

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(one, names))
    errors = [r.error for r in results if r.error]
    said = text([r for r in results if not r.error or r.differences], errors, act=act)
    skipped = [r.name for r in results if act and r.name.lower() in hands_off and r.left]
    if skipped:
        said += f"\nLeft alone by this node's propose_skip: {', '.join(skipped)}"
    return {
        "text": said, "errors": errors, "act": act,
        "repos": {r.name: {
            "admin": r.admin, "findings": r.findings,
            "changed": [vars(d) for d in r.changed], "differences": [vars(d) for d in r.left],
        } for r in results if not r.error or r.differences},
    }
