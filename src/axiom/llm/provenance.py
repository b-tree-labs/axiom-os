# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Provenance decides the route: a declared enclave, then labels and session taint (ADR-304 rules 1-2).

What is controlled is decided by where content came from and who determined it, never by its wording.
Every surface that puts content into a model call notes where it came from (:func:`note`,
:func:`note_chunk`): a kind (``chunk``, ``library``, ``feed``, ``attachment``, ``file``, ``history``,
``tool``, ``declaration``), a reference (an id, or a hash of it or of its path; never the content) and
the label its source carries. The gateway asks :func:`decide` at every call, through
``local_only.effective_tier``, so a source that joined the turn after the router ran is still counted.

- **Rule 1.** A node the node-local enclave config declares an enclave routes every call local
  (``axiom.llm.enclave``). Local-only mode, the other declaration, is ``axiom.llm.local_only``.
- **Rule 2.** A call whose turn carries an export-control-labelled source routes local, and the turn's
  session is tainted: every later call in it routes local, for the rest of its life, across restarts.
  Only the site's export-control reviewer may clear it (:meth:`TaintStore.clear`), never the session's
  own person, always with a reason, and only when the clearance can be sealed into the audit chain.

Taint only tightens. A taint file that cannot be read makes every session read tainted.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import threading
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)

CONTROLLED = "export_controlled"
PUBLIC = "public"
UNKNOWN = "unknown"

KINDS = frozenset({"chunk", "library", "feed", "attachment", "file", "history", "tool", "declaration"})

#: The labels that declare export-controlled content (ADR-175 D3).
EC_LABELS = frozenset({"export_controlled", "export-controlled", "ec", "controlled"})
_PUBLIC_CLASSIFICATIONS = frozenset({"", "unclassified", "public"})

MAX_REASON = 500


def ref_of(value: object) -> str:
    """A reference to a source by hash: stable for the same id, and never the id's text."""
    return "sha256:" + hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:32]


def label_of(access_tier: str | None = None, classification: str | None = None) -> str:
    """One label for a source from its stored ``access_tier`` and ``classification``.

    ``export_controlled`` when either declares export control; ``public`` only when the tier is public
    and the classification says nothing more; otherwise the non-public label; ``unknown`` when neither
    says anything.
    """
    tier = (access_tier or "").strip().lower()
    cls = (classification or "").strip().lower()
    if tier in EC_LABELS or cls in EC_LABELS:
        return CONTROLLED
    if tier == PUBLIC and cls in _PUBLIC_CLASSIFICATIONS:
        return PUBLIC
    if not tier and cls in _PUBLIC_CLASSIFICATIONS:
        return UNKNOWN
    if tier and tier != PUBLIC:
        return tier
    return cls


@dataclass(frozen=True)
class Source:
    kind: str
    ref: str
    label: str
    #: Who or what set the label (ADR-20261202-2240): ``rule:<id>``, a person, ``stored`` or ``unrecorded``.
    by: str = ""

    @property
    def controlled(self) -> bool:
        return self.label == CONTROLLED

    def evidence(self) -> dict[str, str]:
        return {"kind": self.kind, "ref": self.ref, "label": self.label, "by": self.by}


@dataclass
class Turn:
    """What one turn's calls carry. A surface opens one per turn with :func:`turn`."""

    session_id: str = ""
    sources: list[Source] = field(default_factory=list)
    #: What met the tripwire part of proof of public (ADR-304 rule 3.4), or None: ``tripwire`` (the
    #: classifier read the person's words and said PUBLIC), ``send_anyway`` (the person's recorded
    #: determination) or ``system`` (a request Axiom composed, carrying no person's words).
    verdict: str | None = None

    def add(self, source: Source) -> None:
        if source not in self.sources:
            self.sources.append(source)


_turn: ContextVar[Turn | None] = ContextVar("axiom_provenance_turn", default=None)


@contextlib.contextmanager
def turn(session_id: str = "") -> Iterator[Turn]:
    """Run a block (one turn) with its own provenance record, bound to ``session_id``.

    A turn opened inside another (a delegated ask) hands its sources to the turn that asked when it ends
    (ADR-20261202-2240 D5): what the delegate read is in the answer the asker receives.
    """
    parent = _turn.get()
    t = Turn(session_id=session_id or "")
    token = _turn.set(t)
    try:
        yield t
    finally:
        _turn.reset(token)
        if parent is not None:
            for source in t.sources:
                parent.add(source)
            controlled = [s for s in t.sources if s.controlled]
            if controlled and parent.session_id:
                taint_store().taint(parent.session_id, controlled)


