"""Refuse to land a migration that collides with main or another open pull request (#2936).

A chain is one folder of revision scripts: ``migrations/versions`` or ``alembic/versions``,
or the folders ``[queue] migration_dirs`` names. Scripts are read as text and parsed by
``axiom.infra.extension_migrations.read_graph``: nothing from a pull request is imported or run.

Nothing is stored. Each pass judges again, so a hold ends as soon as the pull request is
renumbered or the one ahead of it closes. "Ahead" is a lower-numbered pull request into the
default branch that could land now: ready, unheld, not failing, not waiting on a person, and
passing this check itself. One that is stuck must not stop the whole chain; whichever lands
second is then checked against main.
"""

from __future__ import annotations

import re
import tempfile
from collections.abc import Mapping
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath

_ADDS = {"added", "renamed", "copied"}
_TREE = (
    "query($o:String!,$r:String!,$e:String!){repository(owner:$o,name:$r){object(expression:$e)"
    "{... on Tree{entries{name object{... on Blob{text isTruncated}}}}}}}"
)
_NUMBERED = re.compile(r"^([A-Za-z]*[_-]?)(\d+)((?:[_-][A-Za-z_-]+)?)$")
Script = tuple[str, tuple[str, ...]]  # revision, down revisions


class Unread(Exception):
    """Something needed could not be read. Never the same as "no collision"."""


def _script_name(name: str) -> bool:
    return name.endswith(".py") and not name.startswith("_")


def chain_of(path: str, configured: tuple[str, ...]) -> str:
    """The chain folder a path belongs to, or empty."""
    item = PurePosixPath(path)
    if not _script_name(item.name):
        return ""
    folder = str(item.parent)
    if configured:
        return folder if any(fnmatch(folder, wanted.strip("/")) for wanted in configured) else ""
    parts = item.parent.parts
    return folder if parts[-1:] == ("versions",) and parts[-2:-1] in (("migrations",), ("alembic",)) else ""


def parse(name: str, text: str) -> Script:
    from axiom.infra.extension_migrations import read_graph

    with tempfile.TemporaryDirectory(prefix="rivet-rev-") as tmp:
        folder = Path(tmp) / "versions"
        folder.mkdir()
        (folder / PurePosixPath(name).name).write_text(text, encoding="utf-8")
        try:
            ((revision, down),) = read_graph(Path(tmp)).items()
        except Exception as exc:  # noqa: BLE001 - a syntax error is as unreadable as a computed id
            raise Unread(f"{name} has no literal revision and down_revision") from exc
    return revision, down


def _heads(scripts: Mapping[str, Script]) -> list[str]:
    parents = {down for _, downs in scripts.values() for down in downs}
    return sorted(revision for revision, _ in scripts.values() if revision not in parents)


def _next_id(revision: str, taken: set[str]) -> str:
    found = _NUMBERED.match(revision)
    if not found:
        return ""
    prefix, digits, suffix = found.groups()
    number = int(digits)
    for other in taken:
        match = _NUMBERED.match(other)
        if match and match.group(1) == prefix:
            number = max(number, int(match.group(2)))
    return f"{prefix}{number + 1:0{len(digits)}d}{suffix}"


