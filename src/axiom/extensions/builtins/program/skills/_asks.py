# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The owner ask: "is this still true?", as a structured request.

The freshness invariant (design: "Nothing goes stale") says what cannot
refresh itself gets a clock, and when it runs out the tracker asks. This
module builds that ask. It decides *what* to ask and *of whom*; how the ask
reaches the person (HERALD email with canned and free-text replies, the
"Needs you" queue, chat) is a separate design, so this produces the request
object only, as an ``owner_ask`` finding on each pass.

Two kinds:

- ``still_true`` — an item with no linked work (``evidence_state`` is
  ``no_evidence`` or ``owner_word``), or whose newest evidence is older than
  ``program.owner_ask_after_days`` (default 30), and that nobody has confirmed
  within that time.
- ``done_check`` — the evidence suggests the item may be finished (its program
  issue is closed) but ``done`` needs a person's word that the Done-when is met.

**Reuse, not a new vocabulary.** Each canned answer carries an ``action`` in
the shape the "Needs you" queue already renders (``{label, skill, params}``,
notifications ``needs_you.py``), and the skill is the program's own
``program.item_edit``: answering *is* the ordinary person edit, which records
``delivery_confirmed`` or ``last_confirmed`` and logs through the change log.
An answer that needs words (``drop``, or free text) has no action and
``discuss: true``: it opens the one chat with the ask attached (DC-06), never a
second reply box. Setting delivery is safe to undo, so no confirm card (DC-10).

The ``id`` is stable for one item, one kind and one staleness episode, so a
delivery channel can deduplicate across passes.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from typing import Any

from ._work import confirmed

OWNER_ASK_SCHEMA_ID = "axiom.program.owner_ask/0.1"

#: Days without evidence or a person's word before an item is asked about.
DEFAULT_ASK_AFTER_DAYS = 30

ASK_KINDS = ("still_true", "done_check")

#: The JSON Schema of the request object. Delivery code validates against it.
OWNER_ASK_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": OWNER_ASK_SCHEMA_ID,
    "title": "A program owner ask",
    "type": "object",
    "required": [
        "schema",
        "id",
        "kind",
        "item",
        "owner",
        "question",
        "answers",
        "free_text",
        "context",
        "stale_since",
    ],
    "additionalProperties": False,
    "properties": {
        "schema": {"const": OWNER_ASK_SCHEMA_ID},
        "id": {"type": "string", "pattern": "^ask:[0-9a-f]{16}$"},
        "kind": {"enum": list(ASK_KINDS)},
        "item": {"type": "string"},
        "label": {"type": ["string", "null"]},
        "issue": {"type": ["integer", "string", "null"]},
        "url": {"type": ["string", "null"]},
        "owner": {
            "type": ["string", "null"],
            "description": "the owner principal; null routes to the program deputy",
        },
        "route_to": {
            "type": ["string", "null"],
            "description": "who receives it: the owner, else the deputy",
        },
        "question": {"type": "string", "minLength": 1},
        "answers": {
            "type": "array",
            "minItems": 2,
            "items": {
                "type": "object",
                "required": ["id", "label", "action"],
                "additionalProperties": False,
                "properties": {
                    "id": {"type": "string"},
                    "label": {"type": "string"},
                    "sets": {"type": "object"},
                    "discuss": {"type": "boolean"},
                    "action": {
                        "type": ["object", "null"],
                        "required": ["label", "skill", "params"],
                        "properties": {
                            "label": {"type": "string"},
                            "skill": {"type": "string"},
                            "params": {"type": "object"},
                        },
                    },
                },
            },
        },
        "free_text": {"type": "boolean"},
        "context": {
            "type": "object",
            "properties": {
                "delivery": {"type": ["string", "null"]},
                "evidence_state": {"type": ["string", "null"]},
                "last_seen": {"type": ["string", "null"]},
                "done_when": {"type": ["string", "null"]},
                "evidence": {"type": "array", "items": {"type": "string"}},
            },
        },
        "stale_since": {
            "type": ["string", "null"],
            "description": "when the item crossed the threshold; null when nothing ever vouched for it",
        },
    },
}


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def last_seen(item: dict[str, Any]) -> datetime | None:
    """The newest moment anything vouched for the item: its linked work, an
    edit of its program issue, a person's confirmation, or an answered ask."""
    stamps: list[Any] = []
    tracker = item.get("tracker") if isinstance(item.get("tracker"), dict) else {}
    stamps.append(tracker.get("updated_at"))
    evidence = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
    for entry in evidence.get("work") or []:
        if isinstance(entry, dict):
            stamps.append(entry.get("at"))
    for key in ("delivery_confirmed", "last_confirmed"):
        word = item.get(key)
        if isinstance(word, dict):
            stamps.append(word.get("at"))
    parsed = [p for p in (_parse(s) for s in stamps) if p is not None]
    return max(parsed) if parsed else None


def _ask_id(item_id: str, kind: str, episode: str) -> str:
    return "ask:" + hashlib.sha256(f"{item_id}|{kind}|{episode}".encode()).hexdigest()[:16]


def _edit(item_id: str, label: str, **params: Any) -> dict[str, Any]:
    return {"label": label, "skill": "program.item_edit", "params": {"id": item_id, **params}}


