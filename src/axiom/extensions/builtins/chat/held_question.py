# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A question the export-control check held, saved with its conversation until the person decides.

A confident export-control verdict holds a question (ADR-293): nothing is sent to any model until
the person chooses. The choice used to live on the request's ``ChatScope``, which a web chat builds
fresh for every request, so the next request's release found nothing. The hold now lives in the
conversation's own context (``Session.context[HELD_KEY]``), which both the web chat's store and the
terminal's session carry, so a release in a later request finds it.

A hold is single-use (a release takes it) and expires (setting ``chat.held_question.expires_minutes``,
default 30): a question nobody answered within that time is not sent on a stale decision.

Two releases, each a command and a button:

* ``/answer-on-site``: answer the held question on the on-site (local) model; nothing leaves.
* ``/send-to-cloud``: the person has checked it is not controlled; send it as is, once.

``/send-anyway`` and ``/local-only on`` are the older names, kept for one release.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

#: Where the hold is kept in ``Session.context``.
HELD_KEY = "held_question"
#: How many minutes a hold waits for the person's choice.
EXPIRY_SETTING = "chat.held_question.expires_minutes"
DEFAULT_EXPIRY_MINUTES = 30

ON_SITE = "/answer-on-site"
TO_CLOUD = "/send-to-cloud"
#: The older names, deprecated: each does what the new name does.
ALIASES = {"/send-anyway": TO_CLOUD, "/local-only on": ON_SITE}

#: The audit record's ``change`` for each release. ``send_anyway`` keeps the name ADR-293 and the
#: proof-of-public verdict (ADR-304) already use for a held question sent as public.
AUDIT_CHANGE = {ON_SITE: "answer_on_site", TO_CLOUD: "send_anyway"}

#: The two actions a held message offers, in the shape the web chat draws as buttons (appkit
#: ``SuggestedAction``: a ``prompt`` is sent as the person's next message).
SUGGESTED_ACTIONS = (
    {
        "id": "held-question-answer-on-site",
        "label": "Answer with the on-site model",
        "description": "Answer it here, on a model that runs on this site; nothing leaves.",
        "prompt": ON_SITE,
    },
    {
        "id": "held-question-send-to-cloud",
        "label": "Send to the cloud model — I've checked it isn't controlled",
        "description": "Send it as is, once, to a cloud model. The choice is recorded.",
        "prompt": TO_CLOUD,
    },
)

NOTHING_HELD = (
    "Nothing is held, so there is nothing to answer or send. A question is held only when the "
    "export-control check flags it, and then the choices are offered with it."
)


def _now() -> float:
    return time.time()


def _setting(key: str, default: Any = None) -> Any:
    try:
        from axiom.extensions.builtins.settings.store import SettingsStore

        return SettingsStore().get(key, default)
    except Exception:  # noqa: BLE001 - the default is the safe reading
        return default


def expiry_seconds() -> float:
    try:
        minutes = float(_setting(EXPIRY_SETTING, DEFAULT_EXPIRY_MINUTES))
    except (TypeError, ValueError):
        minutes = DEFAULT_EXPIRY_MINUTES
    return max(minutes, 0.0) * 60.0


@dataclass(frozen=True)
class Held:
    text: str
    held_at: float
    basis: str  # "keyword" | "model" | "unchecked"
    term: str = ""
    classifier: str = ""


def basis_of(routing: Any) -> tuple[str, str]:
    """``(basis, term)``: why a verdict held. A keyword hold names its first matched term."""
    if getattr(routing, "basis", "") == "unchecked":
        return "unchecked", ""
    terms = list(getattr(routing, "matched_terms", None) or [])
    if terms or getattr(routing, "keyword_term", None):
        return "keyword", str(getattr(routing, "keyword_term", None) or terms[0])
    return "model", ""


def _context(session: Any) -> dict:
    ctx = getattr(session, "context", None)
    if not isinstance(ctx, dict):
        ctx = {}
        try:
            session.context = ctx
        except Exception:  # noqa: BLE001 - a session without context keeps nothing
            pass
    return ctx