class Migrations:
    """The check for one landing pass. ``queue`` is the ``rivet_queue.Queue`` it reads through."""

    def __init__(self, queue, files: Mapping[int, tuple[str, ...]] | None) -> None:
        self.q = queue
        #: File paths the lander already read. None turns the check off.
        self.known = None if files is None else {n: tuple(f) for n, f in files.items() if f}
        self._listing: dict[int, dict] | None = None
        self._changes: dict[int, dict] = {}
        self._trees: dict[tuple[str, str], dict[str, str]] = {}
        self._verdicts: dict[int, str] = {}

    # ---- reads

    def _open(self) -> dict[int, dict]:
        """Every open pull request with its files: one list call, made only when needed."""
        if self._listing is None:
            raw = self.q._json(
                ["pr", "list", "--repo", self.q.repo, "--state", "open", "--limit", "100",
                 "--json", "number,isDraft,labels,baseRefName,headRefOid,files"]
            )
            if not isinstance(raw, list):
                raise Unread("the open pull requests could not be listed")
            self._listing = {int(row["number"]): row for row in raw if isinstance(row, dict) and row.get("number")}
        return self._listing

    def _others(self) -> dict[int, dict]:
        # A report on one pull request read only that one.
        return self._open() if self.q.focused else self.q.rows

    def _paths(self, number: int) -> tuple[str, ...] | None:
        """The changed paths, or None when only the full file list can say."""
        found = self.known.get(number)
        if found is None:
            listed = self._open().get(number, {}).get("files")
            found = tuple(str(f.get("path")) for f in listed if isinstance(f, Mapping)) if listed else None
        return found if found is not None and len(found) < 100 else None

    def _changed(self, number: int) -> dict[str, tuple[set[str], set[str]]]:
        """``{chain: (scripts added, scripts taken away)}``. Empty: no migration touched."""
        if number in self._changes:
            return self._changes[number]
        dirs = self.q.cfg.migration_dirs
        paths = self._paths(number)
        found: dict[str, tuple[set[str], set[str]]] = {}
        if paths is None or any(chain_of(path, dirs) for path in paths):
            good, out = self.q._gh(
                ["api", f"repos/{self.q.repo}/pulls/{number}/files?per_page=100", "--paginate", "--jq",
                 '.[] | [.status, .filename, .previous_filename // ""] | @tsv']
            )
            if not good:
                raise Unread(f"the files of #{number} could not be listed")
            for line in out.splitlines():
                status, path, previous = (line.split("\t") + ["", ""])[:3]
                for where, gone in ((previous, True), (path, status == "removed"), (path, False)):
                    chain = chain_of(where, dirs) if where else ""
                    if not chain or (not gone and status not in _ADDS):
                        continue
                    found.setdefault(chain, (set(), set()))[int(gone)].add(PurePosixPath(where).name)
        self._changes[number] = found
        return found

    def _tree(self, sha: str, chain: str, *, required: bool) -> dict[str, str]:
        """``{script: text}`` of one folder at one commit, in one call."""
        if (sha, chain) not in self._trees:
            if not sha:
                raise Unread(f"{self.q.default} could not be read")
            owner, _, name = self.q.repo.partition("/")
            raw = self.q._json(
                ["api", "graphql", "-f", f"query={_TREE}", "-f", f"o={owner}", "-f", f"r={name}",
                 "-f", f"e={sha}:{chain}"]
            )
            try:
                repository = raw["data"]["repository"]
                folder = repository["object"]
                files = {}
                for entry in (folder or {}).get("entries", []):
                    if _script_name(entry["name"]):
                        if entry["object"]["isTruncated"] or entry["object"]["text"] is None:
                            raise Unread(f"{chain}/{entry['name']} could not be read in full")
                        files[entry["name"]] = entry["object"]["text"]
            except (KeyError, TypeError) as exc:
                raise Unread(f"{chain} at {sha[:7]} could not be read") from exc
            if folder is None and required:
                raise Unread(f"{chain} at {sha[:7]} could not be read")
            self._trees[(sha, chain)] = files
        return self._trees[(sha, chain)]

    def _added(self, number: int, chain: str, names: set[str]) -> dict[str, Script]:
        row = self._others().get(number) or self.q.rows.get(number) or {}
        tree = self._tree(str(row.get("headRefOid") or ""), chain, required=True)
        missing = sorted(names - set(tree))
        if missing:
            raise Unread(f"{chain}/{missing[0]} is not at the head of #{number}")
        return {name: parse(name, tree[name]) for name in sorted(names)}

    def _landed_by(self, path: str) -> str:
        """Who put a file on main, for the message only: empty when it cannot be read."""
        good, out = self.q._gh(
            ["api", f"repos/{self.q.repo}/commits?sha={self.q.default}&path={path}&per_page=1",
             "--jq", ".[0].sha"])
        if not good or not out.strip():
            return ""
        good, out = self.q._gh(["api", f"repos/{self.q.repo}/commits/{out.strip()}/pulls", "--jq", ".[0].number"])
        return f" (landed by #{out.strip()})" if good and out.strip().isdigit() else ""

    # ---- judgement

    def _ahead(self, number: int, chain: str) -> list[tuple[int, dict[str, Script]]]:
        found = []
        for other, row in sorted(self._others().items()):
            if other >= number or str(row.get("baseRefName") or "") != self.q.default:
                continue
            queued = self.q.reasons.get(other)
            if self.q.held_by_label(row) or (queued is not None and queued.kind == "held"):
                continue
            names = self._changed(other).get(chain, (set(), set()))[0]
            # Asked last: it may read an approval, and only a clash in this chain needs it.
            if names and not self._judge(other) and not self.q.waits_for_person(other):
                found.append((other, self._added(other, chain, names)))
        return found

    def _judge(self, number: int) -> str:
        """Why it collides, or empty. Raises ``Unread``."""
        if number not in self._verdicts:
            reason = ""
            for chain, (names, gone) in sorted(self._changed(number).items()):
                if names:
                    reason = self._chain(number, chain, names, gone)
                if reason:
                    break
            self._verdicts[number] = reason
        return self._verdicts[number]

    def _chain(self, number: int, chain: str, names: set[str], gone: set[str]) -> str:
        tree = self._tree(self.q.main.sha, chain, required=False)
        main = {name: parse(name, text) for name, text in tree.items() if name not in gone}
        mine = self._added(number, chain, names)
        ahead = self._ahead(number, chain)
        on_main = {revision: name for name, (revision, _) in main.items()}
        claimed = {revision: other for other, scripts in ahead for revision, _ in scripts.values()}
        taken = {*on_main, *claimed, *(revision for revision, _ in mine.values())}
        heads = _heads(main)
        if ahead:  # it lands on top of the last one ahead
            heads = _heads(ahead[-1][1]) or heads
        head = heads[-1] if heads else ""

        def rename(name: str, revision: str, when: str = "") -> str:
            new = _next_id(revision, taken)
            parent = f'down_revision = "{head}"' if head else "down_revision = None"
            if not new:
                return f"give {name} a new revision id and set {parent}{when}"
            target = name.replace(revision, new, 1) if name.startswith(revision) else name
            moved = f"rename {name} to {target}, set " if target != name else f"in {name} set "
            return f'{moved}revision = "{new}" and {parent}{when}'

        seen: dict[str, str] = {}
        for name, (revision, _) in mine.items():
            if revision in seen:
                return f"{seen[revision]} and {name} in {chain} both use revision {revision}"
            seen[revision] = name
        for name, (revision, _) in mine.items():
            if revision in on_main:
                by = self._landed_by(f"{chain}/{on_main[revision]}")
                return (f"migration {revision} in {chain} is already on {self.q.default}{by}: "
                        f"{rename(name, revision)}")
            if revision in claimed:
                other = claimed[revision]
                return (f"migration {revision} in {chain} is also added by #{other}, which lands first: "
                        f"{rename(name, revision, f' once #{other} lands')}")
        if ahead:
            other = ahead[-1][0]
            return (f"#{other} adds a migration to {chain} and lands first: set down_revision = "
                    f'"{head}" in {", ".join(sorted(mine))} once #{other} lands')
        followed: set[tuple[str, ...]] = set()
        for name, (_, downs) in mine.items():
            if downs in followed:
                return f"two of its migrations in {chain} follow the same parent; chain one after the other"
            followed.add(downs)
            if set(downs) & set(seen):
                continue  # chained on another script of this pull request
            fix = f'set down_revision = "{head}" in {name}'
            if not downs and main:
                return f"{name} in {chain} names no parent: {fix}"
            for down in downs:
                if down not in on_main:
                    return f"{name} in {chain} follows {down}, which is not on {self.q.default}: {fix}"
                if down not in _heads(main):
                    after = sorted(n for n, (_, d) in main.items() if down in d)[0]
                    by = self._landed_by(f"{chain}/{after}")
                    return f"the head of {chain} moved: {after}{by} already follows {down}; {fix}"
        return ""

    def why(self, number: int) -> tuple[str, str]:
        """``(kind, reason)`` for the queue; both empty when it may land."""
        if self.known is None:
            return "", ""
        try:
            reason = self._judge(number)
        except Unread as exc:
            return "queued", f"its migrations could not be checked ({exc}); RIVET looks again in the next pass"
        return ("held", reason) if reason else ("", "")

    def after_a_landing(self, number: int) -> str:
        """What landed in this pass is not in the trees read for it: the same chain waits."""
        if self.known is None or not self.q.landed_numbers:
            return ""
        try:
            mine = set(self._changed(number))
            for other in self.q.landed_numbers if mine else ():
                if mine & set(self._changed(other)):
                    return f"#{other} just landed a migration in the same chain; it is checked again next pass"
        except Unread as exc:
            return f"its migrations could not be checked ({exc}); RIVET looks again in the next pass"
        return ""