def current() -> Turn | None:
    return _turn.get()


def note(kind: str, ref: str, label: str, by: str = "") -> Source:
    """Record that the running turn's context carries a source; taint its session when it is controlled.

    Outside any turn the source is recorded for the running context, so a background call that read
    labelled content routes local too.
    """
    if kind not in KINDS:
        raise ValueError(f"unknown source kind {kind!r}; known: {', '.join(sorted(KINDS))}")
    source = Source(kind=kind, ref=str(ref), label=(label or UNKNOWN).strip().lower(), by=by)
    t = _turn.get()
    if t is None:
        t = Turn()
        _turn.set(t)
    t.add(source)
    if source.controlled and t.session_id:
        taint_store().taint(t.session_id, [source])
    return source


#: What may meet the tripwire part of proof of public.
VERDICTS = frozenset({"tripwire", "send_anyway", "system"})


def note_verdict(kind: str) -> None:
    """Record that this turn's free text was read and found PUBLIC (or needs no reading). One turn only."""
    if kind not in VERDICTS:
        raise ValueError(f"unknown verdict {kind!r}; known: {', '.join(sorted(VERDICTS))}")
    t = _turn.get()
    if t is None:
        t = Turn()
        _turn.set(t)
    t.verdict = kind


def _prove_public_setting() -> bool:
    try:
        from axiom.extensions.builtins.settings.store import SettingsStore

        return bool(SettingsStore().get("routing.prove_public", False))
    except Exception:  # noqa: BLE001 - an unreadable store is the restrictive reading
        return True


def prove_public_tier() -> bool:
    """Whether this node is in the export-control tier: an enclave config exists, or ``routing.prove_public``."""
    try:
        from axiom.llm import enclave

        if enclave.tier_declared():
            return True
    except Exception:  # noqa: BLE001
        return True
    return _prove_public_setting()


def note_path(path: Any, kind: str = "file") -> Source | None:
    """Note a file read from under an enclave path as an export-controlled source; None for any other file.

    The reference is the enclave config's keyed hash of the resolved path, never the path.
    """
    from axiom.llm import enclave

    if not enclave.is_enclave_path(path):
        return None
    return note(kind, enclave.path_ref(path), CONTROLLED, by="rule:enclave-path")


def note_chunk(chunk: Any) -> Source:
    """Note a retrieved chunk by reference (corpus, path and index, hashed), labelled again at use (ADR-20261202-2240).

    The stored label stands unless a rule is stricter; a public chunk no rule tags is the default.
    """
    from axiom.llm import labeller

    corpus = str(getattr(chunk, "corpus", "") or "")
    path = str(getattr(chunk, "source_path", "") or "")
    ref = ref_of(f"{corpus}:{path}:{getattr(chunk, 'chunk_index', '')}")
    stored = label_of(getattr(chunk, "access_tier", None), getattr(chunk, "classification", None))
    found = labeller.label(
        labeller.Provenance(
            path=path, corpus=corpus,
            stored_tier=None if stored == PUBLIC else stored,
            stored_by=None if stored == PUBLIC else "stored",
        ),
        at_use=True,
    )
    return note("chunk", ref, found.tier, by=found.by)


# ---- session taint ---------------------------------------------------------------------------------


class ClearRefused(PermissionError):
    """Clearing taint was refused; nothing changed."""


def _now() -> str:
    return datetime.now(UTC).isoformat()


