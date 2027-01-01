"""A draft that conflicts with the default branch is refreshed, or named once on its card (#2939).

Mechanical means a clean merge (update-branch API), or conflicts only in ``CHANGELOG.md`` (both
sides kept) and ``[queue] generated_paths`` (the default branch's copy). Anything else needs a
person: the card says since when, and which files. Nothing is force-pushed or marked ready.
The card is the RIVET check on the head, and its time is how a head is tried at most once in
six hours.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import urllib.parse
from collections.abc import Mapping
from datetime import datetime, timedelta
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath

PREFIX = "Draft: "
EVERY = timedelta(hours=6)
_BOT = ("-c", "user.name=RIVET", "-c", "user.email=rivet@users.noreply.github.com",
        "-c", "commit.gpgsign=false", "-c", "credential.helper=",
        "-c", "credential.helper=!gh auth git-credential")


def push_args(ref: str, default: str) -> list[str]:
    """A plain push to the pull request's own branch. A moved branch refuses it."""
    if not ref or ref == default or ref.startswith(("-", "+")) or ":" in ref:
        raise ValueError(f"refusing to push to {ref!r}")
    return ["push", "--quiet", "origin", f"HEAD:refs/heads/{ref}"]


def _git(cwd: Path, *args: str, ok: tuple[int, ...] = (0,)) -> bytes:
    done = subprocess.run(["git", *_BOT, *args], cwd=cwd, capture_output=True, timeout=300, check=False)
    if done.returncode not in ok:
        raise RuntimeError(f"git {args[0]} failed: {done.stderr.decode(errors='replace').strip()[:200]}")
    return done.stdout


def _resolve(root: Path, scratch: Path, path: str, generated: tuple[str, ...]) -> bool:
    """Stage a mechanical resolution of one conflicted path. False: it needs a person."""
    union = PurePosixPath(path).name.lower() == "changelog.md"
    if not union and not any(fnmatch(path, pattern) for pattern in generated):
        return False
    stages: dict[str, tuple[str, str]] = {}
    for entry in _git(root, "ls-files", "-u", "-z", "--", path).decode().split("\0"):
        if entry:
            mode, sha, stage = entry.split("\t")[0].split()
            stages[stage] = (mode, sha)
    # A side that deleted it, or anything but a regular file, is a judgement.
    if not {"2", "3"} <= set(stages) or any(mode not in {"100644", "100755"} for mode, _ in stages.values()):
        return False
    mode, sha = stages["3"]
    if union:
        sides = []
        for stage, name in (("2", "ours"), ("1", "base"), ("3", "theirs")):
            side = scratch / name
            side.write_bytes(_git(root, "cat-file", "blob", stages[stage][1]) if stage in stages else b"")
            sides.append(str(side))
        _git(root, "merge-file", "--union", *sides)
        mode, sha = stages["2"][0], _git(root, "hash-object", "-w", "--no-filters", sides[0]).decode().strip()
    _git(root, "update-index", "--add", "--cacheinfo", f"{mode},{sha},{path}")
    return True