def _answers(item_id: str, kind: str) -> list[dict[str, Any]]:
    done = {
        "id": "done",
        "label": "Done: the Done-when is met",
        "sets": {"delivery": "done"},
        "action": _edit(item_id, "Mark done", delivery="done"),
    }
    drop = {
        "id": "drop",
        "label": "It should be dropped or re-scoped",
        "discuss": True,
        "action": None,
    }
    if kind == "done_check":
        return [
            done,
            {
                "id": "not_yet",
                "label": "Not yet: work remains",
                "sets": {"delivery": "in_progress"},
                "action": _edit(item_id, "Still in progress", delivery="in_progress"),
            },
            drop,
        ]
    return [
        {
            "id": "still_true",
            "label": "Yes, still true as written",
            "sets": {},
            "action": _edit(item_id, "Still true", confirmed=True),
        },
        {
            "id": "not_started",
            "label": "Not started yet",
            "sets": {"delivery": "not_started"},
            "action": _edit(item_id, "Not started", delivery="not_started"),
        },
        {
            "id": "in_progress",
            "label": "Work has started",
            "sets": {"delivery": "in_progress"},
            "action": _edit(item_id, "In progress", delivery="in_progress"),
        },
        done,
        drop,
    ]


def _question(
    item: dict[str, Any], kind: str, *, seen: datetime | None, done_when: str | None
) -> str:
    name = item.get("label") or item.get("id")
    if kind == "done_check":
        met = f' Is "{done_when}" met?' if done_when else " Is its Done-when met?"
        return f"{name}: its program issue is closed and its linked work has landed.{met}"
    since = f"since {_iso(seen)[:10]}" if seen is not None else "yet"
    if item.get("evidence_state") == "owner_word":
        return (
            f"{name}: no code can show this item's progress, so it needs your word. "
            f"Nothing has confirmed it {since}. Is it still true as written, and where does it stand?"
        )
    if item.get("evidence_state") == "no_evidence":
        return (
            f"{name}: no work is linked to this item and nobody has confirmed it {since}. "
            "Is it still true as written, and where does it stand?"
        )
    return f"{name}: nothing new {since}. Is it still true as written, and where does it stand?"


def owner_asks(raw: dict[str, Any], *, now: datetime) -> list[dict[str, Any]]:
    """Every owner ask the program's items call for right now."""
    program = raw.get("program") if isinstance(raw.get("program"), dict) else {}
    after = program.get("owner_ask_after_days")
    after = after if isinstance(after, int) and after > 0 else DEFAULT_ASK_AFTER_DAYS
    deputy = program.get("deputy") if isinstance(program.get("deputy"), str) else None
    tracker_conf = program.get("tracker") if isinstance(program.get("tracker"), dict) else {}
    host, repo = tracker_conf.get("host") or "github.com", tracker_conf.get("repo")
    out: list[dict[str, Any]] = []
    for item in raw.get("schedule") or []:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        if item.get("delivery") == "done" and confirmed(item) is not None:
            continue
        tracker = item.get("tracker") if isinstance(item.get("tracker"), dict) else {}
        done_when = tracker.get("done_when") if isinstance(tracker.get("done_when"), str) else None
        seen = last_seen(item)
        days = (now - seen).days if seen is not None else None

        kind: str | None = None
        episode = ""
        if tracker.get("state") == "closed" and item.get("delivery") != "done":
            kind, episode = "done_check", "closed"
        else:
            stale = days is None or days >= after
            word = (
                item.get("last_confirmed") if isinstance(item.get("last_confirmed"), dict) else None
            )
            word_at = _parse((word or {}).get("at")) or _parse((confirmed(item) or {}).get("at"))
            if word_at is not None and now - word_at < timedelta(days=after):
                stale = False
            if stale and (
                item.get("evidence_state") in ("no_evidence", "owner_word") or seen is not None
            ):
                kind = "still_true"
                episode = _iso(seen) if seen is not None else "never"
        if kind is None:
            continue

        evidence = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
        cites = [
            e["url"] for e in evidence.get("work") or [] if isinstance(e, dict) and e.get("url")
        ][:10]
        issue = item.get("issue")
        owner = item.get("owner") if isinstance(item.get("owner"), str) else None
        out.append(
            {
                "schema": OWNER_ASK_SCHEMA_ID,
                "id": _ask_id(item["id"], kind, episode),
                "kind": kind,
                "item": item["id"],
                "label": item.get("label") if isinstance(item.get("label"), str) else None,
                "issue": issue if isinstance(issue, (int, str)) else None,
                "url": f"https://{host}/{repo}/issues/{issue}"
                if repo and issue is not None
                else None,
                "owner": owner,
                "route_to": owner or deputy,
                "question": _question(item, kind, seen=seen, done_when=done_when),
                "answers": _answers(item["id"], kind),
                "free_text": True,
                "context": {
                    "delivery": item.get("delivery"),
                    "evidence_state": item.get("evidence_state"),
                    "last_seen": _iso(seen) if seen is not None else None,
                    "done_when": done_when,
                    "evidence": cites,
                },
                "stale_since": _iso(seen + timedelta(days=after))
                if seen is not None and kind == "still_true"
                else None,
            }
        )
    return out


def ask_findings(raw: dict[str, Any], *, now: datetime) -> list[dict[str, Any]]:
    """The asks as ``owner_ask`` findings, so they reach the digest and the
    change log (``drift_opened``) like every other finding."""
    return [
        {
            "kind": "owner_ask",
            "subject": ask["item"],
            "detail": ask["question"],
            "owner": ask["owner"],
            "request": ask,
        }
        for ask in owner_asks(raw, now=now)
    ]


__all__ = [
    "ASK_KINDS",
    "DEFAULT_ASK_AFTER_DAYS",
    "OWNER_ASK_SCHEMA",
    "OWNER_ASK_SCHEMA_ID",
    "ask_findings",
    "last_seen",
    "owner_asks",
]
