"""What RIVET remembers about failures, kept in Axiom memory.

Every entry is a signed fragment written through ``CompositionService``: a diagnosis when RIVET
makes one, and an outcome when it learns whether that diagnosis, or the repair that followed,
was right. Entries are never edited, so an outcome points at the diagnosis it is about.

On a node the records are in Postgres, like all of Axiom memory. On a hosted runner the storage
plug-ins of ``rivet_store`` keep them in the repository itself.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import rivet_failures

AGENT = "rivet"
DIAGNOSIS, OUTCOME = "ci_diagnosis", "ci_outcome"
CONFIRMED, WRONG, UNCLEAR = "confirmed", "wrong", "unclear"
#: Confirmed this often, and never wrong, a cause is reused without asking a model.
SURE_AFTER = 2
#: One repeat failure in this many is diagnosed without the memory, to compare the two.
CONTROL_ONE_IN = 4
_EXCERPT = 600
_WINDOW = 40

_VARIES = re.compile(
    r"\x1b\[[0-9;]*m|\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?Z?|0x[0-9a-f]+|\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b"
    r"|(?<![\w.])/(?:home|tmp|Users|private|opt)/[^\s:'\"]*/", re.I)
_TELLING = re.compile(r"^E  |\b(?:FAILED|ERROR|FATAL|error|Error|Exception|failed|missing|out of date|NEW)\b|^npm error|✗|×")
_IDLE = re.compile(r"not found for input keys|cache is not found|Ignored the following versions|\[notice\]|"
                   r"A complete log of this run|0 (?:failed|errors)|Process completed with exit code")


def _calm(line: str) -> str:
    return " ".join(re.sub(r"\d+", "#", _VARIES.sub("", line)).split())


def around_the_failure(log: str) -> list[str]:
    """The lines before the first step that failed. A log's own end is only the clean-up."""
    lines = [line for raw, line in zip(log.splitlines(), rivet_failures._lines(log), strict=True)
             if "\x1b[36;1m" not in raw]  # the step's script, printed before it runs
    at = next((i for i, line in enumerate(lines) if line.startswith("##[error]")), len(lines))
    return lines[max(0, at - _WINDOW): at + 1]


def telling_lines(log: str, limit: int = 12) -> list[str]:
    """What failed, without the times, counts, hashes and temporary paths that vary."""
    tests = [f"failing test: {t}" for t in rivet_failures.read_log(log).tests[:limit]]
    # A lint hook names itself far above the changes it prints.
    errors = [line for line in rivet_failures._lines(log) if line.startswith("E  ") or line.endswith("...Failed")][:4]
    near = [line for line in around_the_failure(log) if _TELLING.search(line) and not _IDLE.search(line)]
    return list(dict.fromkeys(_calm(line)[:240] for line in [*tests, *errors, *near]))[:limit]


def signature(logs: Mapping[str, str]) -> str:
    """The same failure has the same signature on another commit or another day.

    Empty when a log does not say what failed: two silent failures have nothing in common."""
    parts = []
    for check, log in sorted(logs.items()):
        words = rivet_failures.last_words(log)
        error = next((_calm(line) for line in rivet_failures._lines(log) if line.startswith("E  ")), "")
        if not words:
            return ""
        parts += [check, *(_calm(word) for word in words), error]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16] if parts else ""


def signing_seed(secret: str) -> bytes:
    """32 bytes for the memory's key. One way: the App's key cannot be read back from it."""
    return hmac.new(secret.encode(), b"axiom rivet memory v1", hashlib.sha256).digest()