def save(session: Any, text: str, routing: Any) -> Held:
    """Keep ``text`` as this conversation's held question (replacing any earlier one)."""
    basis, term = basis_of(routing)
    held = Held(text=text, held_at=_now(), basis=basis, term=term,
                classifier=str(getattr(routing, "classifier", "") or ""))
    _context(session)[HELD_KEY] = {
        "text": held.text, "held_at": held.held_at, "basis": held.basis,
        "term": held.term, "classifier": held.classifier,
    }
    return held


def peek(session: Any) -> Held | None:
    """The conversation's held question, or None. An expired hold is dropped here."""
    ctx = _context(session)
    raw = ctx.get(HELD_KEY)
    if not isinstance(raw, dict) or not raw.get("text"):
        ctx.pop(HELD_KEY, None)
        return None
    try:
        held_at = float(raw.get("held_at") or 0.0)
    except (TypeError, ValueError):
        held_at = 0.0
    if _now() - held_at > expiry_seconds():
        ctx.pop(HELD_KEY, None)
        return None
    return Held(text=str(raw["text"]), held_at=held_at, basis=str(raw.get("basis") or ""),
                term=str(raw.get("term") or ""), classifier=str(raw.get("classifier") or ""))


def take(session: Any) -> Held | None:
    """Take the held question: it is gone afterwards (single-use)."""
    held = peek(session)
    _context(session).pop(HELD_KEY, None)
    return held


def release_action(line: str) -> str | None:
    """``ON_SITE`` or ``TO_CLOUD`` when ``line`` is a release command (new or old name), else None."""
    words = " ".join(str(line or "").split()).lower()
    if words in (ON_SITE, TO_CLOUD):
        return words
    return ALIASES.get(words)


def message(held: Held) -> str:
    """What the person reads when a question is held: what, why, that nothing was sent, what next."""
    if held.basis == "keyword" and held.term:
        why = f'It contains "{held.term}", a term on this site\'s export-control list.'
    elif held.basis == "unchecked":
        why = (
            "This site checks every question for export-controlled content, and the check could not "
            "decide whether this one is, so it was held to be safe."
        )
    else:
        why = "The export-control check on this site judged that it may be export-controlled."
    minutes = round(expiry_seconds() / 60)
    return (
        f"Your question was held and not sent to any model. {why}\n\n"
        "Choose what to do with it, and it is answered without retyping: answer it with the on-site "
        "model (nothing leaves this site), or send it to the cloud model if you have checked it is not "
        f"controlled. It waits {minutes} minutes. On the keyboard: {ON_SITE} or {TO_CLOUD}."
    )


@dataclass(frozen=True)
class Release:
    """The outcome of a release: the question to answer now, or a sentence when there is none."""

    prompt: str | None
    text: str = ""


def release(scope: Any, action: str, *, source: str = "command") -> Release:
    """Release the conversation's held question by ``action``, audited. One implementation for every
    surface: the terminal's commands and the web chat's buttons both come here.

    ``TO_CLOUD`` marks the question to go as public once (``scope.send_anyway``); ``ON_SITE`` marks
    it to be answered on a local model once (``scope.answer_on_site``). The caller runs the turn.
    """
    held = take(scope.session)
    if held is None:
        return Release(prompt=None, text=NOTHING_HELD)
    if action == TO_CLOUD:
        scope.send_anyway = held.text
    else:
        scope.answer_on_site = held.text
    from .agent import record_mode_change

    record_mode_change(scope, AUDIT_CHANGE[action], getattr(scope, "session_mode", "auto"), source,
                       basis=held.basis)
    return Release(prompt=held.text)


__all__ = [
    "ALIASES", "DEFAULT_EXPIRY_MINUTES", "EXPIRY_SETTING", "HELD_KEY", "Held", "NOTHING_HELD",
    "ON_SITE", "Release", "SUGGESTED_ACTIONS", "TO_CLOUD", "basis_of", "message", "peek",
    "release", "release_action", "save", "take",
]
