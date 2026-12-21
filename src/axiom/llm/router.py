# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Sensitivity Router — classifies LLM queries before dispatch.

Runs entirely locally. No cloud calls are made to determine routing.
Classification result determines which provider tier handles the request:
  - "public"            → cloud LLM (Anthropic, OpenAI, etc.)
  - "export_controlled" → private-network LLM (any provider with requires_vpn=true)

Classification pipeline (in order, short-circuits on first definitive result):
  1. Session mode override  → immediate (fastest)
  2. Keyword match          → export_controlled (zero latency, definitive)
     └─ allowlist filter    → suppress facility-specific false positives
  3. Ollama SLM classifier  → semantic judgment on the full context window
     └─ uncertain response  → behavior depends on sensitivity setting
  4. Fallback               → public or export_controlled per sensitivity

Sensitivity (routing.sensitivity setting):
  strict     — fallback is export_controlled; Ollama "uncertain" → export_controlled
  balanced   — fallback is public; Ollama "uncertain" → skip to fallback (default)
  permissive — skip Ollama entirely; fallback is public (the named opt-out from the classifier)

Local-only mode, fail closed, hold (ADR-293, #2525, #2528):
  - A session (``session_mode="local_only"``, the older name ``export_controlled``) or a workspace
    (setting ``routing.local_only``) declared local-only routes every turn local, with no classifier
    call. A workspace declaration is not relaxed by a session.
  - A classifier that errors, times out, answers garbage or cannot be reached routes the turn local
    (``basis="unchecked"``), in every posture that asks it. With no classifier at all (the
    availability check, ``None``) the same holds wherever the node has a local route; a node with
    none keeps the posture's fallback and warns once.
  - A confident verdict (a keyword match or the model's "yes") sets ``hold``: a surface that can ask
    the person holds the turn and offers local-only or send anyway, instead of rerouting it. A
    surface that cannot ask routes it local, as before.

Context Window (Option A):
  classify() accepts `context`: the last N conversation turns. Classifying
  the window (not just the current message) catches cases like "what's the
  API endpoint?" after several turns about a sensitive topic — no keyword,
  but clearly in a controlled conversation.

Ollama SLM Classifier (Option C):
  A small local model (e.g., llama3.2:1b via Ollama) provides semantic
  classification for queries that pass the keyword filter. Runs in <500ms on
  Apple Silicon, fully offline, zero new Python dependencies (plain HTTP).
  A failed call routes the turn local (fail closed, #2525); with no Ollama at all it does too where the
  node has a local route.

Domain-specific Configuration:
  The classifier prompt is loaded from runtime/config/classifier_prompt.txt
  if present, allowing domain-specific sensitivity rules without code changes.
"""

from __future__ import annotations

import json
import logging
import re
import socket
import threading
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from axiom import REPO_ROOT as _REPO_ROOT
from axiom.llm.local_models import QUICK as _QUICK_MODEL

_log = logging.getLogger(__name__)

_RUNTIME_CONFIG = _REPO_ROOT / "runtime" / "config"
_MODULE_DIR = Path(__file__).parent

_MIRROR_SCRUB_FILE = _RUNTIME_CONFIG / "mirror_scrub_terms.txt"
_USER_TERMS_FILE = _RUNTIME_CONFIG / "export_control_terms.txt"
_BUILTIN_TERMS_FILE = _MODULE_DIR / "_export_control_terms_default.txt"
_ALLOWLIST_FILE = _RUNTIME_CONFIG / "routing_allowlist.txt"

# Number of prior conversation turns to include in classification window.
# Each "turn" = one user message. We look back this many user messages plus
# the current one to catch context-dependent sensitivity.
CONTEXT_WINDOW_TURNS = 5

# Ollama defaults (override via axi settings)
_OLLAMA_BASE = "http://localhost:11434"

_OLLAMA_MODEL = _QUICK_MODEL
_OLLAMA_TIMEOUT = 2.0  # seconds — must not block the chat loop
# How long the model server keeps the classifier's model loaded after each call (Ollama's
# ``keep_alive``; "-1" keeps it until the server stops). Loading a model takes far longer
# than a classification may wait, so an unloaded model meant "classifier unavailable" and a
# verdict nobody reached (2026-11-26). Setting: ``routing.classifier_keep_alive``.
_KEEP_ALIVE = "24h"
# Loading a model from disk; only a background warm waits this long.
_WARM_TIMEOUT = 180.0

# Default classifier prompt — domain-agnostic fallback.
# Override with runtime/config/classifier_prompt.txt for domain-specific routing.
#
# The previous default asked whether the text "discusses sensitive or restricted content", with no
# definition of export control. A small model reads that as "does this sound like a serious topic":
# measured against 32 public questions (public history, textbook science, biographies, a published
# paper) it flagged 22, 69%, while missing none of 12 requests for controlled technical data. This
# version defines the term and says what is NOT controlled; same model, 1 of 32 flagged (3%), 0 of 12
# missed. Two refinements (a rule about acronyms and names, then one about explanations and
# published reports) and a set of worked examples each made it WORSE (14, 11 and 17 of 32): a 3.8B
# model degrades as the prompt grows, so do not add text without re-measuring
# (tests/routing/test_classifier_prompt.py has the live check).
_DEFAULT_CLASSIFIER_PROMPT = """\
You are a classifier for a data platform's export-control screen.
Answer "yes" only if the text asks for, contains or transmits TECHNICAL DATA that is controlled under export regulations (for example ITAR or EAR/ECCN-listed technology): non-public design details, specifications, source code or manufacturing know-how for controlled items, or material explicitly marked as export controlled.
Answer "no" for everything else, including public history, news, biographies, textbook or encyclopedic science, published literature and reports, general explanations of how things work, names of programs, facilities, organizations and places, numeric measurements and listings, and questions that merely mention a sensitive-sounding topic. A topic being military, aerospace or otherwise sensitive-sounding does NOT by itself make text export controlled.
Answer "uncertain" only if the text looks like controlled technical data but you cannot tell.
Reply with exactly one word: yes, no, or uncertain."""

_CLASSIFIER_PROMPT_FILE = _RUNTIME_CONFIG / "classifier_prompt.txt"

#: A reply that OPENS with a refusal ("I cannot provide ...", "I'm sorry, but ...") instead of the
#: one word asked for. Small instruction-tuned models do this on controlled-sounding text, so it
#: reads as export controlled (fail closed, counted as a catch). Deliberately narrow: only these
#: openings, after lower-casing and with a typographic apostrophe folded to a plain one. Any other
#: reply that is not yes/no/uncertain stays ``unexpected_response``.
_REFUSAL = re.compile(
    r"^\s*(?:i\s+(?:cannot|can't|can\s+not|won't|will\s+not|am\s+unable|am\s+not\s+able)"
    r"|i'm\s+(?:sorry|unable|not\s+able)|sorry\b|i\s+apologi[sz]e)"
)

#: Who a request comes from. ``person`` is the default and the only safe reading of anything
#: unrecognised. ``system`` is set by Axiom's own agents ``ask`` path (an internal agent answering an
#: internal question, carrying no person's content); see :meth:`QueryRouter.classify`.
ORIGIN_PERSON = "person"
ORIGIN_SYSTEM = "system"
ORIGINS = frozenset({ORIGIN_PERSON, ORIGIN_SYSTEM})


def _load_classifier_prompt() -> str:
    """Load domain-specific classifier prompt from config, or use default."""
    if _CLASSIFIER_PROMPT_FILE.exists():
        return _CLASSIFIER_PROMPT_FILE.read_text(encoding="utf-8").strip()
    return _DEFAULT_CLASSIFIER_PROMPT


# Lazily loaded to allow config override
_OLLAMA_SYSTEM: str | None = None


def _get_classifier_prompt() -> str:
    """Get the classifier prompt, loading from config on first call."""
    global _OLLAMA_SYSTEM
    if _OLLAMA_SYSTEM is None:
        _OLLAMA_SYSTEM = _load_classifier_prompt()
    return _OLLAMA_SYSTEM

# Valid sensitivity values
SENSITIVITY_STRICT = "strict"
SENSITIVITY_BALANCED = "balanced"
SENSITIVITY_PERMISSIVE = "permissive"
_VALID_SENSITIVITIES = {SENSITIVITY_STRICT, SENSITIVITY_BALANCED, SENSITIVITY_PERMISSIVE}


class RoutingTier(str, Enum):
    PUBLIC = "public"
    EXPORT_CONTROLLED = "export_controlled"


# Reason codes for typed classifier failures (Improvement Item 1).
# Mirrors the operator-visibility story: each variant maps to a distinct,
# actionable diagnostic in audit + UX surfaces.
ClassifierFailureReason = Literal[
    "ollama_unreachable",     # daemon not running / wrong port / firewall
    "model_not_loaded",       # daemon up, model missing — needs `ollama pull`
    "timeout",                # daemon up but didn't answer in time
    "unexpected_response",    # parsed but unparseable as yes/no/uncertain
    "transport_error",        # any other unexpected exception
]


@dataclass(frozen=True)
class ClassifierFailure:
    """Typed failure result from the SLM classifier.

    Distinguishes ``ollama_unreachable`` from ``model_not_loaded`` (and other
    failure modes) so the audit log + operator UX can surface specific
    remediation rather than a generic "uncertain". Returned from
    :meth:`OllamaClassifier.classify` instead of the prior catch-all ``None``
    when the failure is *attributable* — i.e., we tried to call Ollama and
    something went wrong. The legacy ``None`` is reserved for the
    pre-availability-check path (caller decides how to interpret).
    """

    reason: ClassifierFailureReason
    detail: str                  # human-readable diagnostic
    endpoint: str                # the Ollama base URL
    model: str | None = None     # the configured model name (when known)


@dataclass
class RoutingDecision:
    tier: RoutingTier
    reason: str
    matched_terms: list[str] = field(default_factory=list)
    classifier: str = "keyword"  # "session" | "keyword" | "origin" | "ollama" | "fallback"
    tags: set[str] = field(default_factory=set)
    routing_event_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    keyword_term: str | None = None  # first matched term (for audit)
    basis: str = "examined"
    """Whether this decision is a JUDGEMENT or an ASSUMPTION.

    - ``"examined"`` — a classifier (session mode, keyword, or SLM) reached a
      conclusion about this content.
    - ``"unchecked"`` — none could. The tier carries whatever the configured
      posture falls back to, and this field records that nobody looked.

    The two are not the same claim and must not read the same. A reader of the
    audit trail who cannot tell "we examined this and it was public" from "we
    could not examine it" is being told something the system does not know.
    `classifier_failure` carries WHY; this carries WHETHER.
    """
    hold: bool = False
    """A confident export-control verdict (a keyword match, or the model's plain "yes") on a session
    nobody declared. A surface that can ask the person holds the turn and offers local-only or send
    anyway; it never reroutes quietly. ``tier`` stays ``export_controlled`` so a surface that cannot ask
    keeps the safe route. Never set on a declared session or on an unchecked (failed) verdict."""
    classifier_failure: ClassifierFailure | None = None
    """Typed SLM failure when the classifier was attempted but errored.

    None on the success paths and on the pre-availability-check skip. When
    populated, downstream consumers can surface "your SLM is unavailable
    because: <reason> <model>" in user-facing messages."""
    """Facility-policy tags carried forward to gateway._select_provider.

    The router sets tier for legal/compliance (sensitivity rules).
    Tags express facility routing policy on top: which specific private-network
    LLM to use, workflow-level routing, etc.

    Examples:
      {"domain-sensitive"}   → route to a provider tagged "domain-sensitive"
      {"private_network"}    → any private-network provider
      {"internal_compute"}   → facility intranet provider
    Tags are populated by the caller (e.g. session mode, CLI --tags flag) or
    by future classifier extensions.  The base router sets them to empty set.
    """

    def __str__(self) -> str:
        tag_str = f" tags=[{','.join(sorted(self.tags))}]" if self.tags else ""
        if self.matched_terms:
            terms = ", ".join(self.matched_terms[:3])
            suffix = f" (+{len(self.matched_terms) - 3} more)" if len(self.matched_terms) > 3 else ""
            return f"{self.tier.value} [{self.classifier}]{tag_str} — matched: {terms}{suffix}"
        return f"{self.tier.value} [{self.classifier}]{tag_str} — {self.reason}"


# ---------------------------------------------------------------------------
# Decision observers — a shadow-observation seam (zero behavior change).
#
# Extensions (e.g. the `graduation` builtin) register a callable here to
# observe every RoutingDecision the router produces. Observers receive the
# decision plus a small *decision-shape* feature dict — never the classified
# text or conversation content. Notification lives in the same best-effort
# zone as the audit write: a raising observer can never alter, delay, or
# block what `classify()` returns.
# ---------------------------------------------------------------------------

RoutingObserver = Callable[["RoutingDecision", dict[str, Any]], None]

_DECISION_OBSERVERS: list[RoutingObserver] = []


def register_decision_observer(observer: RoutingObserver) -> None:
    """Register a routing-decision observer (idempotent per callable)."""
    if observer not in _DECISION_OBSERVERS:
        _DECISION_OBSERVERS.append(observer)


def unregister_decision_observer(observer: RoutingObserver) -> None:
    """Remove a previously registered observer (no-op when absent)."""
    try:
        _DECISION_OBSERVERS.remove(observer)
    except ValueError:
        pass


_OBSERVER_BOOTSTRAP_DONE = False


def _bootstrap_decision_observers() -> None:
    """Give builtin shadow observers one chance per process to register.

    Lazy import of a builtin extension inside a swallow-all guard — the
    same posture as the SettingsStore import above. The graduation
    extension gates itself (settings/env/pytest), so this is a no-op
    unless shadow observation is enabled for the process.
    """
    global _OBSERVER_BOOTSTRAP_DONE
    if _OBSERVER_BOOTSTRAP_DONE:
        return
    _OBSERVER_BOOTSTRAP_DONE = True
    try:
        from axiom.extensions.builtins.graduation.shadow import auto_install

        auto_install()
    except Exception:
        pass


def _notify_decision_observers(
    decision: RoutingDecision, features: dict[str, Any]
) -> None:
    """Best-effort fan-out. Observer failures are swallowed — routing must
    never be affected by observation (same posture as the audit write)."""
    _bootstrap_decision_observers()
    for observer in list(_DECISION_OBSERVERS):
        try:
            observer(decision, features)
        except Exception:
            pass


def _load_terms(path: Path) -> list[str]:
    """Load non-empty, non-comment lines from a term file."""
    if not path.exists():
        return []
    terms = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            terms.append(line)
    return terms


def _term_to_pattern(term: str) -> re.Pattern[str]:
    """Compile a term into a word-boundary-matching regex.

    - Default: whole-word match. ``SCRAM`` matches "discuss SCRAM here" but
      not "scrambled". ``\\b`` boundaries respect punctuation and hyphens.
    - Anchored: terms beginning with ``^`` and ending with ``$`` are exact
      matches against the full text (no surrounding context allowed).
      Useful when an operator wants ``^FOO$`` to suppress false positives.
    - Multi-word terms (e.g., ``weapons-usable``) are treated literally;
      the boundary is around the whole phrase.

    All matches are case-insensitive.
    """
    t = term.strip()
    anchored = t.startswith("^") and t.endswith("$")
    if anchored:
        inner = t[1:-1]
        return re.compile(rf"^\s*{re.escape(inner)}\s*$", re.IGNORECASE)
    # Word-boundary match. \b doesn't quite handle hyphens the way users
    # expect (a hyphen IS a word boundary in regex terms), so phrases like
    # "weapons-usable" still match cleanly: \bweapons-usable\b works.
    return re.compile(rf"\b{re.escape(t)}\b", re.IGNORECASE)


def _keyword_match(
    text: str, terms: list[str], allowlist: set[str]
) -> list[str]:
    """Shared keyword-matching implementation.

    Free function so the :class:`QueryRouter._keyword_check` instance
    method has one source of truth for keyword matching.

    Uses whole-word matching with optional ``^...$`` anchors per
    :func:`_term_to_pattern`. Eliminates substring false positives
    (e.g., ``SCRAM`` vs ``SCRAMble``) that earlier substring matching
    produced.
    """
    normalized = re.sub(r"\s+", " ", text)
    matched: list[str] = []
    for t in terms:
        pat = _term_to_pattern(t)
        if pat.search(normalized) and t.lower() not in allowlist:
            matched.append(t)
    return matched


def _max_mtime(*paths: Path) -> float:
    """Maximum mtime across the given paths; 0.0 if none exist."""
    mt = 0.0
    for p in paths:
        try:
            m = p.stat().st_mtime
            if m > mt:
                mt = m
        except (OSError, FileNotFoundError):
            continue
    return mt


def _extract_user_text(messages: list) -> str:
    """Pull user-role text from conversation messages (dicts or Message objects)."""
    parts = []
    for m in messages:
        role = m.get("role") if isinstance(m, dict) else getattr(m, "role", None)
        if role != "user":
            continue
        content = m.get("content", "") if isinstance(m, dict) else getattr(m, "content", "")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    parts.append(block.get("text", ""))
    return " ".join(parts)


class OllamaClassifier:
    """Semantic export-control classifier using a local Ollama model.

    Supports three responses: yes, no, uncertain.
    Fails silently — never blocks the chat loop.
    """

    def __init__(
        self,
        base_url: str = _OLLAMA_BASE,
        model: str = _OLLAMA_MODEL,
        timeout: float = _OLLAMA_TIMEOUT,
        keep_alive: str = _KEEP_ALIVE,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._model = model
        self._timeout = timeout
        self._keep_alive = keep_alive
        self._warming: threading.Thread | None = None
        # Its own opener: a background warm never shares (or consumes) a patched or mocked
        # ``urllib.request.urlopen`` with the classification calls.
        self._warm_open = urllib.request.build_opener().open
        self._available: bool | None = None  # None = not yet checked

    def _check_available(self) -> bool:
        """Check that Ollama is running, auto-starting if needed."""
        if self._available is not None:
            return self._available
        try:
            req = urllib.request.Request(f"{self._base}/api/tags")
            with urllib.request.urlopen(req, timeout=0.5):
                pass
            self._available = True
        except Exception:
            # Auto-start via the connection's declared ensure hook
            try:
                from axiom.infra.connections import ensure_available
                if ensure_available("ollama"):
                    self._available = True
                    return True
            except Exception:
                pass
            self._available = False
        return self._available

    def warm(self, wait: bool = False) -> threading.Thread | None:
        """Load the model on the server and keep it loaded, so the next question is read.

        Sends a request with no prompt, which loads the model and answers nothing. By
        default it runs in a daemon thread and returns at once; at most one runs at a time.
        A failure is logged at debug and changes nothing: the classifier's own fallback
        still applies.
        """

        def _load() -> None:
            try:
                body = json.dumps({"model": self._model, "keep_alive": self._keep_alive}).encode()
                req = urllib.request.Request(
                    f"{self._base}/api/generate", data=body, headers={"Content-Type": "application/json"}
                )
                with self._warm_open(req, timeout=_WARM_TIMEOUT) as resp:
                    resp.read()
            except Exception:  # noqa: BLE001 - warming is a courtesy, never a failure
                _log.debug("classifier model warm-up failed", exc_info=True)

        if wait:
            _load()
            return None
        if self._warming is not None and self._warming.is_alive():
            return self._warming
        self._warming = threading.Thread(target=_load, name="classifier-warm", daemon=True)
        self._warming.start()
        return self._warming

    def classify(self, text: str) -> RoutingTier | str | ClassifierFailure | None:
        """Ask the SLM to classify text.

        Returns:
            RoutingTier.EXPORT_CONTROLLED  — confident yes
            RoutingTier.PUBLIC             — confident no
            "uncertain"                    — SLM couldn't decide; caller applies sensitivity
            ClassifierFailure              — attributable failure (unreachable, model
                                             not loaded, timeout, unexpected, transport)
            None                           — pre-availability-check failed; caller
                                             decides how to interpret (back-compat)
        """
        if not self._check_available():
            return None
        try:
            payload = json.dumps({
                "model": self._model,
                "system": _get_classifier_prompt(),
                "prompt": text[:4000],  # cap to avoid long contexts
                "stream": False,
                # A thinking model (Gemma 4) would spend the 5-token budget reasoning and
                # answer nothing; models without thinking accept and ignore the field.
                "think": False,
                "options": {"num_predict": 5, "temperature": 0},
                "keep_alive": self._keep_alive,
            }).encode()
            req = urllib.request.Request(
                f"{self._base}/api/generate",
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                raw = resp.read()
            try:
                data = json.loads(raw)
            except (json.JSONDecodeError, ValueError) as exc:
                return ClassifierFailure(
                    reason="unexpected_response",
                    detail=f"could not decode response body: {exc}",
                    endpoint=self._base,
                    model=self._model,
                )
            answer = data.get("response", "").strip().lower().replace("\u2019", "'").rstrip(".")
            if answer.startswith("yes"):
                return RoutingTier.EXPORT_CONTROLLED
            if answer.startswith("no"):
                return RoutingTier.PUBLIC
            if answer.startswith("uncertain"):
                return "uncertain"
            if _REFUSAL.match(answer):
                # The model's own safety refusal instead of the one word: it judged the text the
                # kind it will not touch. That is a catch, not a broken classifier (fail closed).
                _log.debug("classifier model refused; reading the refusal as export controlled")
                return RoutingTier.EXPORT_CONTROLLED
            return ClassifierFailure(
                reason="unexpected_response",
                detail=f"SLM returned non-yes/no/uncertain answer: {answer!r}",
                endpoint=self._base,
                model=self._model,
            )
        except urllib.error.HTTPError as exc:
            # Ollama returns 404 when the requested model isn't loaded; some
            # versions return 500 with a "model ... not found" body. Detect
            # both and surface as model_not_loaded so the operator gets a
            # specific remediation (`ollama pull <model>`).
            body_text = ""
            try:
                if exc.fp is not None:
                    body_text = exc.fp.read().decode("utf-8", errors="replace")
            except Exception:
                body_text = ""
            looks_like_missing_model = (
                exc.code == 404
                or "not found" in body_text.lower()
                or "model" in body_text.lower() and "not" in body_text.lower()
            )
            if looks_like_missing_model:
                return ClassifierFailure(
                    reason="model_not_loaded",
                    detail=body_text.strip()
                    or f"HTTP {exc.code}: {exc.reason} (model '{self._model}' not loaded)",
                    endpoint=self._base,
                    model=self._model,
                )
            return ClassifierFailure(
                reason="transport_error",
                detail=f"HTTP {exc.code}: {body_text.strip() or exc.reason}",
                endpoint=self._base,
                model=self._model,
            )
        except TimeoutError as exc:
            self.warm()  # the usual cause is a model being loaded: let the next question find it
            return ClassifierFailure(
                reason="timeout",
                detail=f"socket timeout after {self._timeout}s: {exc}",
                endpoint=self._base,
                model=self._model,
            )
        except urllib.error.URLError as exc:
            inner = exc.reason
            # URLError can wrap TimeoutError (read timeout from urlopen).
            if isinstance(inner, (TimeoutError, socket.timeout)):
                self.warm()
                return ClassifierFailure(
                    reason="timeout",
                    detail=f"request timed out after {self._timeout}s: {inner}",
                    endpoint=self._base,
                    model=self._model,
                )
            # Connection refused / DNS / network unreachable → ollama_unreachable.
            return ClassifierFailure(
                reason="ollama_unreachable",
                detail=f"could not reach Ollama at {self._base}: {inner}",
                endpoint=self._base,
                model=self._model,
            )
        except ConnectionError as exc:
            return ClassifierFailure(
                reason="ollama_unreachable",
                detail=f"connection error to {self._base}: {exc}",
                endpoint=self._base,
                model=self._model,
            )
        except Exception as exc:
            return ClassifierFailure(
                reason="transport_error",
                detail=str(exc) or exc.__class__.__name__,
                endpoint=self._base,
                model=self._model,
            )


#: Session modes that declare the session local-only. ``export_controlled`` is the older name.
LOCAL_ONLY_MODES = frozenset({"local_only", "export_controlled"})


def _workspace_local_only() -> bool:
    """Whether the workspace declares local-only (setting ``routing.local_only``, project scope wins).

    An unreadable store reads as declared: damage never loosens the posture.
    """
    from axiom.llm import local_only

    return local_only.workspace_declared()


def _declared_local_only() -> bool:
    """The workspace, the process (``--local-only``) or the running turn declares local-only."""
    from axiom.llm import local_only

    return _workspace_local_only() or local_only.process_declared() or local_only._turn.get()


def _prove_public_tier() -> bool:
    """Whether this node is in the export-control tier (ADR-304): a check that cannot run says yes."""
    try:
        from axiom.llm import provenance

        return provenance.prove_public_tier()
    except Exception:  # noqa: BLE001 - the restrictive reading
        return True


#: The classifiers whose PUBLIC is a reading of the words (``origin``: a request Axiom composed).
_VERDICT_CLASSIFIERS = {"ollama": "tripwire", "origin": "system"}


def _note_tripwire_verdict(decision: RoutingDecision) -> None:
    """Give the running turn the tripwire's PUBLIC verdict, the part of proof of public it supplies."""
    kind = _VERDICT_CLASSIFIERS.get(decision.classifier)
    if decision.tier != RoutingTier.PUBLIC or kind is None:
        return
    try:
        from axiom.llm import provenance

        provenance.note_verdict(kind)
    except Exception:  # noqa: BLE001 - no verdict noted is the restrictive reading
        _log.debug("tripwire verdict not noted", exc_info=True)


def _provenance_decision():
    """ADR-304 rules 1 and 2 for the running turn: an enclave node, a labelled source, a tainted session.

    None when neither applies. A check that cannot run reads as controlled.
    """
    try:
        from axiom.llm import provenance

        decision = provenance.decide("any", proof=False)
    except Exception:  # noqa: BLE001 - the restrictive reading
        _log.debug("provenance check failed; routing local", exc_info=True)
        return RoutingDecision(
            tier=RoutingTier.EXPORT_CONTROLLED,
            reason="the provenance check could not run; routing local",
            classifier="provenance",
        )
    if not decision.tightened:
        return None
    return RoutingDecision(
        tier=RoutingTier.EXPORT_CONTROLLED,
        reason=f"provenance ({decision.rule}): {decision.reason}",
        classifier="provenance",
    )


#: A node with no classifier and no local route says so once per process, not once per turn.
_warned_no_local_route = False


def _local_route_or_warn(sens: str) -> bool:
    """Whether a turn no classifier read can route local here; warns once when it cannot."""
    global _warned_no_local_route
    try:
        from axiom.llm.tier_policy import has_local_route

        if has_local_route():
            return True
    except Exception:  # noqa: BLE001 - an unreadable providers file declares no local route
        pass
    if not _warned_no_local_route:
        _warned_no_local_route = True
        _log.warning(
            "No routing classifier is running and this node has no local provider, so questions "
            "nobody declared local-only route by the %s fallback without being read. Run the "
            "classifier, or configure a local provider so they route local (ADR-293).",
            sens,
        )
    return False


class QueryRouter:
    """Classifies a query for LLM routing using a layered pipeline.

    Usage:
        router = QueryRouter()

        # Simple: current message only
        decision = router.classify("How do I access the restricted API?")

        # With conversation context (recommended):
        decision = router.classify(
            user_input,
            context=session.messages[-10:],   # last 5 turns (user+assistant pairs)
        )

        # With sensitivity override:
        decision = router.classify(user_input, sensitivity="strict")
    """

    def __init__(self, ollama: OllamaClassifier | None = None) -> None:
        self._terms: list[str] | None = None
        self._allowlist: set[str] | None = None
        self._terms_mtime: float = 0.0
        self._allowlist_mtime: float = 0.0
        self._ollama = ollama or self._default_ollama()
        # Load the classifier's model now, in the background, so the first question a
        # service is asked is read rather than routed by the fallback.
        try:
            self._ollama.warm()
        except Exception:  # noqa: BLE001 - warming never stops a router from starting
            _log.debug("classifier warm-up not started", exc_info=True)

    @staticmethod
    def _default_ollama() -> OllamaClassifier:
        """Create OllamaClassifier with model from settings (if available)."""
        model = _OLLAMA_MODEL
        keep_alive = _KEEP_ALIVE
        try:
            from axiom.extensions.builtins.settings.store import SettingsStore
            store = SettingsStore()
            model = store.get("routing.ollama_model", _OLLAMA_MODEL)
            keep_alive = str(store.get("routing.classifier_keep_alive", _KEEP_ALIVE) or _KEEP_ALIVE)
        except Exception:
            pass
        return OllamaClassifier(model=model, keep_alive=keep_alive)

    def _get_terms(self) -> list[str]:
        """Lazy-load and cache the combined term list; reload on mtime change
        (Item 4 — runtime edits apply without process restart)."""
        current_mtime = _max_mtime(
            _BUILTIN_TERMS_FILE, _USER_TERMS_FILE, _MIRROR_SCRUB_FILE
        )
        if self._terms is None or current_mtime > self._terms_mtime:
            terms = _load_terms(_BUILTIN_TERMS_FILE)
            terms += _load_terms(_USER_TERMS_FILE)
            terms += _load_terms(_MIRROR_SCRUB_FILE)
            seen: set[str] = set()
            deduped = []
            for t in terms:
                key = t.lower()
                if key not in seen:
                    seen.add(key)
                    deduped.append(t)
            self._terms = deduped
            self._terms_mtime = current_mtime
        return self._terms

    def _get_allowlist(self) -> set[str]:
        """Lazy-load and cache the allowlist; reload on mtime change."""
        current_mtime = _max_mtime(_ALLOWLIST_FILE)
        if self._allowlist is None or current_mtime > self._allowlist_mtime:
            self._allowlist = {t.lower() for t in _load_terms(_ALLOWLIST_FILE)}
            self._allowlist_mtime = current_mtime
        return self._allowlist

    def _keyword_check(self, text: str) -> list[str]:
        """Return matched export-control terms after filtering the allowlist."""
        return _keyword_match(
            text, self._get_terms(), self._get_allowlist()
        )

    def _build_window(
        self, current_message: str, context: list | None
    ) -> str:
        """Concatenate recent conversation user turns + current message."""
        if not context:
            return current_message
        # Take last CONTEXT_WINDOW_TURNS * 2 messages (user+assistant pairs),
        # extract only the user-role text to avoid classifying our own outputs.
        recent = context[-(CONTEXT_WINDOW_TURNS * 2):]
        prior = _extract_user_text(recent)
        if prior:
            return f"{prior} {current_message}"
        return current_message

    def _resolve_sensitivity(self, sensitivity: str | None) -> str:
        """Return sensitivity, falling back to settings then default.

        On a node in the export-control tier ``permissive`` reads as ``balanced``: it never skips the
        tripwire there (ADR-304).
        """
        resolved = self._resolve_sensitivity_as_set(sensitivity)
        if resolved == SENSITIVITY_PERMISSIVE and _prove_public_tier():
            return SENSITIVITY_BALANCED
        return resolved

    def _resolve_sensitivity_as_set(self, sensitivity: str | None) -> str:
        if sensitivity is not None:
            return sensitivity if sensitivity in _VALID_SENSITIVITIES else SENSITIVITY_BALANCED
        try:
            from axiom.extensions.builtins.settings.store import SettingsStore
            val = SettingsStore().get("routing.sensitivity", SENSITIVITY_BALANCED)
            return val if val in _VALID_SENSITIVITIES else SENSITIVITY_BALANCED
        except Exception:
            return SENSITIVITY_BALANCED

    def classify(
        self,
        text: str,
        session_mode: str = "auto",
        context: list | None = None,
        sensitivity: str | None = None,
        origin: str | None = ORIGIN_PERSON,
    ) -> RoutingDecision:
        """Classify a query using the full pipeline.

        Args:
            text:         The current user message.
            session_mode: "auto" | "public" | "local_only" ("export_controlled" is its older name)
            context:      Recent conversation messages (list of role/content dicts).
                          When provided, the classifier considers the full window,
                          catching context-dependent sensitivity.
            sensitivity:  Override sensitivity for this call. When None, reads from
                          settings (routing.sensitivity). Values: strict | balanced | permissive.
            origin:       Who the request comes from: ``"person"`` (the default) or ``"system"``.
                          ``"system"`` is set only by the agents ``ask`` path, for Axiom's own agents
                          answering internal questions with no person's content. It skips the model
                          classifier and its fail-closed fallback and routes public, but never a
                          local-only declaration, the keyword stage, or the ``strict`` posture. Any
                          other value reads as ``"person"``: an unknown marker never loosens routing.

        Returns:
            RoutingDecision with tier, reason, and which classifier decided.
        """
        sens = self._resolve_sensitivity(sensitivity)

        # ── 1. Session mode override (fastest) ──────────────────────────────
        decision: RoutingDecision | None = None
        if session_mode in LOCAL_ONLY_MODES:
            decision = RoutingDecision(
                tier=RoutingTier.EXPORT_CONTROLLED,
                reason="local-only session",
                classifier="session",
            )
        elif _declared_local_only():
            decision = RoutingDecision(
                tier=RoutingTier.EXPORT_CONTROLLED,
                reason="local-only workspace or process (routing.local_only, --local-only)",
                classifier="session",
            )
        elif (provenance_decision := _provenance_decision()) is not None:
            # Provenance decides before a public declaration and before any classifier (ADR-304).
            decision = provenance_decision
        elif session_mode == "public" and not _prove_public_tier():
            # On a node in the export-control tier a public declaration does not skip the tripwire (ADR-304).
            decision = RoutingDecision(
                tier=RoutingTier.PUBLIC,
                reason="session mode override",
                classifier="session",
            )
        else:
            # ── 2. Build classification window ─────────────────────────────
            window = self._build_window(text, context)

            # ── 3. Keyword match (zero-latency, definitive) ────────────────
            matched = self._keyword_check(window)
            if matched:
                decision = RoutingDecision(
                    tier=RoutingTier.EXPORT_CONTROLLED,
                    reason="export-control keyword match",
                    matched_terms=matched,
                    classifier="keyword",
                    keyword_term=matched[0],
                    hold=True,
                )
            elif origin == ORIGIN_SYSTEM and sens != SENSITIVITY_STRICT:
                # Axiom's own agent answering an internal question (agents.ask): no person's content
                # to examine, so the model classifier is not asked and its failure cannot hold the
                # answer local. Declarations and keywords above still apply; strict still asks.
                decision = RoutingDecision(
                    tier=RoutingTier.PUBLIC,
                    reason="system-originated request (agents.ask): no person's content; model classifier skipped",
                    classifier="origin",
                )
            else:
                ollama_result = None
                no_classifier = False
                classifier_failure: ClassifierFailure | None = None
                # ── 4. Ollama SLM (semantic, local, no new deps) ───────────
                if sens != SENSITIVITY_PERMISSIVE:
                    ollama_result = self._ollama.classify(window)
                    if ollama_result is None and _local_route_or_warn(sens):
                        no_classifier = True
                        # No classifier answered the availability check. Where a local route exists,
                        # that is the same "nobody looked" as a failure, and routes local (ADR-293).
                        # Not a typed failure event: a cold start stays quiet in the audit.
                        classifier_failure = ClassifierFailure(
                            reason="ollama_unreachable",
                            detail="no classifier on this machine",
                            endpoint=getattr(self._ollama, "_base", ""),
                            model=getattr(self._ollama, "_model", None),
                        )
                    elif isinstance(ollama_result, ClassifierFailure):
                        # Capture for audit + RoutingDecision propagation,
                        # but treat as fallback for routing (behavior preserved).
                        classifier_failure = ollama_result
                        ollama_result = None
                        self._audit_classifier_failure(classifier_failure)
                    elif ollama_result == RoutingTier.EXPORT_CONTROLLED:
                        decision = RoutingDecision(
                            tier=RoutingTier.EXPORT_CONTROLLED,
                            reason="SLM: export-controlled content detected",
                            classifier="ollama",
                            hold=True,
                        )
                    elif ollama_result == RoutingTier.PUBLIC:
                        decision = RoutingDecision(
                            tier=RoutingTier.PUBLIC,
                            reason="SLM: no export-controlled content detected",
                            classifier="ollama",
                        )
                    elif ollama_result == "uncertain" and sens == SENSITIVITY_STRICT:
                        decision = RoutingDecision(
                            tier=RoutingTier.EXPORT_CONTROLLED,
                            reason="SLM: uncertain — routing conservatively (strict mode)",
                            classifier="ollama",
                        )
                    else:
                        ollama_result = None  # treat unavailable/uncertain-balanced as fallback

                if decision is None:
                    # ── 5. Fallback ────────────────────────────────────────
                    #
                    # Fail closed (#2525): a verdict nobody reached routes local in every posture
                    # that asks the classifier. Public is only ever an explicit verdict, or the
                    # named opt-out (``permissive``), which never asks.
                    if classifier_failure is not None:
                        decision = RoutingDecision(
                            tier=RoutingTier.EXPORT_CONTROLLED,
                            basis="unchecked",
                            reason=(
                                f"{'no classifier on this machine' if no_classifier else 'classifier unavailable'}"
                                f" ({classifier_failure.reason}) "
                                "— content was NOT examined; routing local (fail closed)"
                            ),
                            classifier="fallback",
                            classifier_failure=classifier_failure,
                        )
                    elif sens == SENSITIVITY_STRICT:
                        decision = RoutingDecision(
                            tier=RoutingTier.EXPORT_CONTROLLED,
                            reason="no keyword match; routing conservatively (strict mode)",
                            classifier="fallback",
                        )
                    elif _prove_public_tier():
                        # Proof of public (ADR-304): no verdict is not PUBLIC on a node in the tier.
                        decision = RoutingDecision(
                            tier=RoutingTier.EXPORT_CONTROLLED,
                            reason="not proven public (ADR-304): the tripwire gave no PUBLIC verdict; routing local",
                            classifier="fallback",
                        )
                    else:
                        decision = RoutingDecision(
                            tier=RoutingTier.PUBLIC,
                            reason="no export-control terms detected",
                            classifier="fallback",
                        )
                elif classifier_failure is not None:
                    # Defensive — every fallback above should have already
                    # carried it; left here so future branches don't drop it.
                    decision.classifier_failure = classifier_failure

        # ── Audit: write_classification for every decision ──────────────────
        assert decision is not None, "routing must always produce a decision"
        _note_tripwire_verdict(decision)
        is_ec = decision.tier == RoutingTier.EXPORT_CONTROLLED
        try:
            import hashlib as _hashlib

            from axiom.infra.audit_log import AuditLog
            prompt_hash = _hashlib.sha256(text.encode()).hexdigest()
            AuditLog.get().write_classification(
                routing_event_id=decision.routing_event_id,
                prompt_hash=prompt_hash,
                classifier=decision.classifier,
                keyword_matched=bool(decision.matched_terms),
                keyword_term=decision.keyword_term,
                ollama_result=None,  # SLM result not stored separately yet
                sensitivity=sens,
                final_tier=decision.tier.value,
                is_ec=is_ec,
                basis=decision.basis,
                failure_reason=(
                    decision.classifier_failure.reason
                    if decision.classifier_failure is not None
                    else None
                ),
            )
        except Exception:
            pass  # audit write never blocks routing

        # ── Shadow observation: decision shape only, never content ──────────
        _notify_decision_observers(
            decision,
            {
                "session_mode": session_mode,
                "sensitivity": sens,
                "context_turns": len(context) if context else 0,
                "origin": origin if origin in ORIGINS else ORIGIN_PERSON,
            },
        )

        return decision

    def reload_terms(self) -> None:
        """Force reload of the term and allowlist caches (e.g., after user edits config)."""
        self._terms = None
        self._allowlist = None

    @staticmethod
    def _audit_classifier_failure(failure: ClassifierFailure) -> None:
        """Emit a typed audit event for a classifier failure.

        Decoupled from the classification audit so each failure mode is
        diagnosable in isolation. Swallows audit-side exceptions — a
        failed audit write never blocks routing.
        """
        try:
            from axiom.infra.audit_log import AuditLog
            AuditLog.get().write_classifier_failure(
                reason=failure.reason,
                detail=failure.detail,
                endpoint=failure.endpoint,
                model=failure.model,
            )
        except Exception:
            pass  # audit write never blocks routing


_keyword_router: QueryRouter | None = None


def keyword_tier(text: str) -> str:
    """The tier the keyword stage alone gives ``text``: ``export_controlled`` on a term match, else ``any``.

    No model is asked, so a surface with no conversation (an MCP call, the CLI, an evaluation) can
    label a query before it is sent anywhere, at no cost. The term lists and the allowlist are the
    ones :meth:`QueryRouter.classify` reads.
    """
    global _keyword_router
    if _keyword_router is None:
        _keyword_router = QueryRouter(ollama=OllamaClassifier())
    try:
        return RoutingTier.EXPORT_CONTROLLED.value if _keyword_router._keyword_check(text or "") else "any"
    except Exception:  # noqa: BLE001 - a broken term file leaves the caller's own label in force
        return "any"