def _seed_step() -> None:
    """The step before the repair job: hands on the seed, so the App's key never reaches a
    process that also runs a pull request's own tests."""
    seed = signing_seed(os.environ["APP_PRIVATE_KEY"]).hex()
    print(f"::add-mask::{seed}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"seed={seed}\n")


@dataclass
class Episode:
    """One diagnosis and what became of it."""

    id: str
    content: dict
    outcome: dict = field(default_factory=dict)

    @property
    def result(self) -> str:
        return str(self.outcome.get("result") or "")

    def line(self) -> str:
        c = self.content
        text = f"{c['event_time'][:10]} #{c['pr']}: judged {c['cause'].replace('_', ' ')}: {c['why']}"
        if self.result:
            text += f" That was {self.result}. {self.outcome.get('note', '')}".rstrip()
        return text[:500]


class RivetMemory:
    """One repository's memory. ``call`` is the GitHub git API; without it nothing outlives the run."""

    def __init__(self, root: Path, repo: str, owner: str, *, seed: bytes = b"",
                 call: Callable[[str, str, dict | None], dict | None] | None = None, node: bool = False) -> None:
        from rivet_store import WordStore

        from axiom.memory.recall import RecallIndex

        self.repo, self.owner, self.principal = repo, owner, f"rivet@{repo}"
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._flush: Callable[[], None] = lambda: None
        self.axiom = self._on_a_node() if node else None
        self.where = "postgres"
        if self.axiom is None:
            self.axiom, self.where = self._on_a_runner(seed, call), "the repository" if seed and call else "this run only"
        self.axiom.recall_index = RecallIndex(store=WordStore(), embedder=None)
        self.axiom.recall_index.rebuild(self.axiom, principal=self.principal)

    def _on_a_node(self):
        """Postgres, or None when this node has none to offer now: then as on a runner."""
        from axiom.memory.bootstrap import build_memory_stack

        try:
            name = f"rivet-{hashlib.sha256(self.repo.encode()).hexdigest()[:12]}"
            axiom = build_memory_stack(name, data_root=self.root).composition
            axiom.artifact_registry.list(kind="fragment")
            return axiom
        except Exception as exc:  # noqa: BLE001 - a node without its database still repairs
            print(f"::warning::RIVET's memory is not in this node's Postgres ({type(exc).__name__})")
            return None

    def _on_a_runner(self, seed: bytes, call):
        from rivet_store import RefBackend

        from axiom.artifacts.registry import ArtifactRegistry
        from axiom.memory.access import AccessGraphs
        from axiom.memory.attest import AuditLog
        from axiom.memory.composition import CompositionService
        from axiom.memory.policy import PolicyCoord
        from axiom.memory.trust import TrustGraph
        from axiom.vega.identity.keypair import Keypair, generate_keypair

        key = Keypair.from_private_bytes(seed) if seed else generate_keypair()
        backend = RefBackend(self.repo, call, key) if seed and call else None
        if backend is not None:
            self._flush = backend.flush
        return CompositionService(
            artifact_registry=ArtifactRegistry(backend=backend),
            audit_log=AuditLog(self.root / "audit.jsonl", signing_keypair=key),
            signing_keypair=key,
            policy_coord=PolicyCoord(global_policy={"write": "private", "read": "allow"}),
            access_graphs=AccessGraphs(),
            trust_graph=TrustGraph(),
        )

    def save(self) -> None:
        """Never stops a run: what could not be saved now is saved after the next pull request."""
        try:
            self._flush()
        except Exception as exc:  # noqa: BLE001
            print(f"::warning::RIVET's memory could not be saved: {exc}")

    # -- writing -----------------------------------------------------------
    def _write(self, content: dict) -> str:
        from axiom.infra.secret_scan import scan_text

        if scan_text(json.dumps(content), location="rivet-memory"):
            content = {**content, "excerpt": "", "note": "", "why": "left out: it looked like a credential"}
            content["summary"] = f"{content['event_type']} {content['signature']}"
        return self.axiom.write(
            content={"event_time": datetime.now(UTC).isoformat(), **content},
            cognitive_type="episodic",
            principal_id=self.principal,
            agents={AGENT},
            resources={f"github:{self.repo}"},
            accountable_human_id=self.owner,
        ).id

    def remember(self, *, sign: str, pr: int, sha: str, checks: tuple[str, ...], cause: str, fixable: bool,
                 why: str, source: str, excerpt: str = "", action: str = "", control: bool = False) -> str:
        return self._write({
            "event_type": DIAGNOSIS, "signature": sign, "pr": pr, "sha": sha, "checks": sorted(set(checks)),
            "cause": cause, "fixable": fixable, "why": why[:300], "source": source, "action": action,
            "control": control, "repeat": bool(self.same(sign)), "excerpt": excerpt[:_EXCERPT],
            "summary": f"{cause}: {why[:200]} | {excerpt[:_EXCERPT]}",
        })

    def settle(self, episode: Episode, result: str, note: str = "") -> None:
        content = {"event_type": OUTCOME, "about": episode.id, "signature": episode.content["signature"],
                   "result": result, "note": note[:300], "summary": f"{result}: {note[:200]}"}
        self._write(content)
        episode.outcome = content

    # -- reading -----------------------------------------------------------
    def episodes(self) -> list[Episode]:
        """Oldest first."""
        ids = [a.name for a in self.axiom.artifact_registry.list(kind="fragment")]
        rows = self.axiom.read(ids, user=self.principal, agent=AGENT)
        found = {f.id: Episode(f.id, f.content) for f in rows if f.content.get("event_type") == DIAGNOSIS}
        for f in rows:
            if f.content.get("event_type") == OUTCOME and f.content.get("about") in found:
                found[f.content["about"]].outcome = f.content
        return sorted(found.values(), key=lambda e: e.content["event_time"])

    def same(self, sign: str) -> list[Episode]:
        return [e for e in self.episodes() if sign and e.content["signature"] == sign]

    def like(self, text: str, limit: int = 3) -> list[Episode]:
        """Past failures that read like this one, through Axiom memory's recall."""
        if not text.strip():
            return []
        hits = self.axiom.recall(text[:2000], user=self.principal, agent=AGENT, k=limit * 3)
        by_id = {e.id: e for e in self.episodes()}
        found = dict.fromkeys(f.content.get("about") or f.id for f in hits.fragments)
        return [by_id[i] for i in found if i in by_id][:limit]

    def settled(self, sign: str) -> Episode | None:
        """The cause this failure has always had, confirmed at least ``SURE_AFTER`` times."""
        known = [e for e in self.same(sign) if e.result in {CONFIRMED, WRONG}]
        right = [e for e in known if e.result == CONFIRMED]
        if len(right) < SURE_AFTER or len(right) != len(known) or len({e.content["cause"] for e in right}) != 1:
            return None
        return right[-1]

    @staticmethod
    def is_control(sign: str, sha: str) -> bool:
        """Chosen by the commit, so nobody picks which failures the memory is tried on."""
        return int(hashlib.sha256(f"{sign}{sha}".encode()).hexdigest(), 16) % CONTROL_ONE_IN == 0


# -- is it learning? ---------------------------------------------------------
def _rate(episodes: list[Episode]) -> str:
    known = [e for e in episodes if e.result in {CONFIRMED, WRONG}]
    right = sum(e.result == CONFIRMED for e in known)
    return f"{right} of {len(known)} right" + (f" ({right / len(known):.0%})" if known else "")


def scorecard(episodes: list[Episode]) -> list[str]:
    """Whether the memory helps, from what became of each diagnosis. Counts are always shown,
    because a percentage of four says nothing."""
    repeats = [e for e in episodes if e.content.get("repeat")]
    repaired = [e for e in episodes if e.content["action"] == "repaired"]
    half = len(episodes) // 2
    with_, without = ([e for e in repeats if bool(e.content.get("control")) is c] for c in (False, True))
    lines = [
        "| Is RIVET learning? | |", "|---|---|",
        f"| Failures diagnosed | {len(episodes)}, of them {len(repeats)} seen before |",
        f"| Answered from memory, no model asked | {sum(e.content['source'] == 'memory' for e in episodes)} |",
        f"| Diagnoses, earlier half | {_rate(episodes[:half])} |",
        f"| Diagnoses, later half | {_rate(episodes[half:])} |",
        f"| Repeat failures, with memory | {_rate(with_)} |",
        f"| Repeat failures, without it (control) | {_rate(without)} |",
        f"| Repairs | {_rate(repaired)} |",
    ]
    settled = sum(e.result in {CONFIRMED, WRONG} for e in without)
    if settled < 10:
        lines.append(f"\nToo early to say: the control group has {settled} settled results, and 10 is the least that means anything.")
    return lines


if __name__ == "__main__":
    _seed_step()
