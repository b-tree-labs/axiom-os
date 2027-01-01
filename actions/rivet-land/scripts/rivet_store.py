"""Axiom memory's storage, in the repository itself.

Axiom memory takes its storage as plug-ins. On a node those are Postgres (ADR-174). A hosted
runner has no database, so there two others are plugged in, and nothing else changes: the same
``CompositionService`` signs, checks and recalls.

``RefBackend`` is an ``ArtifactBackend``. It keeps the records in one file under a ref that is
not a branch, so writing it starts no workflow. The file is signed with a key derived from the
App's private key; one another key signed is set aside under its own ref and never read.
``WordStore`` is the recall store: words in common, rare words first. A runner has no embedding
model, so recall runs as Axiom memory's own text-only mode.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import re
from collections import Counter
from collections.abc import Callable
from types import SimpleNamespace

from axiom.artifacts.registry import Artifact, InMemoryBackend

REF = "rivet/memory"
_FILE, _SIGNATURE = "memory.jsonl", "memory.sig"


class RefBackend(InMemoryBackend):
    """``call(method, path, body)`` returns JSON, or None for not found, and raises otherwise."""

    def __init__(self, repo: str, call: Callable[[str, str, dict | None], dict | None], key) -> None:
        super().__init__()
        self._call, self._key, self._base = call, key, f"repos/{repo}/git"
        self._at, self._dirty = "", False
        #: Why the file is not used in this run. It is then never written either: what could not
        #: be read must not be replaced by the little this run knows.
        self.unread = ""
        try:
            self._read_in()
        except Exception as exc:  # noqa: BLE001 - RIVET works without its memory for a run
            self.unread = f"{type(exc).__name__}: {exc}"[:200]
            print(f"::warning::RIVET's memory could not be read, so this run goes without it ({self.unread})")

    # -- ArtifactBackend ------------------------------------------------------
    def put(self, artifact: Artifact) -> None:
        super().put(artifact)
        self._dirty = True

    def mark_deleted(self, artifact_id: str, reason: str | None) -> None:
        super().mark_deleted(artifact_id, reason)
        self._dirty = True

    # -- the ref ----------------------------------------------------------------
    def _api(self, method: str, path: str, body: dict | None = None) -> dict | None:
        return self._call(method, f"{self._base}/{path}", body)

    def _head(self) -> str:
        return str((((self._api("GET", f"ref/{REF}") or {}).get("object")) or {}).get("sha") or "")

    def _read_in(self) -> None:
        self._at = self._head()
        if not self._at:
            return
        tree = self._api("GET", f"commits/{self._at}")["tree"]["sha"]
        blobs = {row["path"]: row["sha"] for row in self._api("GET", f"trees/{tree}")["tree"]}
        got = {name: base64.b64decode(self._api("GET", f"blobs/{blobs[name]}")["content"])
               for name in (_FILE, _SIGNATURE) if name in blobs}
        if len(got) != 2 or not self._ours(got[_FILE], got[_SIGNATURE]):
            aside = f"refs/{REF}-set-aside-{self._at[:12]}"
            if self._api("GET", f"ref/{aside.removeprefix('refs/')}") is None:
                self._api("POST", "refs", {"ref": aside, "sha": self._at})
            print(f"::warning::RIVET's memory was not signed by its key; kept at {aside} and not used")
            return
        known = {f.name for f in dataclasses.fields(Artifact)}
        for line in got[_FILE].decode().splitlines():
            row = {k: v for k, v in json.loads(line).items() if k in known}  # a newer RIVET may add some
            row["signature"] = bytes.fromhex(row["signature"]) if row["signature"] else None
            theirs, ours = Artifact(**row), self._store.get(row["id"])
            if ours is None or (theirs.deleted and not ours.deleted):
                self._store[theirs.id] = theirs

    def _ours(self, data: bytes, signature: bytes) -> bool:
        from axiom.vega.identity.keypair import verify

        return bool(verify(self._key.public_bytes, data, signature))

    def flush(self) -> None:
        """Write the file. Records another run saved meanwhile are taken in first."""
        if not self._dirty or self.unread:
            return
        now = self._head()
        if now and now != self._at:
            self._read_in()
        rows = []
        for a in sorted(self._store.values(), key=lambda a: (a.created_at, a.id)):
            row = {f.name: getattr(a, f.name) for f in dataclasses.fields(a)}
            row["signature"] = a.signature.hex() if a.signature else None
            rows.append(json.dumps(row, sort_keys=True))
        data = "\n".join(rows).encode()
        entries = []
        for name, content in ((_FILE, data), (_SIGNATURE, self._key.sign(data))):
            blob = self._api("POST", "blobs", {"content": base64.b64encode(content).decode(), "encoding": "base64"})
            entries.append({"path": name, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        tree = self._api("POST", "trees", {"tree": entries})["sha"]
        # No parent: the file holds everything, and old copies are not worth keeping.
        commit = self._api("POST", "commits", {"message": "RIVET memory", "tree": tree, "parents": []})["sha"]
        if now:
            self._api("PATCH", f"refs/{REF}", {"sha": commit, "force": True})
        else:
            self._api("POST", "refs", {"ref": f"refs/{REF}", "sha": commit})
        self._at, self._dirty = commit, False


class WordStore:
    """The four methods ``RecallIndex`` needs of a store."""

    def __init__(self) -> None:
        self._chunks: dict[tuple[str, str], tuple[str, frozenset[str]]] = {}

    @staticmethod
    def _words(text: str) -> frozenset[str]:
        return frozenset(w.lower() for w in re.findall(r"[A-Za-z_]{4,}", text))

    def upsert_chunks(self, chunks, *, corpus: str, **_: object) -> None:
        for chunk in chunks:
            self._chunks[corpus, chunk.source_path] = (chunk.text, self._words(chunk.text))

    def delete_document(self, path: str, *, corpus: str) -> None:
        self._chunks.pop((corpus, path), None)

    def delete_corpus(self, corpus: str) -> None:
        self._chunks = {k: v for k, v in self._chunks.items() if k[0] != corpus}

    def search(self, *, query_text: str, corpora: list[str], limit: int, **_: object) -> list[SimpleNamespace]:
        want = self._words(query_text)
        here = {path: words for (corpus, path), (_text, words) in self._chunks.items() if corpus in corpora}
        common = Counter(word for words in here.values() for word in words)
        scored = [(sum(1 / common[w] for w in want & words), path) for path, words in here.items()
                  if len(want & words) >= min(3, len(want) or 1)]
        return [SimpleNamespace(source_path=path, combined_score=score)
                for score, path in sorted(scored, key=lambda x: (-x[0], x[1]))[:limit]]