class TaintStore:
    """Node-local, append-only record of which sessions are tainted, keyed by session id."""

    def __init__(self, path: Path | None = None) -> None:
        if path is None:
            from axiom.infra.paths import get_platform_state_dir

            path = get_platform_state_dir() / "routing" / "session_taint.jsonl"
        self.path = Path(path)
        self._lock = threading.Lock()
        self._mtime: float | None = None
        self._state: dict[str, bool] = {}
        self._damaged = False

    def _refresh(self) -> None:
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            self._mtime, self._state, self._damaged = None, {}, False
            return
        except OSError:
            self._damaged = True
            return
        if mtime == self._mtime:
            return
        state: dict[str, bool] = {}
        damaged = False
        try:
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                    state[str(row["session"])] = row["action"] == "taint"
                except (ValueError, KeyError, TypeError):
                    damaged = True
        except (OSError, UnicodeDecodeError):
            damaged = True
        if damaged:
            _log.warning("The session taint record is damaged; every session reads as tainted until it is repaired.")
        self._mtime, self._state, self._damaged = mtime, state, damaged

    def is_tainted(self, session_id: str) -> bool:
        with self._lock:
            self._refresh()
            return self._damaged or self._state.get(session_id, False)

    def _append(self, row: dict[str, Any]) -> None:
        from axiom.infra.state import locked_append_jsonl

        locked_append_jsonl(self.path, row)
        self._mtime = None  # re-read on the next question

    def taint(self, session_id: str, sources: list[Source]) -> None:
        """Mark ``session_id`` tainted (once; a tainted session stays so). Evidence by reference only."""
        if not session_id:
            return
        with self._lock:
            self._refresh()
            if self._state.get(session_id, False):
                return
            evidence = [s.evidence() for s in sources]
            self._append({"session": session_id, "action": "taint", "at": _now(), "sources": evidence})
        _audit_taint(session_id=session_id, change="taint", actor=None, reason="", sources=evidence)

    def clear(
        self,
        session_id: str,
        *,
        principal: str,
        reason: str,
        owner: str,
        site: str,
        authorizer: Callable[[str, str], bool] | None = None,
        sealer: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Clear a session's taint: the reviewer's recorded determination that what it holds may leave.

        Refused (:class:`ClearRefused`, nothing changed) for the session's own person, for anyone the
        ``authorizer`` (default: the site's export-control reviewer role) does not name, without a
        reason, or when the clearance cannot be sealed (default: the signed audit chain).
        """
        why = " ".join((reason or "").split())[:MAX_REASON]
        if not why:
            raise ClearRefused("clearing taint needs a one-line reason")
        who = (principal or "").strip()
        if not who:
            raise ClearRefused("clearing taint needs the name of the person clearing it")
        if owner and who.lower() == owner.strip().lower():
            raise ClearRefused("the session's own person cannot clear its taint; the export-control reviewer must")
        allowed = (authorizer or _reviewer)(who, site)
        if not allowed:
            raise ClearRefused(f"clearing taint needs the export-control reviewer role at {site or 'this site'}")
        if not self.is_tainted(session_id):
            return {"session": session_id, "cleared": False, "reason": "the session is not tainted"}
        record = {"session_id": session_id, "change": "clear", "actor": who, "reason": why, "site": site}
        try:
            (sealer or _seal_in_audit)(record)
        except Exception as exc:  # noqa: BLE001 - an unsealed clearance is one nobody can prove
            raise ClearRefused(f"this clearance cannot be sealed on this node ({exc}); nothing was changed") from exc
        with self._lock:
            self._append({"session": session_id, "action": "clear", "at": _now(), "actor": who, "reason": why})
        return {"session": session_id, "cleared": True, "actor": who}


def _reviewer(principal: str, site: str) -> bool:
    try:
        from axiom.extensions.builtins.library.ec_review import is_reviewer

        return bool(is_reviewer(principal, site))
    except Exception:  # noqa: BLE001 - no reviewer check available names nobody
        _log.info("no export-control reviewer check is available; clearing taint is refused")
        return False


def _seal_in_audit(record: dict[str, Any]) -> None:
    from axiom.infra.audit_log import AuditLog

    log = AuditLog.get()
    if log.mode != "ec" or not getattr(log, "_hmac_key", None):
        raise RuntimeError("the signed audit log is not on (export-control audit mode and its key)")
    log.write_taint(
        session_id=record["session_id"], change="clear", actor=record["actor"], reason=record["reason"], sources=[]
    )


def _audit_taint(**kwargs: Any) -> None:
    try:
        from axiom.infra.audit_log import AuditLog

        AuditLog.get().write_taint(**kwargs)
    except Exception:  # noqa: BLE001 - the taint itself is recorded; the audit write never loosens it
        _log.debug("taint audit write failed", exc_info=True)


_store: TaintStore | None = None
_override: ContextVar[TaintStore | None] = ContextVar("axiom_provenance_taint_override", default=None)


@contextlib.contextmanager
def use_taint_store(store: TaintStore) -> Iterator[TaintStore]:
    """Use ``store`` for taint within a block (the enclave test keeps its sessions out of the node's record)."""
    token = _override.set(store)
    try:
        yield store
    finally:
        _override.reset(token)


def taint_store() -> TaintStore:
    """The node's taint store (re-made when the state directory moves, as it does under tests)."""
    global _store
    override = _override.get()
    if override is not None:
        return override
    from axiom.infra.paths import get_platform_state_dir

    expected = get_platform_state_dir() / "routing" / "session_taint.jsonl"
    if _store is None or _store.path != expected:
        _store = TaintStore(expected)
    return _store


def reset_for_tests() -> None:
    global _store
    _store = None
    _turn.set(None)


# ---- the decision ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Decision:
    """Which rule decided a call, the tier it routes at, and the evidence (by reference)."""

    rule: str  # "declared" | "label" | "taint" | "unproven" | "public" | "none"
    tier: str
    reason: str = ""
    sources: tuple[Source, ...] = ()

    @property
    def tightened(self) -> bool:
        return self.rule not in ("none", "public")


def decide(routing_tier: str = "any", *, proof: bool = True) -> Decision:
    """ADR-304 rules 1 (an enclave node), 2 (labels, taint) and 3 (proof of public) for the call now.

    Local-only mode is checked by the caller (``local_only.effective_tier``). Only ever tightens.
    """
    try:
        from axiom.llm import enclave

        if enclave.node_declared():
            return Decision(
                "declared", CONTROLLED, "this node is a declared enclave",
                (Source("declaration", "enclave-node", CONTROLLED),),
            )
    except Exception:  # noqa: BLE001 - a check that cannot run is the restrictive reading
        return Decision("declared", CONTROLLED, "the enclave declaration could not be read")
    t = _turn.get()
    if t is not None:
        labelled = tuple(s for s in t.sources if s.controlled)
        if labelled:
            return Decision("label", CONTROLLED, "the request carries export-control-labelled content", labelled)
        if t.session_id and taint_store().is_tainted(t.session_id):
            return Decision(
                "taint", CONTROLLED, "the session is tainted by labelled content it holds",
                (Source("history", ref_of(t.session_id), CONTROLLED),),
            )
    if not proof or not prove_public_tier():
        # ``proof=False``: rules 1 and 2 only, for a caller that runs before the tripwire (the router).
        return Decision("none", routing_tier)
    # Rule 3: on a node in the export-control tier, the call keeps its tier only when it is proven public.
    if t is None or t.verdict is None:
        return Decision("unproven", CONTROLLED, "not proven public: nothing read this call's free text and said PUBLIC")
    unproven = tuple(s for s in t.sources if s.label != PUBLIC)
    if unproven:
        return Decision("unproven", CONTROLLED, "not proven public: a source is not positively public", unproven)
    return Decision("public", routing_tier, f"proven public ({t.verdict}; every source public)", tuple(t.sources))


def record(decision: Decision, routing_tier: str) -> None:
    """One signed audit record for a call's decision: the rule and the sources by reference."""
    if decision.rule == "none":
        return
    t = _turn.get()
    try:
        from axiom.infra.audit_log import AuditLog

        AuditLog.get().write_provenance(
            rule=decision.rule,
            tier_requested=routing_tier,
            tier_assigned=decision.tier,
            session_id=(t.session_id if t is not None else ""),
            sources=[s.evidence() for s in decision.sources],
        )
    except Exception:  # noqa: BLE001 - the audit write never changes the route
        _log.debug("provenance audit write failed", exc_info=True)


__all__ = [
    "CONTROLLED",
    "ClearRefused",
    "Decision",
    "KINDS",
    "Source",
    "TaintStore",
    "Turn",
    "current",
    "decide",
    "label_of",
    "note",
    "note_chunk",
    "note_path",
    "note_verdict",
    "prove_public_tier",
    "record",
    "ref_of",
    "taint_store",
    "turn",
    "use_taint_store",
]
