# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""What a notification about a detected condition carries, and what it becomes.

There is one notification path (ADR-250). A notification that names a
:class:`Cause` (something the system detected: a job that gave up, a feed gone
quiet) passes through HERALD's incident stage, which groups notifications with
one :attr:`Cause.fingerprint` into one :class:`Incident`, tries the declared
remedy, and decides when a person hears about it (ADR-249 D2-D6). A
notification without a cause (a reply, a reminder, a request for approval) is
delivered as written.

Everything a person reads about an incident is written from these fields, never
from raw log text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

Priority = Literal["low", "normal", "high", "urgent"]
IncidentState = Literal["holding", "healing", "healed", "notified", "snoozed", "muted", "resolved"]


@dataclass(frozen=True)
class Unmet:
    """A requirement the failed work needed (ADR-185): what, why, and the fix."""

    id: str
    why: str  # the consequence of doing nothing, in a person's words
    fix: str = ""
    expected: str = ""  # when it may be expected, e.g. "while the source is off for the night"


@dataclass(frozen=True)
class Cause:
    """The detected condition a notification is about.

    Passed as ``notifications.send(..., cause=Cause(...))``. The notification's
    own ``summary``, ``priority`` and ``actor`` say what happened, how much it
    matters and which agent owns it; the cause says what failed and why.
    """

    area: str  # e.g. "data", "schedule", "node"
    kind: str  # e.g. "dispatch_dead_letter", "feed_stale"
    action: str  # the work that failed, e.g. "data.refresh"
    subject: (
        str  # what it was about: a stable key, never dated (a date makes each day a new subject)
    )
    error_class: str  # e.g. "MissingConfiguration", "SkillFailed"
    unmet: tuple[Unmet, ...] = ()
    remedy: str = ""  # a registered capability that may fix it (ADR-249 D3); "" = none declared
    evidence_ref: str = ""  # where the full record lives (log id, receipt id)
    detail: dict[str, Any] = field(default_factory=dict)  # structured extras; never shown raw
    occurred_at: datetime | None = None
    subject_name: str = ""  # what people call the subject; the owner names it (prd-notices §8)
    since: datetime | None = None  # when the condition began, if the owner knows

    @property
    def fingerprint(self) -> str:
        """One cause: area, kind, action, error class and the unmet requirement ids.

        The subject is NOT part of it, so eight subjects failing for one reason
        are one incident."""
        unmet = ",".join(sorted(u.id for u in self.unmet))
        return f"{self.area}.{self.kind}|{self.action}|{self.error_class}|{unmet}"


@dataclass
class Attempt:
    """One remedy run before telling anyone (ADR-249 D3)."""

    remedy: str  # capability name
    at: datetime
    ok: bool
    outcome: str  # one plain sentence


@dataclass
class Incident:
    """One cause, with every subject it affected, and what was done about it."""

    id: str  # "inc-<12 hex>"
    fingerprint: str
    area: str
    kind: str
    action: str
    error_class: str
    priority: Priority
    owner_agent: str  # the notification's actor
    summary: str  # the first notification's summary
    unmet: tuple[Unmet, ...]
    subjects: list[str]  # ordered, unique
    first_seen: datetime
    last_seen: datetime
    occurrences: int
    remedy: str = ""
    state: IncidentState = "holding"
    hold_until: datetime | None = None
    attempts: list[Attempt] = field(default_factory=list)
    evidence_refs: list[str] = field(default_factory=list)
    reopened: int = 0  # times it recurred after being closed
    notified_at: datetime | None = None
    snoozed_until: datetime | None = None
    notes: list[str] = field(default_factory=list)  # "who: note" from person actions
    subject_info: dict[str, dict[str, str]] = field(default_factory=dict)
    """Subject key -> ``{"name": ..., "since": iso}``: what a person reads instead of the key."""
    # What suppression reads (prd-notices NT-SL-3); kept across reopenings unless noted.
    last_sent_at: datetime | None = (
        None  # when a person was last sent it; the cool-down runs from here
    )
    sent_priority: str = ""  # its priority then; a rise since is worse
    handled_by: str = ""  # who has it in hand; cleared when it worsens or reopens
    handled_how: str = ""
    handled_at: datetime | None = None
    quiet_reason: str = ""  # "snoozed" or "expected", while ``snoozed_until`` holds
    explained_by: str = ""  # the incident id of the cause that explains this symptom
    decision: dict[str, str] = field(default_factory=dict)
    """The last send decision: verdict, rule, recipient, tenant, at (NT-A2A-2 reads it)."""


@dataclass(frozen=True)
class Rendered:
    """What a person reads (ADR-249 D4): short, plain, with a link to the record."""

    subject: str  # email subject line, <= 90 chars, no "[HIGH]" prefix, no exception text
    body_text: str  # <= 5 sentences + the action lines
    body_html: str  # the same content as simple HTML
    incident_url: str  # the incident page
    written_by: Literal["model", "template"]


_LEGACY_DATED = re.compile(r"\s+(?:quiet )?since [A-Z][a-z]{2} \d{1,2}$")
_IDENTIFIER = re.compile(
    r"\b[0-9a-f]{32}\b|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f-]{27}\b|^inc-[0-9a-f]+$"
)


def subject_key(subject: str) -> str:
    """The stable key of ``subject``.

    Producers once put the day a condition began into the subject, so the same
    condition became a new subject each day it was reported again (prd-notices
    NT-NM-2). That suffix is dropped here so rows written the old way fold into
    one subject. Remove once no stored incident carries a dated subject.
    """
    return _LEGACY_DATED.sub("", subject or "").strip()


def subject_name(incident: Any, subject: str) -> str:
    """What a person reads for ``subject``: its owner's name for it, else the key,
    unless the key is a bare identifier, which nobody can read (NT-NM-1)."""
    info = (getattr(incident, "subject_info", None) or {}).get(subject) or {}
    name = (info.get("name") or "").strip()
    if name:
        return name
    if _IDENTIFIER.search(subject or ""):
        return "an unnamed item"
    return subject


def subject_names(incident: Any) -> list[str]:
    """Every subject's name, in order, each once."""
    names = [subject_name(incident, s) for s in getattr(incident, "subjects", None) or []]
    return [n for n in dict.fromkeys(names) if n]


def held_since(incident: Any) -> datetime | None:
    """When the condition began: the earliest start its owners reported, else first seen."""
    starts: list[datetime] = []
    for info in (getattr(incident, "subject_info", None) or {}).values():
        raw = (info or {}).get("since")
        if raw:
            try:
                starts.append(datetime.fromisoformat(raw))
            except ValueError:
                continue
    if starts:
        return min(starts)
    return getattr(incident, "first_seen", None)


#: Notes the stage writes when a condition worsens and when it tells a person.
GREW = "@herald: now also affects "
TOLD = "@herald: sent to a person"


def grown_subjects(incident: Any) -> list[str]:
    """Subjects that joined since a person was last told (the HERALD quality PRD §7.1).

    Read from the incident's notes, so any process over the same store agrees."""
    grown: list[str] = []
    for note in getattr(incident, "notes", None) or []:
        if note.startswith(TOLD):
            grown = []
        elif note.startswith(GREW):
            grown.append(note[len(GREW) :])
    return grown


__all__ = [
    "Attempt",
    "Cause",
    "GREW",
    "TOLD",
    "grown_subjects",
    "held_since",
    "subject_key",
    "subject_name",
    "subject_names",
    "Incident",
    "IncidentState",
    "Priority",
    "Rendered",
    "Unmet",
]