def _merge(queue, row: Mapping, scratch: Path) -> str:
    """Merge the default branch into the draft and say what was done, for the card."""
    number, sha, ref = int(row["number"]), str(row["headRefOid"]), str(row.get("headRefName") or "")
    main = f"origin/{queue.default}"
    root = scratch / "repo"
    url = queue.clone_url or f"https://github.com/{queue.repo}.git"
    _git(scratch, "clone", "--quiet", "--no-checkout", "--filter=blob:none", url, str(root))
    _git(root, "checkout", "--quiet", "--detach", sha)
    base = _git(root, "merge-base", sha, main).decode().strip()
    _git(root, "merge", "--no-commit", "--no-ff", main, ok=(0, 1))
    conflicted = [p for p in _git(root, "diff", "--name-only", "-z", "--diff-filter=U").decode().split("\0") if p]
    if not conflicted:
        if not queue._update_branch(number, sha):
            return "could not refresh it: the update-branch call was refused"
        return f"merged {queue.default} into it cleanly; it stays a draft"
    needs = [p for p in conflicted if not _resolve(root, scratch, p, queue.cfg.generated_paths)]
    if needs:
        dates = _git(root, "log", "--reverse", "--format=%cI", f"{base}..{main}", "--", *needs).decode().split()
        since = dates[0][:10] if dates else queue.now.date().isoformat()
        more = f" and {len(needs) - 8} more" if len(needs) > 8 else ""
        return f"conflicts with {queue.default} since {since}: {', '.join(needs[:8])}{more}"
    names = ", ".join(conflicted)
    _git(root, "commit", "--quiet", "--signoff", "-m",
         f"Merge {queue.default} into {ref}: resolve {names}\n\nRIVET, #{number}.")
    _git(root, *push_args(ref, queue.default))
    queue.drafted[number] = _git(root, "rev-parse", "HEAD").decode().strip()
    return f"merged {queue.default} into it and resolved {names}; it stays a draft"


def _tried_lately(queue, sha: str) -> bool:
    """Whether this head was tried within six hours. Unreadable counts as yes."""
    name = urllib.parse.quote(queue.check_name)
    seen = queue._json(
        ["api", f"repos/{queue.repo}/commits/{sha}/check-runs?check_name={name}&filter=all&per_page=100",
         "--jq", "[.check_runs[] | {summary: .output.summary, at: .completed_at}]"])
    if not isinstance(seen, list):
        return True
    for item in seen:
        if str(item.get("summary") or "").startswith(PREFIX) and item.get("at"):
            at = datetime.fromisoformat(str(item["at"]).replace("Z", "+00:00"))
            if queue.now - at < EVERY:
                return True
    return False


def _card(queue, number: int, sha: str, text: str) -> None:
    payload = {
        "name": queue.check_name, "head_sha": sha, "status": "completed", "conclusion": "neutral",
        "completed_at": queue.now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "output": {"title": "Draft", "summary": PREFIX + text},
    }
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as handle:
        json.dump(payload, handle)
    good, out = queue._gh(["api", "-X", "POST", f"repos/{queue.repo}/check-runs", "--input", handle.name])
    if not good:
        print(f"#{number}: could not post the RIVET check: {out.strip()[:160]}")


def refresh(queue, updates: list[int], labels_of) -> None:
    """Run after the ready pull requests, on what is left of this pass's branch updates."""
    if not (queue.writes and "update_branch" in queue.allowed) or queue.budget.state != "ok":
        return
    holds = {label.lower() for label in (*queue.cfg.hold_labels, *queue.foreign_labels)}
    for number, row in sorted(queue.rows.items()):
        if len(updates) >= queue.cfg.update_per_pass:
            return
        if not row.get("isDraft") or str(row.get("mergeable") or "").upper() != "CONFLICTING":
            continue
        if str(row.get("baseRefName") or "") != queue.default or number in queue.held_for_owner:
            continue
        sha = str(row.get("headRefOid") or "")
        if not sha or holds & {label.lower() for label in labels_of(row.get("labels"))} or _tried_lately(queue, sha):
            continue
        if row.get("isCrossRepository"):
            text = f"conflicts with {queue.default}; it comes from a fork, so its author merges {queue.default}"
        else:
            try:
                with tempfile.TemporaryDirectory(prefix="rivet-draft-") as tmp:
                    text = _merge(queue, row, Path(tmp))
            except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
                print(f"#{number}: draft refresh failed: {exc}")
                text = f"conflicts with {queue.default} and RIVET could not refresh it; the run log says why"
            if "stays a draft" in text:
                updates.append(number)
        print(f"#{number}: {PREFIX}{text}")
        queue.draft_notes[number] = text
        _card(queue, number, queue.drafted.get(number, sha), text)
