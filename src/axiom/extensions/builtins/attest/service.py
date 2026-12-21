# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Draft, present, sign (ADR-142..144).

Software drafts; a person signs. The steps are separate on purpose:

1. :func:`create_draft` records what was proposed and by whom. Software may
   propose, but it may never supply a value the logbook says the person must
   observe.
2. :func:`fill` lets the person the draft is for enter or change values. Each
   field keeps who supplied it.
3. :func:`present` freezes exactly what the person is shown, through which
   modality, rendered by which presenter, and its digest. It expires.
4. :func:`respond` records the person's answer: ``sign``, ``hold`` or ``ask``
   (R21). Every answer is evidence; ``ask`` may carry a correction, which
   yields a fresh presentation.
5. :func:`sign` chains a record for a presentation the person answered
   ``sign``. It refuses unless the content is still what was presented, the
   person is who the draft is for, every modality the logbook requires has
   presented it, their posture meets the type's floor, and they hold one of
   the type's roles. Administration roles never count (ADR-142 rule 8).

Records are chained per (site, logbook) under a row lock on the chain head, so
concurrent signers get a gapless sequence. If the node cannot sign, nothing is
written and the draft stays open.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from axiom.attest.anchor import merkle_root, sign_anchor, verify_anchor
from axiom.attest.canonical import CanonicalError, digest, normalise
from axiom.attest.chain import GENESIS, Signer, VerifyReport, seal, verify_chain
from axiom.infra.principal import PrincipalContext

from . import changes, presenters, registry, signing, store, switches
from .db_models import (
    AttestAnchor,
    AttestDraft,
    AttestGrantUse,
    AttestPresentation,
    AttestRecord,
    AttestResponse,
)
from .logbooks import (
    DEVICE_CLASSES,
    NONE_OPEN,
    PLATFORM_ADMIN_ROLES,
    SIGNING_POSTURES,
    ConfirmPolicy,
    EntryType,
    Logbook,
    LogbookError,
)

RESPONSES = ("sign", "hold", "ask")

#: Why a person supplements a signed entry (unit L2). The words a person reads are the frozen
#: "Correction", "Clarification" and "Addition" (``presenters.REASON_WORDS``).
SUPPLEMENT_REASONS = ("correction", "clarification", "addition")

#: The meaning a supplement signs under, by reason. No meaning is added to the closed vocabulary:
#: a correction says the earlier value was wrong; the other two add to it.
SUPPLEMENT_MEANINGS = {
    "correction": "corrected",
    "clarification": "authored",
    "addition": "authored",
}

#: Record kinds a supplement may point at. Acknowledgements, co-signatures and seals (L3 to L5)
#: are acts on an entry, not entries, so they are not supplemented.
SUPPLEMENTABLE_KINDS = ("statement", "supplement", "import")

#: Record kinds a person may acknowledge (unit L3): the entries, never an act on one.
ACKNOWLEDGEABLE_KINDS = ("statement", "supplement")

#: What a co-signature means (unit L4): the second person puts their authority behind the entry.
COSIGN_MEANING = "approved"


@dataclass(frozen=True)
class SigningRules:
    """What a draft asks of the person and device who sign it, named once per kind (unit L3).

    A statement or supplement takes them from its entry type. An acknowledgement takes the
    union of the log's roles, the log's posture floor, no freshness window, every device class
    (a phone may acknowledge) and no presence rule. ``grants.mint`` and :func:`sign` read these
    and nothing else, so a later kind adds a row to :func:`rules_for` and changes neither."""

    roles: tuple[str, ...]
    posture: str
    fresh_within_seconds: int | None
    sign_devices: tuple[str, ...]
    presence: str | None
    #: what the rules describe, for refusals: ``demo_log.ROUND_CHECK`` or ``demo_log (acknowledge)``
    what: str


def cosign_roles(site_id: str, decl: Any) -> tuple[str, ...]:
    """The roles that co-sign at ``site_id`` (#1815): the declared roles, narrowed by the site's
    value at ``decl.roles_key`` when it sets one. The site's list is intersected with the
    declared roles in their order, so it never adds one; a list naming none of them leaves no
    one who may co-sign, so a misconfigured site fails closed."""
    if decl.roles_key is None:
        return decl.roles
    from . import site_settings

    value = site_settings.value(site_id, decl.roles_key, None)
    if value is None:
        return decl.roles
    wanted = {str(r) for r in value} if isinstance(value, (list, tuple)) else {str(value)}
    return tuple(r for r in decl.roles if r in wanted and r not in PLATFORM_ADMIN_ROLES)


def _rules(d: Any, logbook: Logbook, et: EntryType | None) -> SigningRules:
    kind = _kind(d)
    if kind == "tombstone":
        # A tombstone is signed by a role the log's retention declares for it (unit LD-6);
        # administration roles were refused at load and confer nothing at signing (ADR-142 rule 8).
        rule = logbook.retention_rule
        if rule is None or not rule.tombstone_by:
            raise AttestRefused(f"{logbook.id} declares no retention rule that removes content")
        return SigningRules(
            roles=rule.tombstone_by,
            posture=logbook.posture,
            fresh_within_seconds=None,
            sign_devices=tuple(c for c in DEVICE_CLASSES if c != "phone"),
            presence=None,
            what=f"{logbook.id} (tombstone)",
        )
    if kind == "seal":
        if logbook.seal is None:
            raise AttestRefused(f"{logbook.id} declares no seal")
        return SigningRules(
            roles=logbook.seal.by_roles,
            posture=logbook.seal.posture,
            fresh_within_seconds=logbook.seal.fresh_within_seconds,
            sign_devices=tuple(c for c in DEVICE_CLASSES if c != "phone"),
            presence=None,
            what=f"{logbook.id} (seal)",
        )
    if et is None and kind == "supplement":
        # A supplement to an import that names no type (#1804): anyone who holds a role in the
        # log, at the log's floor, on any device but a phone.
        return SigningRules(
            roles=tuple(dict.fromkeys(r for t in logbook.types for r in t.roles)),
            posture=logbook.posture,
            fresh_within_seconds=None,
            sign_devices=tuple(c for c in DEVICE_CLASSES if c != "phone"),
            presence=None,
            what=f"{logbook.id} (supplement to an import)",
        )
    if et is None:
        raise AttestRefused(f"{logbook.id}: a {kind} needs an entry type")
    if kind == "cosign" and et.cosign is not None:
        # A co-signature is the declared second person's: their roles, their assurance, the
        # type's devices minus a phone (a phone acknowledges; it does not countersign) and the
        # type's presence rule.
        return SigningRules(
            roles=cosign_roles(d.site_id, et.cosign),
            posture=et.cosign.posture,
            fresh_within_seconds=et.cosign.fresh_within_seconds,
            sign_devices=tuple(c for c in et.sign_devices if c != "phone"),
            presence=et.presence,
            what=f"{d.logbook}.{d.entry_type} (co-sign)",
        )
    if kind == "ack":
        roles = tuple(dict.fromkeys(r for t in logbook.types for r in t.roles))
        return SigningRules(
            roles=roles,
            posture=logbook.posture,
            fresh_within_seconds=None,
            sign_devices=DEVICE_CLASSES,
            presence=None,
            what=f"{logbook.id} (acknowledge)",
        )
    return SigningRules(
        roles=et.roles,
        posture=et.posture,
        fresh_within_seconds=et.fresh_within_seconds,
        sign_devices=et.sign_devices,
        presence=et.presence,
        what=f"{d.logbook}.{d.entry_type}",
    )


def rules_for(draft_id: str) -> SigningRules:
    """The signing rules of one draft, by its kind."""
    with store.session_scope() as s:
        d = _load_draft(s, draft_id)
        _, et = _entry_type(d.logbook, d.entry_type)
        return _rules(d, registry.get(d.logbook), et)


class AttestRefused(ValueError):
    """The request would record something that is not a person's act."""


class NothingToClose(AttestRefused):
    """A clock period has nothing to close out (Log views design 2026-11-13, change 29): it holds
    no entry, or it is closed out already. ``facts`` says so in parts a page names: ``period`` (the
    last that ended), ``sealed`` (``{seq, by, at}`` of the close-out, or None) and ``next`` (the
    period running now, or None)."""

    def __init__(self, message: str, facts: dict[str, Any]) -> None:
        super().__init__(message)
        self.facts = facts


@dataclass(frozen=True)
class Signatory:
    """The person responding. ``roles`` come from the site's role source,
    never from the person's own say-so."""

    principal: PrincipalContext
    roles: tuple[str, ...]
    display: str = ""


@dataclass(frozen=True)
class Presentation:
    presentation_id: str
    digest: str
    rendered: str  # the card density; what a CLI prints
    statement: dict[str, Any]
    modality: str = "cli"
    presenter: str = ""
    forms: dict[str, str] | None = None
    speakable: str = ""
    expires_at: datetime | None = None
    #: Change since the previous signed value of each entered number (unit L7), computed after
    #: the person's values are in the draft; also appended to the card and page text. Never part
    #: of the statement or its digest.
    changes: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class Response:
    response_id: str
    presentation_id: str
    answer: str
    via: str
    next_presentation: Presentation | None = None


@dataclass(frozen=True)
class SignResult:
    status: str
    record: dict[str, Any] | None = None
    #: The site anchor written after a seal (unit L5), else None.
    anchor: dict[str, Any] | None = None
    #: Why the seal's receipt on the action ledger was not written (#1992), else None.
    receipt_error: str | None = None


def _now() -> datetime:
    return datetime.now(UTC)


def _entry_type(logbook_id: str, type_id: str) -> tuple[str, EntryType | None]:
    """The logbook's version and the entry type, or None for an empty type id: a seal (unit L5)
    belongs to the log, not to a type. Every draft, presentation and signature reads it, so a
    shift log while shift logs are off is refused here, in words (:mod:`.switches`)."""
    if registry.switched_off(logbook_id):
        raise AttestRefused(switches.SHIFT_LOGS_OFF)
    try:
        logbook = registry.get(logbook_id)
        return logbook.version, (logbook.type(type_id) if type_id else None)
    except LogbookError as exc:
        raise AttestRefused(str(exc)) from None


def _confirm(et: EntryType | None) -> ConfirmPolicy:
    return et.confirm if et is not None else ConfirmPolicy()


def _check_fields(et: EntryType, fields: dict[str, Any]) -> None:
    known = {f.id for f in et.fields}
    unknown = sorted(set(fields) - known)
    if unknown:
        raise AttestRefused(f"{et.logbook_id}.{et.id}: unknown field {unknown}")


def _readings(et: EntryType, site_id: str, fields: dict[str, Any]) -> dict[str, Any]:
    """Check and complete every ``readings`` value against its instruments.

    A reading may be entered as ``"950"`` or ``{"value": "950", "unit": "kW"}``.
    It is stored as ``{"value", "unit", "uncertainty"}``: the value exactly as
    entered (a decimal string, never a float), the instrument's unit (a
    different unit is refused, not converted) and the instrument's declared
    uncertainty, or ``{"kind": "unquantified"}``.
    """
    from decimal import Decimal, InvalidOperation

    from . import field_sources

    out = dict(fields)
    for f in et.fields:
        if f.type != "readings" or f.id not in fields:
            continue
        raw = fields[f.id]
        if not isinstance(raw, dict):
            raise AttestRefused(f"{f.id}: readings are given per instrument, as a mapping")
        if not f.from_site:
            raise AttestRefused(f"{et.logbook_id}.{et.id}.{f.id}: readings need a from_site source")
        try:
            known = {i.id: i for i in field_sources.resolve(f.from_site, site_id)}
        except LookupError as exc:
            raise AttestRefused(str(exc)) from None
        clean: dict[str, Any] = {}
        for inst_id, entry in raw.items():
            inst = known.get(inst_id)
            if inst is None:
                raise AttestRefused(
                    f"{f.id}: {inst_id!r} is not an instrument at {site_id} "
                    f"(known: {sorted(known)})"
                )
            if isinstance(entry, dict) and "not_taken" in entry:
                # Recorded as not taken (#1809): its own value, with a reason, never an empty one.
                if not f.allow_not_taken or entry.get("not_taken") is not True:
                    raise AttestRefused(
                        f"{f.id}.{inst_id}: {et.logbook_id}.{et.id} does not allow a reading "
                        "to be recorded as not taken"
                    )
                reason = entry.get("reason")
                if not isinstance(reason, str) or not reason.strip() or set(entry) - {
                    "not_taken", "reason", "unit"
                }:
                    raise AttestRefused(
                        f"{f.id}.{inst_id}: a reading not taken is {{not_taken: true, reason}}, "
                        "with the reason given"
                    )
                clean[inst_id] = {"not_taken": True, "reason": reason.strip(), "unit": inst.unit}
                continue
            value, unit = (
                (entry.get("value"), entry.get("unit"))
                if isinstance(entry, dict)
                else (entry, None)
            )
            if not isinstance(value, str):
                raise AttestRefused(
                    f"{f.id}.{inst_id}: enter the value as a decimal string, as read"
                )
            try:
                if not Decimal(value).is_finite():
                    raise InvalidOperation
            except InvalidOperation:
                raise AttestRefused(
                    f"{f.id}.{inst_id}: {value!r} is not a decimal reading"
                ) from None
            converted = None
            if unit is not None and unit != inst.unit:
                from .logbooks import convert_value

                converted = convert_value(f, value, unit, inst.unit)
                if converted is None:
                    raise AttestRefused(
                        f"{f.id}.{inst_id}: unit {unit!r} is not the instrument's unit "
                        f"{inst.unit!r}, and the log declares no convert from {unit!r} to it"
                    )
            clean[inst_id] = {
                "value": value,
                "unit": unit if converted else inst.unit,
                "uncertainty": dict(inst.uncertainty)
                if inst.uncertainty
                else {"kind": "unquantified"},
            }
            if converted:
                # Kept as entered; the converted value beside it (#1801).
                clean[inst_id]["converted"] = converted
        out[f.id] = clean
    return out


def _check_obligation_refs(
    et: EntryType, site_id: str, logbook: str, fields: dict[str, Any]
) -> None:
    """An ``obligation_ref`` field names a missed obligation event of this log at this site."""
    refs = [f for f in et.fields if f.type == "obligation_ref" and fields.get(f.id) not in (None, "")]
    if not refs:
        return
    from . import obligations

    misses = {e["event_id"] for e in obligations.events(site_id, logbook) if e["state"] == "missed"}
    for f in refs:
        if fields[f.id] not in misses:
            raise AttestRefused(
                f"{f.id}: {fields[f.id]!r} is not a miss of {logbook} at {site_id}"
            )


def _missing_readings(et: EntryType, site_id: str, fields: dict[str, Any]) -> list[str]:
    from . import field_sources

    missing: list[str] = []
    for f in et.fields:
        if f.type == "readings" and f.required and f.from_site:
            have = fields.get(f.id) or {}
            try:
                want = [i.id for i in field_sources.resolve(f.from_site, site_id)]
            except LookupError:
                continue
            missing += [f"{f.id}.{i}" for i in want if i not in have]
    return missing


def _normalised(value: dict[str, Any]) -> dict[str, Any]:
    try:
        return normalise(value)
    except CanonicalError as exc:
        raise AttestRefused(f"content cannot be signed: {exc}") from None


# -- drafts ------------------------------------------------------------------


def create_draft(
    *,
    site_id: str,
    logbook: str,
    entry_type: str,
    meaning: str,
    content: dict[str, Any],
    origin: str,
    for_principal: str,
    kind: str = "statement",
    target: str | None = None,
    reason: str | None = None,
    subjects: list[dict[str, Any]] | None = None,
    occurred_at: datetime | str | None = None,
) -> str:
    """Record a proposal for ``for_principal`` to sign. Returns the draft id.

    ``occurred_at`` is when the person says the entry happened, if earlier than its signing
    (#1813): not in the future, not before the open interval the type belongs inside, and never
    from software for a type with an observed field. The record keeps it beside the server's
    ``recorded_at``.

    ``origin`` is ``"human"`` when the person typed it, otherwise who proposed
    it (``agent:<id>``, ``integration:<ext>``, ``rule``).

    ``kind``, ``target`` and ``reason`` make the draft an action on another record (unit L2);
    each kind has its own ``create_<kind>_draft`` that checks the target and calls this. For an
    action, ``entry_type`` is the target entry's type, which decides who may sign it and how,
    and ``meaning`` comes from the action, not from the type's list."""
    if meaning == "imported":
        raise AttestRefused(
            "the meaning 'imported' is carried only by an import record (ADR-262); nothing "
            "signed here can carry it"
        )
    if kind == "ack":
        switches.refuse_acks()
    version, et = _entry_type(logbook, entry_type)
    if not registry.get(logbook).signed:
        raise AttestRefused(
            f"{logbook} is a plain log: a person writes its entries in one step, with no draft "
            "or signature (record_entry)"
        )
    if et is None and kind not in ("seal", "supplement", "tombstone"):
        raise AttestRefused(f"{logbook}: a {kind} needs an entry type")
    if kind == "statement" and meaning not in et.meanings:
        raise AttestRefused(f"{logbook}.{entry_type} cannot carry meaning {meaning!r}")
    if not isinstance(content, dict) or not isinstance(content.get("fields", {}), dict):
        raise AttestRefused("content is {title, body?, fields}")
    fields = dict(content.get("fields") or {})
    if et is not None:
        _check_fields(et, fields)
        if origin != "human":
            offered = sorted(f.id for f in et.fields if f.observe and f.id in fields)
            if offered:
                raise AttestRefused(
                    f"{origin} offered {offered}; the logbook marks them observe, so only "
                    "the person may enter them (ADR-144)"
                )
        fields = _readings(et, site_id, fields)
        _check_obligation_refs(et, site_id, logbook, fields)
    subjects = _check_subjects(subjects)
    when = _check_occurred_at(occurred_at, et, site_id, logbook, origin)
    supplier = for_principal if origin == "human" else origin
    draft_id = str(uuid.uuid4())
    with store.session_scope() as s:
        s.add(
            AttestDraft(
                draft_id=draft_id,
                site_id=site_id,
                logbook=logbook,
                entry_type=entry_type,
                meaning=meaning,
                content=_normalised({**content, "fields": fields}),
                provenance={k: supplier for k in fields},
                origin=origin,
                for_principal=for_principal,
                status="open",
                created_at=_now(),
                kind=kind,
                target=target,
                reason=reason,
                subjects=subjects,
                occurred_at=when,
            )
        )
        s.commit()
    return draft_id


def parse_occurred_at(value: Any) -> datetime | None:
    """An ISO 8601 time as a person or a surface gives it; a naive time is UTC. None for none."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        when = value
    else:
        try:
            when = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except ValueError:
            raise AttestRefused(f"occurred_at {value!r} is not an ISO 8601 time") from None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _check_occurred_at(
    value: Any, et: EntryType | None, site_id: str, logbook: str, origin: str
) -> datetime | None:
    when = parse_occurred_at(value)
    if when is None:
        return None
    if et is not None and origin != "human" and any(f.observe for f in et.fields):
        raise AttestRefused(
            f"{origin} may not say when {logbook}.{et.id} happened; the person observes it"
        )
    if when > _now():
        raise AttestRefused(f"occurred_at {when.isoformat()} is in the future")
    rule = et.requires_interval if et is not None else None
    if rule and rule != NONE_OPEN:
        from . import intervals

        held = intervals.open_interval(site_id, logbook, rule)
        if held is not None and when < held["opened_at"]:
            raise AttestRefused(
                f"occurred_at {when.isoformat()} is before {rule} {held['number']} opened "
                f"({held['opened_at'].isoformat()})"
            )
    return when


#: The subject kinds a record may name, and the PROV roles a subject may carry (units X3 and X4,
#: Axiom #1732). A subject is ``{kind, value, role?}``: an action id; an artifact by its content
#: digest (``sha256:<64 hex>``); a named, versioned reference (``<name>@<version>``); a run id.
SUBJECT_KINDS = ("action", "artifact", "ref", "run")
SUBJECT_ROLES = ("used", "generated", "derived_from", "attributed_to")
_SUBJECT_VALUE = {
    "artifact": re.compile(r"^sha256:[0-9a-f]{64}$"),
    "ref": re.compile(r"^[^\s@]+@[^\s@]+$"),
}


def _check_subjects(subjects: Any) -> list[dict[str, Any]] | None:
    """The subjects as stored, or None for none; refuses a malformed one with the admitted list."""
    if not subjects:
        return None
    if not isinstance(subjects, list):
        raise AttestRefused("subjects is a list of {kind, value, role?}")
    out = []
    for sub in subjects:
        if not isinstance(sub, dict) or set(sub) - {"kind", "value", "role"}:
            raise AttestRefused("a subject is {kind, value, role?}")
        if sub.get("kind") not in SUBJECT_KINDS:
            raise AttestRefused(f"subject kind {sub.get('kind')!r} is not one of {list(SUBJECT_KINDS)}")
        if not isinstance(sub.get("value"), str) or not sub["value"]:
            raise AttestRefused("a subject needs a value")
        shape = _SUBJECT_VALUE.get(sub["kind"])
        if shape is not None and not shape.match(sub["value"]):
            raise AttestRefused(
                f"a {sub['kind']} subject is "
                + ("sha256:<64 hex>" if sub["kind"] == "artifact" else "<name>@<version>")
            )
        if "role" in sub and sub["role"] not in SUBJECT_ROLES:
            raise AttestRefused(f"subject role {sub['role']!r} is not one of {list(SUBJECT_ROLES)}")
        out.append({k: sub[k] for k in ("kind", "value", "role") if k in sub})
    return out


def _root_type(s: Any, row: AttestRecord) -> str:
    """The entry type of the statement at the root of ``row``'s thread."""
    seen = set()
    while row.kind not in ("statement", "import"):
        if row.target is None or row.attestation_id in seen:
            raise AttestRefused(f"record {row.attestation_id} has no statement at its root")
        seen.add(row.attestation_id)
        row = s.get(AttestRecord, row.target)
        if row is None:
            raise AttestRefused("a record in the thread is missing")
    if row.kind == "import":
        # An import may name no type (#1804); "" asks for the log-wide rules (``_rules``).
        return row.entry_type or ""
    if not row.entry_type:
        raise AttestRefused(f"record {row.attestation_id} has no entry type")
    return row.entry_type


def _acknowledged_by(s: Any, target: str, principal: str) -> AttestRecord | None:
    return s.execute(
        select(AttestRecord)
        .where(
            AttestRecord.kind == "ack",
            AttestRecord.target == target,
            AttestRecord.signer == principal,
        )
        .limit(1)
    ).scalar_one_or_none()


def create_ack_draft(
    *,
    site_id: str,
    target: str,
    origin: str,
    for_principal: str,
    logbook: str | None = None,
) -> str:
    """A draft by which ``for_principal`` acknowledges the signed record ``target``: "I have seen
    this and it stands" (unit L3). Refuses a target that does not exist at ``site_id`` (or in
    ``logbook`` when named), a target that is not an entry, the signer's own entry, and a second
    acknowledgement by the same person. Who may sign it is :func:`rules_for`'s ``ack`` row.
    Refused while log acknowledgements are off (:mod:`.switches`)."""
    switches.refuse_acks()
    with store.session_scope() as s:
        row = s.get(AttestRecord, target) if isinstance(target, str) and target else None
        if row is None or row.site_id != site_id or (logbook and row.logbook != logbook):
            raise AttestRefused(f"no record {target} in {logbook or 'this log'} at {site_id}")
        if row.kind not in ACKNOWLEDGEABLE_KINDS:
            raise AttestRefused(
                f"record {target} is a {row.kind}; it cannot be acknowledged, only an entry can"
            )
        if row.signer == for_principal:
            raise AttestRefused(
                f"{for_principal} signed record {target}; a signature already stands behind "
                "your own entry, so it is not acknowledged"
            )
        earlier = _acknowledged_by(s, target, for_principal)
        if earlier is not None:
            raise AttestRefused(f"record {target} is already acknowledged by you at #{earlier.seq}")
        entry_type = _root_type(s, row)
        the_logbook = row.logbook
        title = str((row.record.get("content") or {}).get("title") or f"#{row.seq}")
    return create_draft(
        site_id=site_id,
        logbook=the_logbook,
        entry_type=entry_type,
        meaning="acknowledged",
        content={"title": f"Acknowledged: {title}", "fields": {}},
        origin=origin,
        for_principal=for_principal,
        kind="ack",
        target=target,
    )


def _same_principal(named: str, handle: str, site_id: str) -> bool:
    """Whether the handle an entry names is ``handle``: ``@name:context``, or ``@name`` (or a bare
    ``name``) read in the site's own context."""
    value = named.strip()
    if not value:
        return False
    if not value.startswith("@"):
        value = "@" + value
    if ":" not in value:
        value = f"{value}:{site_id}"
    return value == handle


def _check_party(et: EntryType, row: AttestRecord, handle: str) -> None:
    """A type whose co-signature names its ``party`` (#1807) is co-signed by that person only."""
    party = et.cosign.party if et.cosign else None
    if party is None:
        return
    fields = (row.record.get("content") or {}).get("fields") or {}
    named = fields.get(party)
    if not isinstance(named, str) or not named.strip():
        raise AttestRefused(
            f"record {row.attestation_id} names no {party} party, so nobody may co-sign it"
        )
    if not _same_principal(named, handle, row.site_id):
        raise AttestRefused(
            f"record {row.attestation_id} is co-signed by its {party} party, {named.strip()}; "
            f"{handle} is not that party"
        )


def _cosigned(s: Any, target: str) -> AttestRecord | None:
    return s.execute(
        select(AttestRecord)
        .where(AttestRecord.kind == "cosign", AttestRecord.target == target)
        .limit(1)
    ).scalar_one_or_none()


def create_cosign_draft(
    *,
    site_id: str,
    target: str,
    origin: str,
    for_principal: str,
    logbook: str | None = None,
) -> str:
    """A draft by which ``for_principal`` co-signs the statement ``target`` (unit L4). Refuses a
    target that does not exist at ``site_id`` (or in ``logbook`` when named), one that is not a
    statement, one whose type declares no ``cosign``, the signer's own entry, and a second
    co-signature. Who may sign it, and how fresh their sign-in must be, is :func:`rules_for`'s
    ``cosign`` row."""
    with store.session_scope() as s:
        row = s.get(AttestRecord, target) if isinstance(target, str) and target else None
        if row is None or row.site_id != site_id or (logbook and row.logbook != logbook):
            raise AttestRefused(f"no record {target} in {logbook or 'this log'} at {site_id}")
        if row.kind != "statement":
            raise AttestRefused(
                f"record {target} is a {row.kind}; it cannot be co-signed, only an entry can"
            )
        _, et = _entry_type(row.logbook, row.entry_type or "")
        if et.cosign is None:
            raise AttestRefused(
                f"{row.logbook}.{et.id} declares no co-signature; record {target} needs none"
            )
        if row.signer == for_principal:
            raise AttestRefused(
                f"{for_principal} signed record {target}; a co-signature is a second person's, "
                "so your own entry is not co-signed by you"
            )
        _check_party(et, row, for_principal)
        earlier = _cosigned(s, target)
        if earlier is not None:
            raise AttestRefused(
                f"record {target} is already co-signed by {earlier.signer} at #{earlier.seq}"
            )
        the_logbook = row.logbook
        entry_type = row.entry_type
        title = str((row.record.get("content") or {}).get("title") or f"#{row.seq}")
    return create_draft(
        site_id=site_id,
        logbook=the_logbook,
        entry_type=entry_type,
        meaning=COSIGN_MEANING,
        content={"title": f"Co-signed: {title}", "fields": {}},
        origin=origin,
        for_principal=for_principal,
        kind="cosign",
        target=target,
    )


# -- seals (unit L5) ------------------------------------------------------------------


def _seal_records(s: Any, site_id: str, logbook: str) -> list[dict[str, Any]]:
    return list(
        s.execute(
            select(AttestRecord.record)
            .where(
                AttestRecord.site_id == site_id,
                AttestRecord.logbook == logbook,
                AttestRecord.kind == "seal",
            )
            .order_by(AttestRecord.seq)
        ).scalars()
    )


def _sealed_span(rec: dict[str, Any]) -> tuple[int, int]:
    """What a seal record closes: its covered range, and its own position, which the next
    period starts after."""
    c = (rec.get("content") or {}).get("seal", {}).get("covers") or {}
    return int(c.get("from_seq", rec["seq"])), max(int(c.get("to_seq", 0)), int(rec["seq"]))


def _overlapping_seal(s: Any, site_id: str, logbook: str, from_seq: int, to_seq: int) -> int | None:
    """The sequence number of an earlier seal whose span overlaps, or None."""
    for rec in _seal_records(s, site_id, logbook):
        lo, hi = _sealed_span(rec)
        if lo <= to_seq and from_seq <= hi:
            return int(rec["seq"])
    return None


def _record_at(s: Any, site_id: str, logbook: str, seq: int) -> AttestRecord | None:
    return s.execute(
        select(AttestRecord).where(
            AttestRecord.site_id == site_id, AttestRecord.logbook == logbook, AttestRecord.seq == seq
        )
    ).scalar_one_or_none()


def _seq_of(s: Any, attestation_id: str) -> int | None:
    row = s.get(AttestRecord, attestation_id)
    return None if row is None else int(row.seq)


def _seal_scope(
    s: Any, site_id: str, logbook: Logbook, boundary: str | None, from_seq: Any, to_seq: Any
) -> tuple[str, dict[str, Any], dict[str, Any] | None]:
    """``(boundary, covers, interval)`` for the period to seal, or a refusal that says why."""
    if logbook.seal is None:
        raise AttestRefused(f"{logbook.id} declares no seal, so it has no close-out")
    boundary = boundary or logbook.seal.boundary
    kinds = sorted(logbook.intervals) + sorted(logbook.periods)
    if boundary != "range" and boundary not in kinds:
        raise AttestRefused(
            f"boundary {boundary!r} names no interval or period of {logbook.id}; seal a declared "
            f"one ({', '.join(kinds) or 'none declared'}) or a range"
        )
    head = s.execute(
        text("SELECT seq FROM attest_chain_heads WHERE site_id = :site AND logbook = :logbook"),
        {"site": site_id, "logbook": logbook.id},
    ).scalar()
    head_seq = int(head or 0)
    interval: dict[str, Any] | None = None
    period: dict[str, Any] | None = None
    if boundary in logbook.periods:
        # A clock period (#1806): the last one that ended, by the site's clock, and the records
        # chained inside it.
        from . import periods

        decl = logbook.periods[boundary]
        try:
            start, end = periods.last_ended(site_id, decl, _now())
        except periods.PeriodError as exc:
            raise AttestRefused(str(exc)) from None
        span = s.execute(
            text(
                "SELECT min(seq), max(seq) FROM attest_records WHERE site_id = :site AND "
                "logbook = :logbook AND recorded_at >= :start AND recorded_at < :end"
            ),
            {"site": site_id, "logbook": logbook.id, "start": start, "end": end},
        ).one()
        period = periods.describe(decl, start, end, site_id)
        if span[0] is None:
            raise NothingToClose(
                f"nothing to seal: no record was made in the {boundary} that ended at {end.isoformat()}",
                _nothing_facts(s, site_id, logbook.id, decl, period, None),
            )
        lo, hi = int(span[0]), int(span[1])
        earlier = _overlapping_seal(s, site_id, logbook.id, lo, hi)
        if earlier is not None:
            raise NothingToClose(
                f"#{lo} to #{hi} is already sealed by #{earlier}",
                _nothing_facts(s, site_id, logbook.id, decl, period, earlier),
            )
    elif boundary == "range":
        if from_seq is None or to_seq is None:
            raise AttestRefused("a range seal names from_seq and to_seq")
        lo, hi = int(from_seq), int(to_seq)
        if lo < 1 or hi < lo:
            raise AttestRefused(f"#{lo} to #{hi} is an empty range")
        if hi > head_seq:
            raise AttestRefused(f"#{hi} is past the chain head (#{head_seq})")
    else:
        # A period named by an interval covers everything since the last close-out, up to the
        # chain head now: the entries of the latest interval of that kind and every act on them.
        row = s.execute(
            text(
                "SELECT number, opened_by, closed_by, closed_at FROM attest_intervals WHERE "
                "site_id = :site AND logbook = :logbook AND kind = :kind ORDER BY number DESC LIMIT 1"
            ),
            {"site": site_id, "logbook": logbook.id, "kind": boundary},
        ).one_or_none()
        if row is None:
            raise AttestRefused(f"no {boundary} to seal at {site_id}; no record has opened one")
        sealed_to, last_seal = 0, None
        for rec in _seal_records(s, site_id, logbook.id):
            _, hi_sealed = _sealed_span(rec)
            if hi_sealed > sealed_to:
                sealed_to, last_seal = hi_sealed, int(rec["seq"])
        lo, hi = sealed_to + 1, head_seq
        if hi < lo:
            raise AttestRefused(
                f"nothing to seal: everything up to #{sealed_to} is already sealed by #{last_seal}"
            )
        interval = {"kind": boundary, "number": int(row.number), "open": row.closed_at is None}
    earlier = _overlapping_seal(s, site_id, logbook.id, lo, hi)
    if earlier is not None:
        raise AttestRefused(f"#{lo} to #{hi} is already sealed by #{earlier}")
    head_row = _record_at(s, site_id, logbook.id, hi)
    if head_row is None:
        raise AttestRefused(f"no record at #{hi} in {logbook.id} at {site_id}")
    covers = {"from_seq": lo, "to_seq": hi, "head_seq": hi, "head_digest": head_row.digest}
    if period is not None:
        covers["period"] = period
    return boundary, covers, interval


def _nothing_facts(
    s: Any, site_id: str, logbook: str, decl: Any, period: dict[str, Any], sealed_seq: int | None
) -> dict[str, Any]:
    """What a page says when a clock period has nothing to close (change 29): the close-out that
    covers it, by the signer's name and the time in the site's zone, and the period running now."""
    from . import periods

    sealed = None
    if sealed_seq is not None:
        row = _record_at(s, site_id, logbook, sealed_seq)
        rec = (row.record if row is not None else None) or {}
        at = None
        if row is not None:
            try:
                at = row.recorded_at.astimezone(periods.site_zone(site_id)).isoformat()
            except periods.PeriodError:
                at = row.recorded_at.isoformat()
        sealed = {"seq": sealed_seq, "by": (rec.get("signer") or {}).get("display") or "", "at": at}
    try:
        start, end = periods.running(site_id, decl, _now())
        nxt: dict[str, Any] | None = periods.describe(decl, start, end, site_id)
    except periods.PeriodError:
        nxt = None
    return {"period": period, "sealed": sealed, "next": nxt}


def unsealed_periods(
    site_id: str, logbook: str, *, viewer: str, state_dir: Any = None, now: datetime | None = None
) -> list[dict[str, Any]]:
    """The clock periods of ``logbook`` that ended, are past their grace window, hold records and
    are not sealed: each ``{state: "not_closed", period, action}`` (#1806). Only a person who
    may seal the log sees them; for anyone else the list is empty."""
    from . import periods
    from .roles import roles_for

    book = registry.get(logbook)
    if book.seal is None or not book.periods:
        return []
    if not set(roles_for(viewer, site_id, state_dir=state_dir)) & set(book.seal.by_roles):
        return []
    moment = now or _now()
    out: list[dict[str, Any]] = []
    with store.session_scope() as s:
        for name, decl in book.periods.items():
            try:
                start, end = periods.last_ended(site_id, decl, moment)
            except periods.PeriodError:
                continue
            if moment < end + periods.grace(site_id, decl):
                continue
            try:
                _seal_scope(s, site_id, book, name, None, None)
            except AttestRefused:
                continue  # nothing in it, or already sealed
            out.append({"state": "not_closed", "period": periods.describe(decl, start, end, site_id),
                        "action": {"seal": {"boundary": name}}})  # fmt: skip
    return out


def _in_words(code: str | None) -> str:
    """A declared id in words, sentence case: ``CHECK`` is "Check", ``check_cadence`` "Check cadence"."""
    words = str(code or "").replace("_", " ").strip().lower()
    return words[:1].upper() + words[1:]


def _open_items(
    s: Any, site_id: str, logbook: Logbook, covers: dict[str, Any], interval: dict[str, Any] | None,
    *, for_draft: Any = None,
) -> list[dict[str, Any]]:
    """What is still open in the period: each ``{kind, ref, summary}`` (design note L5, §3), with the
    parts a page names it by (Log views design 2026-11-13, change 27): an entry's ``seq`` and
    ``title`` (its own title, else its type in words), a draft's ``type``, ``for`` and ``at``. The
    ``summary`` a close-out records reads in words: no type code and no handle."""
    lo, hi = covers["from_seq"], covers["to_seq"]
    items: list[dict[str, Any]] = []

    def entry_title(b: dict[str, Any]) -> str:
        return b.get("title") or _in_words(b.get("entry_type") or b.get("kind"))

    for b in pending_cosigns(site_id, logbook.id):
        if lo <= b["seq"] <= hi:
            title = entry_title(b)
            items.append({
                "kind": "pending_cosign", "ref": b["attestation_id"], "seq": b["seq"], "title": title,
                "cosign_roles": list(b["cosign_roles"]),
                "summary": f"#{b['seq']} {title} waits for a co-signature",
            })  # fmt: skip
    for b in unacknowledged(site_id, logbook.id, since_seq=lo) if switches.acks_on() else ():
        if b["seq"] <= hi:
            title = entry_title(b)
            items.append({
                "kind": "unacknowledged", "ref": b["attestation_id"], "seq": b["seq"], "title": title,
                "summary": f"#{b['seq']} {title} is not yet acknowledged",
            })  # fmt: skip
    from . import obligations as obligations_mod

    last: dict[tuple[str, int], dict[str, Any]] = {}
    for ev in obligations_mod.events(site_id, logbook.id):
        if ev["state"] in ("missed", "met"):
            last[(ev["obligation"], int(ev["interval_number"]))] = ev
    for (ob, number), ev in sorted(last.items()):
        if ev["state"] != "missed":
            continue
        if interval is not None and number != interval["number"]:
            continue
        decl = next((o for o in logbook.obligations if o.id == ob), None)
        kind = decl.while_interval if decl is not None else "interval"
        explained = ev.get("explained_by")
        items.append({
            "kind": "missed_obligation", "ref": f"{ob}:{number}", "title": _in_words(ob),
            "summary": f"{_in_words(ob)} was missed in {_in_words(kind).lower()} {number} and not made up"
            + (", and is explained" if explained else ""),
            "explained_by": explained,
        })  # fmt: skip
    drafts = s.execute(
        select(AttestDraft)
        .where(
            AttestDraft.site_id == site_id,
            AttestDraft.logbook == logbook.id,
            AttestDraft.status == "open",
            AttestDraft.kind != "seal",
        )
        .order_by(AttestDraft.created_at, AttestDraft.draft_id)
    ).scalars()
    for d in drafts:
        type_words = _in_words(d.entry_type)
        at = d.created_at.isoformat() if getattr(d, "created_at", None) is not None else None
        items.append({
            "kind": "open_draft", "ref": d.draft_id, "type": type_words, "for": d.for_principal, "at": at,
            "summary": f"A {type_words.lower()} draft is still open",
        })  # fmt: skip
    open_rows = s.execute(
        text(
            "SELECT kind, number FROM attest_intervals WHERE site_id = :site AND logbook = :logbook "
            "AND closed_at IS NULL ORDER BY kind, number"
        ),
        {"site": site_id, "logbook": logbook.id},
    ).all()
    for row in open_rows:
        if interval is not None and (row.kind, int(row.number)) != (interval["kind"], interval["number"]):
            continue
        items.append({
            "kind": "open_interval", "ref": f"{row.kind}:{int(row.number)}", "title": _in_words(row.kind),
            "summary": f"{_in_words(row.kind)} {int(row.number)} is still open",
        })  # fmt: skip
    return items


def _seal_content(
    s: Any, site_id: str, logbook: Logbook, boundary: str | None, from_seq: Any, to_seq: Any,
    *, for_draft: Any = None,
) -> dict[str, Any]:
    boundary, covers, interval = _seal_scope(s, site_id, logbook, boundary, from_seq, to_seq)
    items = _open_items(s, site_id, logbook, covers, interval, for_draft=for_draft)
    title = (
        f"Close out: {interval['kind']} {interval['number']}"
        if interval is not None
        else f"Close out: {covers['period']['label']}"
        if covers.get("period")
        else f"Close out: #{covers['from_seq']} to #{covers['to_seq']}"
    )
    return {
        "title": title,
        "seal": {"boundary": boundary, "covers": covers, "open_items": items},
        "interval": interval,
    }


def seal_preview(
    site_id: str,
    logbook: str,
    *,
    boundary: str | None = None,
    from_seq: int | None = None,
    to_seq: int | None = None,
) -> dict[str, Any]:
    """What a seal of this period would state: ``{title, boundary, covers, open_items,
    interval}``, computed and not stored (unit L5)."""
    try:
        book = registry.get(logbook)
    except LogbookError as exc:
        raise AttestRefused(str(exc)) from None
    with store.session_scope() as s:
        c = _seal_content(s, site_id, book, boundary, from_seq, to_seq)
    out = {"title": c["title"], **c["seal"], "interval": c["interval"]}
    period = c["seal"]["covers"].get("period")
    if period is not None:
        # The summary is written for the period running now (Log views design, change 26).
        from . import periods

        decl = book.periods[period["name"]]
        try:
            start, end = periods.running(site_id, decl, _now())
            out["next"] = periods.describe(decl, start, end, site_id)
        except periods.PeriodError:
            out["next"] = None
    return out


def create_seal_draft(
    *,
    site_id: str,
    logbook: str,
    summary: str,
    origin: str,
    for_principal: str,
    boundary: str | None = None,
    from_seq: int | None = None,
    to_seq: int | None = None,
) -> str:
    """A draft that closes out a period of ``logbook`` (unit L5): the person's ``summary``, and
    the covered range, chain head and open items the server computed now. Presenting it computes
    them again and refuses a changed period. ``target`` is the head record covered."""
    if not isinstance(summary, str) or not summary.strip():
        raise AttestRefused("a close-out needs a summary in the person's words; it may not be blank")
    if registry.switched_off(logbook):
        raise AttestRefused(switches.SHIFT_LOGS_OFF)
    try:
        book = registry.get(logbook)
    except LogbookError as exc:
        raise AttestRefused(str(exc)) from None
    with store.session_scope() as s:
        c = _seal_content(s, site_id, book, boundary, from_seq, to_seq)
        head = _record_at(s, site_id, book.id, c["seal"]["covers"]["head_seq"])
        target = head.attestation_id
    return create_draft(
        site_id=site_id,
        logbook=book.id,
        entry_type="",
        meaning="sealed",
        content={"title": c["title"], "summary": summary.strip(), "seal": c["seal"], "fields": {}},
        origin=origin,
        for_principal=for_principal,
        kind="seal",
        target=target,
    )


def create_tombstone_draft(
    *,
    site_id: str,
    logbook: str,
    archive_id: str,
    origin: str,
    for_principal: str,
) -> str:
    """A draft that removes the content of a sealed, archived period under the log's declared
    retention rule (unit LD-6): the server's dry run of what goes (records and digests, blobs,
    the archive), the rule and the labels, never a word of the content. Software may propose it;
    only a person in a declared ``tombstone_by`` role signs it. ``target`` is the seal."""
    from . import retention

    if registry.switched_off(logbook):
        raise AttestRefused(switches.SHIFT_LOGS_OFF)
    content = retention.tombstone_content(site_id, logbook, archive_id)
    return create_draft(
        site_id=site_id,
        logbook=logbook,
        entry_type="",
        meaning="performed",
        content=content,
        origin=origin,
        for_principal=for_principal,
        kind="tombstone",
        target=content["tombstone"]["seal"]["attestation_id"],
    )


APPROVALS = "approvals"
DECISION_TYPE = "ACTION_DECISION"


def decision_summary(params: dict[str, Any] | None) -> str:
    """An action's parameters as the card shows them: canonical JSON with every secret-shaped
    parameter left out by the audit chain's own rule, never named, not even redacted (SBD-A21);
    :func:`held_view` says ``uses_stored_credential`` instead."""
    import json

    from axiom.infra.audit_trail import without_secrets

    return json.dumps(without_secrets(dict(params or {})), sort_keys=True, separators=(", ", ": "),
                      default=str)  # fmt: skip


_REGISTRY: Any = None


def _skill_registry() -> Any:
    """Every extension's skills, bound once per process: where a held action's capability declares
    its words when the action was held without them. A seam for tests."""
    global _REGISTRY
    if _REGISTRY is None:
        from axiom.infra.skills_emit import bind_all_skills

        _REGISTRY = bind_all_skills()
    return _REGISTRY


def held_view(action: Any) -> dict[str, Any]:
    """A held action's plain words for the card (#1876, #1881): ``title``, ``description`` ("what
    will happen") and ``consequence`` (the harm class) as stored when it was held, else from its
    capability's declaration, else ``None``; ``summary`` with no secret parameter in it; and
    ``uses_stored_credential``."""
    from axiom.infra.audit_trail import has_secret
    from axiom.infra.orchestrator.actions import plain_words

    words = {"title": action.title, "description": action.description,
             "consequence": action.consequence}  # fmt: skip
    if not all(words.values()):
        try:
            declared = plain_words(_skill_registry().spec(action.name), action.params)
        except Exception:  # noqa: BLE001 - no declaration is no words, never a failed list
            declared = {}
        words = {k: v or declared.get(k) for k, v in words.items()}
    return {
        **words,
        "summary": decision_summary(action.params),
        "uses_stored_credential": has_secret(action.params or {}),
    }


def create_decision_draft(
    *,
    site_id: str,
    action: Any,
    approving: bool,
    reason: str,
    origin: str,
    for_principal: str,
) -> str:
    """A draft of a person's decision on a held action (logbook unit X3): ``ACTION_DECISION`` in
    the approvals log, meaning ``approved`` or ``rejected``, whose subject is the action. The
    content names the action, why it was held, and its parameters (redacted), so the digest
    binds the decision to what was shown; ``reason`` is the person's own words, if any."""
    content: dict[str, Any] = {
        "title": f"{'Approve' if approving else 'Reject'} {action.name}",
        "fields": {
            "decision": "Approve" if approving else "Reject",
            "action_id": action.action_id,
            "action_name": action.name,
            "reason": action.reason or "",
            "summary": decision_summary(action.params),
        },
    }
    if reason and reason.strip():
        content["body"] = reason.strip()
    return create_draft(
        site_id=site_id,
        logbook=APPROVALS,
        entry_type=DECISION_TYPE,
        meaning="approved" if approving else "rejected",
        content=content,
        origin=origin,
        for_principal=for_principal,
        subjects=[{"kind": "action", "value": action.action_id}],
    )


def _action_content(content: dict[str, Any]) -> dict[str, Any]:
    """An action's content: the title and body when given, and the fields it carries."""
    clean = {k: v for k, v in content.items() if k in ("title", "body") and v}
    clean["fields"] = dict(content.get("fields") or {})
    return clean


def normalised_content(
    site_id: str, logbook: str, entry_type: str, content: dict[str, Any]
) -> dict[str, Any]:
    """``content`` as a supplement draft of ``logbook.entry_type`` at ``site_id`` stores it, so
    a caller can check that a draft says what it means to sign (``axiom.attest.sign``)."""
    _, et = _entry_type(logbook, entry_type)
    clean = _action_content(content if isinstance(content, dict) else {})
    _check_fields(et, clean["fields"])
    return _normalised({**clean, "fields": _readings(et, site_id, clean["fields"])})


def root_entry_type(attestation_id: str) -> str:
    """The entry type that decides who may act on ``attestation_id``: its own, or for an action,
    the type of the statement at the root of its thread."""
    with store.session_scope() as s:
        row = s.get(AttestRecord, attestation_id)
        if row is None:
            raise AttestRefused(f"no record {attestation_id}")
        return _root_type(s, row)


def create_supplement_draft(
    *,
    site_id: str,
    target: str,
    reason: str | None,
    content: dict[str, Any],
    origin: str,
    for_principal: str,
    logbook: str | None = None,
) -> str:
    """A draft that corrects, clarifies or adds to the signed record ``target`` (unit L2).

    Refuses a target that does not exist at ``site_id`` (or in ``logbook`` when named), a target
    that is not an entry, a reason outside :data:`SUPPLEMENT_REASONS`, content with neither a body
    nor a field, a field the target's type does not declare, and an ``observe`` value offered by
    software. The signer is held to the target type's roles and assurance when it is signed."""
    with store.session_scope() as s:
        row = s.get(AttestRecord, target) if isinstance(target, str) and target else None
        if row is None or row.site_id != site_id or (logbook and row.logbook != logbook):
            raise AttestRefused(f"no record {target} in {logbook or 'this log'} at {site_id}")
        if row.kind not in SUPPLEMENTABLE_KINDS:
            raise AttestRefused(
                f"record {target} is a {row.kind}; it cannot be supplemented, only an entry can"
            )
        entry_type = _root_type(s, row)
        the_logbook = row.logbook
    if reason not in SUPPLEMENT_REASONS:
        raise AttestRefused(
            f"a supplement needs a reason, one of {list(SUPPLEMENT_REASONS)}; got {reason!r}"
        )
    if not isinstance(content, dict) or not isinstance(content.get("fields", {}), dict):
        raise AttestRefused("content is {title?, body?, fields}")
    body = content.get("body")
    if not (isinstance(body, str) and body.strip()) and not content.get("fields"):
        raise AttestRefused("a supplement needs a body or at least one field")
    if not entry_type and content.get("fields"):
        raise AttestRefused(
            f"record {target} is an import with no entry type; a supplement to it carries a body"
        )
    return create_draft(
        site_id=site_id,
        logbook=the_logbook,
        entry_type=entry_type,
        meaning=SUPPLEMENT_MEANINGS[reason],
        content=_action_content(content),
        origin=origin,
        for_principal=for_principal,
        kind="supplement",
        target=target,
        reason=reason,
    )


def _load_draft(s: Any, draft_id: str, *, lock: bool = False) -> AttestDraft:
    q = select(AttestDraft).where(AttestDraft.draft_id == draft_id)
    if lock:
        q = q.with_for_update()
    row = s.execute(q).scalar_one_or_none()
    if row is None:
        raise AttestRefused(f"no draft {draft_id}")
    return row


def draft(draft_id: str) -> dict[str, Any]:
    with store.session_scope() as s:
        return _draft_view(_load_draft(s, draft_id))


def _draft_view(d: AttestDraft) -> dict[str, Any]:
    return {
        "draft_id": d.draft_id,
        "site_id": d.site_id,
        "logbook": d.logbook,
        "entry_type": d.entry_type,
        "meaning": d.meaning,
        "content": d.content,
        "provenance": d.provenance,
        "origin": d.origin,
        "for_principal": d.for_principal,
        "status": d.status,
        "attestation_id": d.attestation_id,
        "kind": d.kind or "statement",
        "target": d.target,
        "reason": d.reason,
        "subjects": list(d.subjects or []),
        "occurred_at": _iso_z(d.occurred_at) if d.occurred_at is not None else None,
        "attachments": [dict(r) for r in d.attachments or ()],
    }


def list_drafts(
    *,
    for_principal: str,
    site_id: str | None = None,
    logbook: str | None = None,
    origin_prefix: str | None = None,
    status: str | None = "open",
    limit: int = 50,
) -> list[dict[str, Any]]:
    """One person's drafts, oldest first: the shape of :func:`draft` plus ``created_at`` and
    ``held`` (their latest answer to it was ``hold``, so it stays open and is marked)."""
    q = select(AttestDraft).where(AttestDraft.for_principal == for_principal)
    if site_id:
        q = q.where(AttestDraft.site_id == site_id)
    if logbook:
        q = q.where(AttestDraft.logbook == logbook)
    if origin_prefix:
        q = q.where(AttestDraft.origin.startswith(origin_prefix, autoescape=True))
    if status:
        q = q.where(AttestDraft.status == status)
    # A log a site switch turned off lists nothing, and while acknowledgements are off no draft
    # asks anyone to acknowledge (:mod:`.switches`); the drafts themselves are kept.
    off = registry.switched_off_ids()
    if off:
        q = q.where(AttestDraft.logbook.not_in(sorted(off)))
    if not switches.acks_on():
        q = q.where(AttestDraft.kind != "ack")
    q = q.order_by(AttestDraft.created_at, AttestDraft.draft_id).limit(max(1, min(limit, 500)))
    with store.session_scope() as s:
        rows = list(s.execute(q).scalars())
        last: dict[str, str] = {}
        if rows:
            answers = s.execute(
                select(AttestPresentation.draft_id, AttestResponse.answer)
                .join(
                    AttestResponse,
                    AttestResponse.presentation_id == AttestPresentation.presentation_id,
                )
                .where(
                    AttestPresentation.draft_id.in_([d.draft_id for d in rows]),
                    AttestResponse.principal == for_principal,
                )
                .order_by(AttestResponse.at)
            ).all()
            last = {draft_id: answer for draft_id, answer in answers}
        return [
            {
                **_draft_view(d),
                "created_at": d.created_at.isoformat() if d.created_at else None,
                "held": d.status == "open" and last.get(d.draft_id) == "hold",
            }
            for d in rows
        ]


def discard(draft_id: str, *, by: str) -> None:
    """The person a draft is for discards it. Drafts are working state, not evidence, so this
    sets the status and writes no record. Anyone else is told there is no such draft."""
    with store.session_scope() as s:
        d = _load_draft(s, draft_id, lock=True)
        if d.for_principal != by:
            raise AttestRefused(f"no draft {draft_id}")
        if d.status != "open":
            raise AttestRefused(f"draft {draft_id} is already {d.status}")
        d.status = "discarded"
        s.commit()
        staged = (d.site_id, list(d.attachments or ()))
    if staged[1]:
        from . import attachments as _attachments

        _attachments.forget_draft(staged[0], draft_id, staged[1])


def fill(draft_id: str, values: dict[str, Any], *, by: Signatory) -> None:
    """The person the draft is for enters or changes field values."""
    handle = by.principal.handle
    with store.session_scope() as s:
        d = _load_draft(s, draft_id, lock=True)
        if d.status != "open":
            raise AttestRefused(f"draft {draft_id} is already {d.status}")
        if handle != d.for_principal:
            raise AttestRefused(f"draft {draft_id} is for {d.for_principal}, not {handle}")
        _, et = _entry_type(d.logbook, d.entry_type)
        if et is None:
            raise AttestRefused(f"draft {draft_id} is a {_kind(d)}; it has no fields to fill")
        _check_fields(et, values)
        values = _readings(et, d.site_id, values)
        content = dict(d.content)
        content["fields"] = {**content.get("fields", {}), **_normalised(values)}
        d.content = content
        d.provenance = {**d.provenance, **{k: handle for k in values}}
        s.commit()


# -- sign hooks (unit X3) -----------------------------------------------------

#: Per logbook: a check run under the draft lock just before a signature (it raises
#: AttestRefused to refuse), and a step run after the commit. The approvals log installs both.
_before_sign: dict[str, Any] = {}
_on_signed: dict[str, Any] = {}


def set_sign_hooks(logbook: str, *, before: Any = None, after: Any = None) -> None:
    if before is not None:
        _before_sign[logbook] = before
    if after is not None:
        _on_signed[logbook] = after


def clear_sign_hooks(logbook: str) -> None:
    _before_sign.pop(logbook, None)
    _on_signed.pop(logbook, None)


# -- presentation ------------------------------------------------------------


def _kind(d: Any) -> str:
    return getattr(d, "kind", None) or "statement"


def _target_row(s: Any, d: Any) -> AttestRecord:
    row = s.get(AttestRecord, d.target) if d.target else None
    if row is None:
        raise AttestRefused(f"the record draft {d.draft_id} acts on is missing")
    return row


def _statement(d: Any, logbook_version: str, s: Any = None) -> dict[str, Any]:
    """What the person is shown and signs. A statement's keys are exactly those of before L2, so
    its digest is unchanged; an action adds ``target``, ``target_digest`` and ``reason`` and has
    no ``entry_type`` of its own."""
    statement = {
        "site_id": d.site_id,
        "logbook": d.logbook,
        "logbook_version": logbook_version,
        "kind": _kind(d),
        "entry_type": d.entry_type,
        "meaning": d.meaning,
        "content": d.content,
        "origin": d.origin,
        "for_principal": d.for_principal,
        "provenance": d.provenance,
    }
    if getattr(d, "subjects", None):
        # Only when there are some, so no digest of a record without subjects changes (X3).
        statement["subjects"] = d.subjects
    if getattr(d, "occurred_at", None) is not None:
        # The person confirms the time they gave; only when given, so no other digest changes.
        statement["occurred_at"] = _iso_z(d.occurred_at)
    if getattr(d, "attachments", None):
        # The attachments by hash, so a change after presenting is refused at signing (LD-4);
        # only when there are some, so no other digest changes.
        statement["attachments"] = d.attachments
    if _kind(d) != "statement":
        statement["entry_type"] = None
        statement["target"] = d.target
        statement["target_digest"] = _target_row(s, d).digest
        statement["reason"] = d.reason
    return statement


def _iso_z(when: datetime) -> str:
    return when.astimezone(UTC).isoformat().replace("+00:00", "Z")


def present(draft_id: str, *, modality: str = "cli") -> Presentation:
    """Freeze what the person will be shown through ``modality``. Refuses an
    incomplete draft, an observed value that did not come from a person, and a
    modality the entry type's confirm policy does not allow."""
    with store.session_scope() as s:
        d = _load_draft(s, draft_id)
        if d.status != "open":
            raise AttestRefused(f"draft {draft_id} is already {d.status}")
        version, et = _entry_type(d.logbook, d.entry_type)
        policy = _confirm(et)
        if modality not in policy.modalities_any:
            raise AttestRefused(
                f"{d.logbook}.{d.entry_type or _kind(d)} may not be presented by {modality!r}; "
                f"its confirm policy allows {list(policy.modalities_any)}"
            )
        fields = d.content.get("fields", {})
        if _kind(d) == "statement":
            # An action carries only what it changes, so the type's required fields do not apply.
            missing = [f.id for f in et.fields if f.required and f.id not in fields]
            missing += _missing_readings(et, d.site_id, fields)
            if missing:
                raise AttestRefused(f"required fields not entered: {missing}")
        for f in et.fields if et is not None else ():
            if f.observe and f.id in fields and not str(d.provenance.get(f.id, "")).startswith("@"):
                raise AttestRefused(f"observe field {f.id!r} was not entered by a person")
        if _kind(d) == "seal":
            # The period and its open items are computed again: the person signs the period as
            # it is, not as it was when the draft was made (unit L5).
            now_seal = _seal_content(s, d.site_id, registry.get(d.logbook), d.content["seal"]["boundary"],
                                     d.content["seal"]["covers"].get("from_seq"),
                                     d.content["seal"]["covers"].get("to_seq"), for_draft=d)  # fmt: skip
            if now_seal["seal"] != d.content["seal"]:
                raise AttestRefused(
                    "the period changed since the draft (its range or open items); create the "
                    "draft again"
                )
        if _kind(d) == "tombstone":
            # What goes is computed again: the person signs the removal as it is now (unit LD-6).
            from . import retention

            retention.check_unchanged(d.site_id, d.logbook, d.content["tombstone"])
        statement = _statement(d, version, s)
        presenter: Any = (
            presenters.for_type(et, logbook_version=version, site_id=d.site_id)
            if et is not None
            else presenters.PlainPresenter(d.logbook, version)
            if _kind(d) == "supplement"
            else presenters.TombstonePresenter(d.logbook, version)
            if _kind(d) == "tombstone"
            else presenters.SealPresenter(d.logbook, version)
        )
        if _kind(d) == "supplement":
            presenter = presenters.SupplementPresenter(
                presenter, target=_target_row(s, d).record, reason=d.reason
            )
        elif _kind(d) == "ack":
            presenter = presenters.AckPresenter(presenter, target=_target_row(s, d).record)
        elif _kind(d) == "cosign":
            presenter = presenters.CosignPresenter(presenter, target=_target_row(s, d).record)
        forms = {density: presenter.render(d.content, density) for density in presenters.DENSITIES}
        moved: list[dict[str, Any]] = []
        if _kind(d) == "statement" and et is not None:
            # After entry only: a field the draft holds no value for has no change (unit L7).
            moved = changes.at_confirmation(d.site_id, d.logbook, d.entry_type, fields)
            told = changes.block(moved)
            if told:
                for density in ("card", "page"):
                    forms[density] = f"{forms[density]}\n\n{told}"
        now = _now()
        pres = Presentation(
            presentation_id=str(uuid.uuid4()),
            digest=digest(statement),
            rendered=forms["card"],
            statement=statement,
            modality=modality,
            presenter=f"{presenter.id}@{presenter.version}",
            forms=forms,
            speakable=presenter.speakable(d.content),
            expires_at=now + timedelta(seconds=policy.timeout_seconds),
            changes=moved,
        )
        s.add(
            AttestPresentation(
                presentation_id=pres.presentation_id,
                draft_id=draft_id,
                digest=pres.digest,
                statement=statement,
                rendered=pres.rendered,
                modality=modality,
                created_at=now,
                presenter=pres.presenter,
                forms=forms,
                speakable=pres.speakable,
                expires_at=pres.expires_at,
            )
        )
        s.commit()
        return pres


# -- responses ------------------------------------------------------------------


def respond(
    presentation_id: str,
    *,
    principal: PrincipalContext,
    answer: str,
    via: str,
    transcript: str | None = None,
    audio_sha256: str | None = None,
    latency_ms: int | None = None,
    console_id: str | None = None,
    correction: dict[str, Any] | None = None,
) -> Response:
    """Record the person's answer to a presentation (R21: sign, hold or ask).

    Every answer is kept as evidence. ``sign`` makes the presentation signable
    by :func:`sign`. ``hold`` leaves the draft open. ``ask`` with a
    ``correction`` applies it as the person's own entry and returns a new
    presentation of the corrected content; the old one can no longer be signed.
    """
    if answer not in RESPONSES:
        raise AttestRefused(f"response must be one of {RESPONSES}, not {answer!r}")
    handle = principal.handle
    with store.session_scope() as s:
        pres = s.get(AttestPresentation, presentation_id)
        if pres is None:
            raise AttestRefused(f"no presentation {presentation_id}")
        d = _load_draft(s, pres.draft_id, lock=True)
        if d.status != "open":
            raise AttestRefused(f"draft {d.draft_id} is already {d.status}")
        if handle != d.for_principal:
            raise AttestRefused(f"draft {d.draft_id} is for {d.for_principal}, not {handle}")
        version, et = _entry_type(d.logbook, d.entry_type)
        policy = _confirm(et)
        if via not in policy.modalities_any:
            raise AttestRefused(f"{d.logbook}.{d.entry_type or _kind(d)} cannot be answered by {via!r}")
        if via == "voice" and answer == "sign" and not policy.voice_confirm_allowed:
            raise AttestRefused(
                f"{d.logbook}.{d.entry_type or _kind(d)} does not allow a spoken confirmation to sign"
            )
        if pres.expires_at is not None and _now() > pres.expires_at:
            raise AttestRefused("the presentation expired; present it again")
        if digest(_statement(d, version, s)) != pres.digest:
            raise AttestRefused("the draft changed since it was presented; present it again")
        response_id = str(uuid.uuid4())
        s.add(
            AttestResponse(
                response_id=response_id,
                presentation_id=presentation_id,
                principal=handle,
                answer=answer,
                via=via,
                transcript=transcript,
                audio_sha256=audio_sha256,
                latency_ms=latency_ms,
                console_id=console_id,
                correction=_normalised(correction) if correction else None,
                at=_now(),
            )
        )
        modality = pres.modality
        draft_id = d.draft_id
        s.commit()
    nxt = None
    if answer == "ask" and correction:
        fill(draft_id, correction, by=Signatory(principal=principal, roles=()))
        nxt = present(draft_id, modality=modality)
    return Response(
        response_id=response_id,
        presentation_id=presentation_id,
        answer=answer,
        via=via,
        next_presentation=nxt,
    )


def presentation_text(presentation_id: str) -> str:
    """The presentation as the person was shown it (its card), for a page that asks them to sign
    exactly that."""
    with store.session_scope() as s:
        pres = s.get(AttestPresentation, presentation_id)
        if pres is None:
            raise AttestRefused(f"no presentation {presentation_id}")
        return pres.rendered


def presentation_context(presentation_id: str) -> dict[str, Any]:
    """What a grant is minted against: the presentation's digest, the draft's logbook, type,
    meaning, person and status, and ``assurance``, the :class:`SigningRules` for its kind."""
    with store.session_scope() as s:
        pres = s.get(AttestPresentation, presentation_id)
        if pres is None:
            raise AttestRefused(f"no presentation {presentation_id}")
        d = _load_draft(s, pres.draft_id)
        version, et = _entry_type(d.logbook, d.entry_type)
        return {
            "presentation_id": presentation_id,
            "digest": pres.digest,
            "site_id": d.site_id,
            "draft_id": d.draft_id,
            "logbook": d.logbook,
            "logbook_version": version,
            "entry_type": et,
            "kind": _kind(d),
            "target": d.target,
            "meaning": d.meaning,
            "for_principal": d.for_principal,
            "status": d.status,
            "assurance": _rules(d, registry.get(d.logbook), et),
        }


# -- signing -------------------------------------------------------------------


def _lock_head(s: Any, site_id: str, logbook: str) -> tuple[int, str]:
    s.execute(
        text(
            "INSERT INTO attest_chain_heads (site_id, logbook, seq, digest) "
            "VALUES (:site, :logbook, 0, :genesis) ON CONFLICT DO NOTHING"
        ),
        {"site": site_id, "logbook": logbook, "genesis": GENESIS},
    )
    row = s.execute(
        text(
            "SELECT seq, digest FROM attest_chain_heads "
            "WHERE site_id = :site AND logbook = :logbook FOR UPDATE"
        ),
        {"site": site_id, "logbook": logbook},
    ).one()
    return int(row.seq), row.digest


def _presented(s: Any, draft_id: str, statement_digest: str) -> list[AttestPresentation]:
    return list(
        s.execute(
            select(AttestPresentation)
            .where(
                AttestPresentation.draft_id == draft_id,
                AttestPresentation.digest == statement_digest,
            )
            .order_by(AttestPresentation.created_at)
        ).scalars()
    )


def _assurance(p: PrincipalContext, claims: dict[str, Any] | None) -> dict[str, Any]:
    if claims is None:
        return {"posture": p.posture, "idp": p.idp}
    return {
        "posture": claims["posture"],
        "idp": claims.get("idp"),
        "auth_time": claims.get("auth_time"),
        "amr": claims.get("amr", []),
        "fresh_within_met": claims.get("fresh_within_met"),
        "grant_id": claims["grant_id"],
        "device_id": claims["device_id"],
        "device_class": claims["device_class"],
        "console_id": claims.get("console_id"),
        "location": claims.get("location"),
        "presence": claims.get("presence"),
    }


#: The meaning a review carries (ADR-274), and the field that names the log it reviewed.
REVIEWED = "reviewed"
REVIEWED_LOG_FIELD = "logbook"


def _review_authority(d: AttestDraft, handle: str, roles: tuple[str, ...]) -> list[str]:
    """``["reviewer"]`` when the type admits the reviewer and ``handle`` holds a live reviewer
    grant at the draft's site for the log the review names; else nothing (#1817)."""
    from .roles import REVIEWER, default_state_dir, live_log_grants

    if REVIEWER not in roles or d.meaning != REVIEWED:
        return []
    reviewed = ((d.content or {}).get("fields") or {}).get(REVIEWED_LOG_FIELD)
    if not isinstance(reviewed, str) or not reviewed:
        return []
    live = live_log_grants(handle, d.site_id, REVIEWER, state_dir=default_state_dir())
    return [REVIEWER] if reviewed in live else []


def sign(
    presentation_id: str,
    *,
    signatory: Signatory,
    signer: Signer,
    source: str = "cli",
    occurred_at: datetime | None = None,
    grant: str | None = None,
    grant_keys: dict[str, bytes] | None = None,
) -> SignResult:
    """Chain a record for a presentation the person answered ``sign``.

    With ``grant`` (the browser path, ADR-146) the token is verified against
    ``grant_keys``, must be for this presentation, digest and person, and is
    used up. Without one, only a type that needs no fresh sign-in, no presence
    and accepts a personal device can be signed (the CLI path)."""
    handle = signatory.principal.handle
    claims: dict[str, Any] | None = None
    if grant is not None:
        from .grants import read as read_grant

        claims = read_grant(grant, grant_keys or {})
    with store.session_scope() as s:
        pres = s.get(AttestPresentation, presentation_id)
        if pres is None:
            raise AttestRefused(f"no presentation {presentation_id}")
        d = _load_draft(s, pres.draft_id, lock=True)
        signed_draft = d.draft_id
        if d.status == "signed":
            raise AttestRefused(f"draft {d.draft_id} is already signed")
        if d.status != "open":
            raise AttestRefused(f"draft {d.draft_id} is {d.status}")
        if handle != d.for_principal:
            raise AttestRefused(f"draft {d.draft_id} is for {d.for_principal}, not {handle}")
        version, et = _entry_type(d.logbook, d.entry_type)
        if _kind(d) == "ack":
            switches.refuse_acks()
        if digest(_statement(d, version, s)) != pres.digest:
            raise AttestRefused("the draft changed since it was presented; present it again")
        check = _before_sign.get(d.logbook)
        if check is not None:
            # The log's owner refuses a signature whose subject moved since it was shown (X3).
            check(_draft_view(d))
        rules = _rules(d, registry.get(d.logbook), et)
        if claims is None and (
            rules.fresh_within_seconds is not None
            or rules.presence is not None
            or "personal" not in rules.sign_devices
        ):
            raise AttestRefused(f"{rules.what} is signed only with a signing grant (ADR-146)")
        if claims is not None:
            if claims["presentation_id"] != presentation_id or claims["digest"] != pres.digest:
                raise AttestRefused("the grant is not for this presentation")
            if claims["principal"] != handle:
                raise AttestRefused(f"the grant is for {claims['principal']}, not {handle}")
            if (claims["logbook"], claims["meaning"]) != (d.logbook, d.meaning):
                raise AttestRefused("the grant is not for this logbook and meaning")
        answer = s.execute(
            select(AttestResponse)
            .where(
                AttestResponse.presentation_id == presentation_id,
                AttestResponse.principal == handle,
            )
            .order_by(AttestResponse.at.desc())
            .limit(1)
        ).scalar_one_or_none()
        if answer is None or answer.answer != "sign":
            said = "no answer" if answer is None else f"answered {answer.answer!r}"
            raise AttestRefused(f"{handle} has {said} to this presentation; only 'sign' signs")
        presented = _presented(s, d.draft_id, pres.digest)
        missing = sorted(set(_confirm(et).modalities_all) - {p.modality for p in presented})
        if missing:
            raise AttestRefused(
                f"{d.logbook}.{d.entry_type} must also be presented by {missing} before it is signed"
            )

        posture = claims["posture"] if claims is not None else signatory.principal.posture
        principal_ctx = PrincipalContext(
            handle=handle,
            posture=posture,
            assured=True,
            idp=claims.get("idp") if claims is not None else signatory.principal.idp,
        )
        if posture not in SIGNING_POSTURES or not principal_ctx.meets(rules.posture):
            raise AttestRefused(
                f"posture {posture!r} cannot sign {rules.what}; it needs {rules.posture!r} or higher"
            )
        authority = [
            r for r in rules.roles if r in signatory.roles and r not in PLATFORM_ADMIN_ROLES
        ]
        if d.meaning == REVIEWED or "reviewer" in authority:
            # A review is signed only on a live reviewer grant for the log it names (#1817,
            # ADR-274); the role never comes from a caller's say-so or a site's role table.
            authority = _review_authority(d, handle, rules.roles)
        if not authority:
            raise AttestRefused(
                f"{handle} holds no role that may sign {rules.what} (needs one of {list(rules.roles)})"
            )

        if _kind(d) == "tombstone":
            from . import retention

            retention.check_unchanged(d.site_id, d.logbook, d.content["tombstone"])
        now = _now()
        seq, prev = _lock_head(s, d.site_id, d.logbook)
        if _kind(d) == "tombstone":
            # One tombstone per sealed period, under the chain lock (unit LD-6).
            earlier = s.execute(select(AttestRecord.seq).where(
                AttestRecord.site_id == d.site_id, AttestRecord.logbook == d.logbook,
                AttestRecord.kind == "tombstone", AttestRecord.target == d.target)).scalar()  # fmt: skip
            if earlier is not None:
                raise AttestRefused(f"the period sealed by {d.target} already has a tombstone at #{earlier}")
        if _kind(d) == "ack":
            # Under the chain lock, so two presentations of one person's acknowledgement cannot
            # both sign (unit L3).
            target_row = _target_row(s, d)
            if target_row.signer == handle:
                raise AttestRefused(
                    f"{handle} signed record {d.target}; it is not acknowledged by its signer"
                )
            earlier = _acknowledged_by(s, d.target, handle)
            if earlier is not None:
                raise AttestRefused(f"record {d.target} is already acknowledged by you at #{earlier.seq}")
        if _kind(d) == "seal":
            # Nobody sealed the same period meanwhile (unit L5).
            covers = d.content["seal"]["covers"]
            earlier = _overlapping_seal(s, d.site_id, d.logbook, covers["from_seq"], covers["to_seq"])
            if earlier is not None:
                raise AttestRefused(
                    f"#{covers['from_seq']} to #{covers['to_seq']} is already sealed by #{earlier}"
                )
        if _kind(d) == "cosign":
            # Separation of duties and one co-signature per entry, under the chain lock (unit L4).
            target_row = _target_row(s, d)
            if target_row.signer == handle:
                raise AttestRefused(
                    f"{handle} signed record {d.target}; it is not co-signed by its signer"
                )
            _check_party(et, target_row, handle)
            earlier = _cosigned(s, d.target)
            if earlier is not None:
                raise AttestRefused(
                    f"record {d.target} is already co-signed by {earlier.signer} at #{earlier.seq}"
                )
        attestation_id = str(uuid.uuid4())
        from . import intervals

        kind = _kind(d)
        # An action on an entry never opens, closes or needs an interval: a correction after a
        # run has ended must still be possible (ADR-142 rule 7).
        interval = (
            intervals.enter(s, registry.get(d.logbook), et, d.site_id, attestation_id, now)
            if kind == "statement"
            else None
        )
        action = (
            {}
            if kind == "statement"
            else {
                "target": d.target,
                "target_digest": _target_row(s, d).digest,
                "reason": d.reason,
            }  # fmt: skip
        )
        body = normalise(
            {
                "attestation_id": attestation_id,
                "site_id": d.site_id,
                "logbook": d.logbook,
                "logbook_version": version,
                "kind": kind,
                "meaning": d.meaning,
                "entry_type": d.entry_type if kind == "statement" else None,
                **action,
                "subjects": list(d.subjects or []),
                "content": d.content,
                "origin": d.origin,
                "source": source,
                "signer": {
                    "principal": handle,
                    "display": signatory.display,
                    "kind": "human",
                    "authority": {"roles": authority},
                },
                "assurance": _assurance(principal_ctx, claims),
                "evidence": {
                    "presentation_digest": pres.digest,
                    "presented": [
                        {
                            "presentation_id": p.presentation_id,
                            "modality": p.modality,
                            "presenter": p.presenter,
                            "text": p.rendered,
                            "at": p.created_at,
                        }
                        for p in presented
                    ],
                    "response": {
                        "response_id": answer.response_id,
                        "presentation_id": presentation_id,
                        "answer": answer.answer,
                        "via": answer.via,
                        "transcript": answer.transcript,
                        "audio_sha256": answer.audio_sha256,
                        "latency_ms": answer.latency_ms,
                        "console_id": answer.console_id,
                        "at": answer.at,
                    },
                    "provenance": d.provenance,
                    # The attachments by hash, media type and size, inside the signed bytes; never
                    # a byte of them (ADR-251 D6). Only when there are some.
                    **({"attachments": list(d.attachments)} if d.attachments else {}),
                },
                "occurred_at": occurred_at or d.occurred_at or now,
                "recorded_at": now,
                **_operation_field(),
            }
        )
        if claims is not None:
            from .db_models import AttestGrantRevocation

            if s.get(AttestGrantRevocation, claims["grant_id"]) is not None:
                raise AttestRefused("the grant was revoked; request a new one")
            s.add(
                AttestGrantUse(
                    grant_id=claims["grant_id"],
                    presentation_id=presentation_id,
                    principal=handle,
                    used_at=now,
                )
            )
            try:
                s.flush()
            except IntegrityError:
                s.rollback()
                raise AttestRefused("the grant was already used; request a new one") from None
        if interval is not None:
            body["interval"] = interval
        if d.attachments:
            # Every blob the record will name is in the record prefix before it is chained.
            from . import attachments as _attachments

            _attachments.promote(d.site_id, d.draft_id, d.attachments)
        record = seal(body, seq=seq + 1, prev_digest=prev, signer=signer)
        s.add(
            AttestRecord(
                attestation_id=attestation_id,
                site_id=d.site_id,
                logbook=d.logbook,
                seq=record["seq"],
                digest=record["digest"],
                prev_digest=prev,
                kind=kind,
                meaning=d.meaning,
                entry_type=d.entry_type if kind == "statement" else None,
                target=d.target if kind != "statement" else None,
                signer=handle,
                occurred_at=occurred_at or d.occurred_at or now,
                recorded_at=now,
                record=record,
                response_id=answer.response_id,
            )
        )
        s.execute(
            text(
                "UPDATE attest_chain_heads SET seq = :seq, digest = :digest "
                "WHERE site_id = :site AND logbook = :logbook"
            ),
            {
                "seq": record["seq"],
                "digest": record["digest"],
                "site": d.site_id,
                "logbook": d.logbook,
            },
        )
        if kind == "tombstone":
            from .db_models import AttestTombstone

            tb = d.content["tombstone"]
            s.add(AttestTombstone(
                tombstone_id=attestation_id, site_id=d.site_id, logbook=d.logbook,
                seal_id=tb["seal"]["attestation_id"], archive_id=tb["archive"]["archive_id"],
                from_seq=tb["covers"]["from_seq"], to_seq=tb["covers"]["to_seq"], status="signed",
                created_by=handle, created_at=now,
            ))  # fmt: skip
        d.status = "signed"
        d.attestation_id = attestation_id
        s.commit()
    _publish_signed(record)
    if (record.get("evidence") or {}).get("attachments"):
        from . import attachments as _attachments

        _attachments.after_signed(record, signed_draft)
    # The post-sign cross-check (#1816): a linked fact beside the record, never in it; best
    # effort, and the tick checks anything it missed.
    from . import crosscheck

    crosscheck.after_sign(record)
    after = _on_signed.get(record["logbook"])
    if after is not None:
        # In process, after the commit; a failure here is recovered by the owner's reconcile,
        # never by undoing the signature.
        try:
            after(record)
        except Exception:  # noqa: BLE001
            import logging

            logging.getLogger(__name__).warning(
                "after-sign step for %s #%s failed; reconcile picks it up",
                record["logbook"], record["seq"], exc_info=True,
            )  # fmt: skip
    anchor = None
    receipt_error = None
    if kind == "seal":
        # The spec: an anchor at every seal. The seal is committed; an anchor that cannot be
        # written is reported, never a reason to undo it.
        try:
            anchor = anchor_site(d.site_id, signer)
        except AttestRefused:
            anchor = None
        if anchor is not None:
            from . import receipts

            receipt_error = receipts.sealed(record, anchor)  # a receipt on the action ledger (#1814)
    return SignResult(status="signed", record=record, anchor=anchor, receipt_error=receipt_error)


#: The most a plain log's entry (its title, note and fields, as JSON) may hold. A shift note is a
#: paragraph; a megabyte in one entry is a mistake or a flood, and the chain is never compacted.
MAX_PLAIN_ENTRY_BYTES = 64 * 1024


def _plain_content(content: dict[str, Any], what: str) -> None:
    """Refuse content too large, or not representable in the chain (a float, say), in words."""
    import json

    try:
        size = len(json.dumps(content, default=str).encode("utf-8"))
    except (TypeError, ValueError) as exc:
        raise AttestRefused(f"{what}: content cannot be recorded: {exc}") from None
    if size > MAX_PLAIN_ENTRY_BYTES:
        raise AttestRefused(
            f"{what}: the entry is too large ({size} bytes; the most is {MAX_PLAIN_ENTRY_BYTES})"
        )
    try:
        normalise(content)
    except CanonicalError as exc:
        raise AttestRefused(f"{what}: content cannot be recorded: {exc}") from None


def _plain_authority(et: EntryType, by: Signatory, what: str, *, software: bool = False) -> list[str]:
    """The roles that let ``by`` write ``what`` to a plain log, or a refusal (ADR-290 D3): signed in
    at the type's posture, holding a role the type lists. Software (ADR-292 D4) has no sign-in
    to measure: the site's grant of the role to its identity is its authority."""
    handle = by.principal.handle
    if not software and (
        not by.principal.assured
        or by.principal.posture not in SIGNING_POSTURES
        or not by.principal.meets(et.posture)
    ):
        raise AttestRefused(
            f"posture {by.principal.posture!r} cannot write {what}; it needs {et.posture!r} or higher"
        )
    authority = [r for r in et.roles if r in by.roles and r not in PLATFORM_ADMIN_ROLES]
    if not authority:
        raise AttestRefused(f"{handle} holds no role that may write {what} (needs one of {list(et.roles)})")
    return authority


def _refuse_if_newest_was_signed(s: Any, site_id: str, logbook: str, seq: int) -> None:
    """A log that was signed does not quietly become plain: its newest entry names how it was
    written (ADR-290 D4). Plain to signed needs no such check."""
    if not seq:
        return
    last = s.execute(select(AttestRecord.record).where(
        AttestRecord.site_id == site_id, AttestRecord.logbook == logbook,
        AttestRecord.seq == seq)).scalar()  # fmt: skip
    if isinstance(last, dict) and (last.get("signer") or {}).get("kind") == "human":
        raise AttestRefused(
            f"{logbook}'s entries have been signed (the newest is #{seq}); it is declared "
            "plain now. Declare signed = true again, or start a new log"
        )


def _operation_field() -> dict[str, Any]:
    """``{"operation": {trace_id, chain_id, session_id}}`` for the operation writing now, or ``{}``
    outside one (ADR-292 D2). Part of the sealed body, so the link verifies and survives export;
    a record made outside an operation carries no key and verifies as it always did."""
    from axiom.infra import trace

    ids = trace.operation_ids()
    return {"operation": ids} if ids else {}


def record_entry(
    *,
    site_id: str,
    logbook: str,
    entry_type: str,
    content: dict[str, Any],
    by: Signatory,
    meaning: str | None = None,
    origin: str = "human",
    subjects: list[dict[str, Any]] | None = None,
    occurred_at: datetime | str | None = None,
    source: str = "entry",
    signer: Signer | None = None,
    signed_for: Any | None = None,
) -> dict[str, Any]:
    """Write one entry to a plain log, as the person ``by``, in one step (ADR-290).

    ``signed_for`` (an :class:`~.accountability.AccountableSigner`, ADR-292 D4) is software
    writing as itself: ``by`` is its own identity, which must hold a role the type lists, and
    the record names the accountable human where one can be traced (``performed_by`` names the
    software) or the software itself where none can.

    No draft, presentation or signature: the person is signed in and holds a role the type allows,
    and the record names them. The node seals it into the log's chain like any other, so the
    chain, the reads, the indexes, the doors, export and retention need nothing different. A
    signed log refuses this; its entries are drafted, shown and signed."""
    lb = registry.get(logbook)
    if lb.signed:
        raise AttestRefused(
            f"{logbook} is a signed log: its entries are proposed, shown and signed, not written "
            "in one step"
        )
    et = lb.type(entry_type)
    what = f"{logbook}.{entry_type}"
    chosen = meaning or et.meanings[0]
    if chosen not in et.meanings:
        raise AttestRefused(f"{what} cannot carry meaning {chosen!r}")
    if chosen == "imported":
        raise AttestRefused(
            "the meaning 'imported' is carried only by an import record (ADR-262); nothing "
            "written here can carry it"
        )
    if chosen == REVIEWED:
        raise AttestRefused(
            f"the meaning {REVIEWED!r} needs a live reviewer grant for the log it names, which only "
            "a signed log checks; a plain log cannot carry it"
        )
    if not isinstance(content, dict) or not isinstance(content.get("fields", {}), dict):
        raise AttestRefused("content is {title?, body?, fields}")
    checked_subjects = _check_subjects(subjects)
    handle = by.principal.handle
    authority = _plain_authority(et, by, what, software=signed_for is not None)
    signer_block: dict[str, Any] = {"principal": handle, "display": by.display, "kind": "session",
                                    "authority": {"roles": authority}}  # fmt: skip
    if signed_for is not None:
        signer_block = {**signed_for.as_record(), "display": signed_for.signer or by.display,
                        "authority": {"roles": authority}}  # fmt: skip
        handle = signed_for.signer
    fields = dict(content.get("fields") or {})
    _check_fields(et, fields)
    # A readings field is kept as a signed one is: per instrument, in its unit, with the converted
    # value beside one entered in another, so a filter compares the same thing on either kind of log.
    fields = _readings(et, site_id, fields)
    for f in et.fields:
        if f.required and fields.get(f.id) in (None, "", [], {}):
            raise AttestRefused(f"{what}: {f.id} is required")
    now = _now()
    when = parse_occurred_at(occurred_at) if occurred_at else None
    if when is not None and when > now:
        raise AttestRefused(f"{what}: occurred_at is in the future")
    entry = {"title": str(content.get("title") or ""), "fields": fields}
    if content.get("body"):
        entry["body"] = content["body"]
    _plain_content(entry, what)
    sealer = signer or signing.signer()
    attestation_id = str(uuid.uuid4())
    with store.session_scope() as s:
        seq, prev = _lock_head(s, site_id, logbook)
        _refuse_if_newest_was_signed(s, site_id, logbook, seq)
        body = normalise({
            "attestation_id": attestation_id, "site_id": site_id, "logbook": logbook,
            "logbook_version": lb.version, "kind": "statement", "meaning": chosen,
            "entry_type": entry_type, "subjects": list(checked_subjects or []), "content": entry,
            "origin": origin, "source": source,
            "signer": signer_block,
            "occurred_at": when or now, "recorded_at": now, **_operation_field(),
        })  # fmt: skip
        record = seal(body, seq=seq + 1, prev_digest=prev, signer=sealer)
        s.add(AttestRecord(
            attestation_id=attestation_id, site_id=site_id, logbook=logbook, seq=record["seq"],
            digest=record["digest"], prev_digest=prev, kind="statement", meaning=chosen,
            entry_type=entry_type, target=None, signer=handle, occurred_at=when or now,
            recorded_at=now, record=record, response_id=None,
        ))  # fmt: skip
        s.execute(
            text("UPDATE attest_chain_heads SET seq = :seq, digest = :digest "
                 "WHERE site_id = :site AND logbook = :logbook"),
            {"seq": record["seq"], "digest": record["digest"], "site": site_id, "logbook": logbook},
        )  # fmt: skip
        s.commit()
    _publish_signed(record)  # the subject keeps its historical name; the stream is the same
    return record


def record_supplement(
    *,
    site_id: str,
    logbook: str,
    target: str,
    reason: str | None,
    content: dict[str, Any],
    by: Signatory,
    origin: str = "human",
    source: str = "entry",
    signer: Signer | None = None,
    attachments: list[dict[str, Any]] | None = None,
    attachment_bytes: dict[str, bytes] | None = None,
) -> dict[str, Any]:
    """Correct, clarify or add to an entry of a plain log by appending a linked entry (ADR-290 D7).

    The edit of a plain log: nothing is rewritten, the original stays as it was, and the new entry
    names it (``target``, ``target_digest``) and why (``reason``). The same refusals as a signed
    log's supplement, and the person must hold a role the target's type lists."""
    lb = registry.get(logbook)
    if lb.signed:
        raise AttestRefused(
            f"{logbook} is a signed log: a supplement is proposed, shown and signed, not written in one step"
        )
    with store.session_scope() as s:
        row = s.get(AttestRecord, target) if isinstance(target, str) and target else None
        if row is None or row.site_id != site_id or row.logbook != logbook:
            raise AttestRefused(f"no record {target} in {logbook} at {site_id}")
        if row.kind not in SUPPLEMENTABLE_KINDS:
            raise AttestRefused(f"record {target} is a {row.kind}; it cannot be supplemented, only an entry can")
        entry_type = _root_type(s, row)
    if reason not in SUPPLEMENT_REASONS:
        raise AttestRefused(f"a supplement needs a reason, one of {list(SUPPLEMENT_REASONS)}; got {reason!r}")
    if not isinstance(content, dict) or not isinstance(content.get("fields", {}), dict):
        raise AttestRefused("content is {title?, body?, fields}")
    body_text = content.get("body")
    if not (isinstance(body_text, str) and body_text.strip()) and not content.get("fields"):
        raise AttestRefused("a supplement needs a body or at least one field")
    if not entry_type:
        raise AttestRefused(f"record {target} has no entry type; a plain log's supplement needs one")
    et = lb.type(entry_type)
    what = f"{logbook}.{entry_type}"
    _check_fields(et, dict(content.get("fields") or {}))
    if content.get("fields"):
        content = {**content, "fields": _readings(et, site_id, dict(content["fields"]))}
    _plain_content(_action_content(content), what)
    authority = _plain_authority(et, by, what)
    handle = by.principal.handle
    now = _now()
    sealer = signer or signing.signer()
    attestation_id = str(uuid.uuid4())
    with store.session_scope() as s:
        seq, prev = _lock_head(s, site_id, logbook)
        _refuse_if_newest_was_signed(s, site_id, logbook, seq)
        target_row = s.get(AttestRecord, target)
        meaning = SUPPLEMENT_MEANINGS[reason]
        body = normalise({
            "attestation_id": attestation_id, "site_id": site_id, "logbook": logbook,
            "logbook_version": lb.version, "kind": "supplement", "meaning": meaning,
            "entry_type": None, "target": target, "target_digest": target_row.digest,
            "reason": reason, "subjects": [], "content": _action_content(content),
            "origin": origin, "source": source,
            "signer": {"principal": handle, "display": by.display, "kind": "session",
                       "authority": {"roles": authority}},
            "occurred_at": now, "recorded_at": now, **_operation_field(),
        })  # fmt: skip
        if attachments:
            # Hash, media type and size inside the sealed bytes; the bytes in the blob store (ADR-251 D6).
            from . import attachments as _attachments

            for ref in attachments:
                data = (attachment_bytes or {}).get(ref["sha256"])
                if data is None or _attachments.sha256_of(data) != ref["sha256"]:
                    raise AttestRefused("an attachment's bytes must be given with its reference")
                if not _attachments.blobs().exists(_attachments.blob_key(site_id, ref["sha256"])):
                    _attachments._put(_attachments.blob_key(site_id, ref["sha256"]), data)
            body["evidence"] = {"attachments": [dict(r) for r in attachments]}
        record = seal(body, seq=seq + 1, prev_digest=prev, signer=sealer)
        s.add(AttestRecord(
            attestation_id=attestation_id, site_id=site_id, logbook=logbook, seq=record["seq"],
            digest=record["digest"], prev_digest=prev, kind="supplement", meaning=meaning,
            entry_type=None, target=target, signer=handle, occurred_at=now, recorded_at=now,
            record=record, response_id=None,
        ))  # fmt: skip
        s.execute(
            text("UPDATE attest_chain_heads SET seq = :seq, digest = :digest "
                 "WHERE site_id = :site AND logbook = :logbook"),
            {"seq": record["seq"], "digest": record["digest"], "site": site_id, "logbook": logbook},
        )  # fmt: skip
        s.commit()
    _publish_signed(record)
    return record


def record_seal(
    *,
    site_id: str,
    logbook: str,
    summary: str,
    actor: str,
    actor_kind: str,
    roles: Iterable[str] = (),
    boundary: str | None = None,
    from_seq: int | None = None,
    to_seq: int | None = None,
    answers_to: str = "",
    signer: Signer | None = None,
) -> dict[str, Any]:
    """Close out a period of a log in one step, as an archival act (ADR-290 D8).

    Works on a plain log and a signed one. The seal is signed by the accountable human where one can
    be traced to ``actor`` (``actor_kind``: human, agent or machine), else by ``actor``; declared
    accountability is the authority, so only a person acting for themselves is held to the roles the
    log's ``[seal]`` names. The covered range, chain head and open items are computed here, under the
    chain lock, and a period is sealed once."""
    from . import accountability

    if not isinstance(summary, str) or not summary.strip():
        raise AttestRefused("a close-out needs a summary; it may not be blank")
    if registry.switched_off(logbook):
        raise AttestRefused(switches.SHIFT_LOGS_OFF)
    try:
        lb = registry.get(logbook)
    except LogbookError as exc:
        raise AttestRefused(str(exc)) from None
    if lb.seal is None:
        raise AttestRefused(f"{logbook} declares no seal, so it has no close-out")
    who = accountability.resolve(actor, actor_kind, answers_to=answers_to)
    authority: list[str] = []
    if actor_kind == "human":
        authority = [r for r in lb.seal.by_roles if r in set(roles) and r not in PLATFORM_ADMIN_ROLES]
        if not authority:
            raise AttestRefused(
                f"{actor} holds no role that may close out {logbook} (needs one of {list(lb.seal.by_roles)})"
            )
    sealer = signer or signing.signer()
    now = _now()
    attestation_id = str(uuid.uuid4())
    with store.session_scope() as s:
        seq, prev = _lock_head(s, site_id, logbook)
        c = _seal_content(s, site_id, lb, boundary, from_seq, to_seq)
        head = _record_at(s, site_id, logbook, c["seal"]["covers"]["head_seq"])
        signer_block = who.as_record()
        if authority:
            signer_block["authority"] = {"roles": authority}
        body = normalise({
            "attestation_id": attestation_id, "site_id": site_id, "logbook": logbook,
            "logbook_version": lb.version, "kind": "seal", "meaning": "sealed", "entry_type": None,
            "target": head.attestation_id, "target_digest": head.digest, "reason": None,
            "subjects": [], "content": {"title": c["title"], "summary": summary.strip(), "seal": c["seal"],
                                        "fields": {}},
            "origin": "human" if actor_kind == "human" else f"{actor_kind}:{actor}", "source": "act",
            "signer": signer_block, "occurred_at": now, "recorded_at": now, **_operation_field(),
        })  # fmt: skip
        record = seal(body, seq=seq + 1, prev_digest=prev, signer=sealer)
        s.add(AttestRecord(
            attestation_id=attestation_id, site_id=site_id, logbook=logbook, seq=record["seq"],
            digest=record["digest"], prev_digest=prev, kind="seal", meaning="sealed", entry_type=None,
            target=head.attestation_id, signer=who.signer, occurred_at=now, recorded_at=now,
            record=record, response_id=None,
        ))  # fmt: skip
        s.execute(
            text("UPDATE attest_chain_heads SET seq = :seq, digest = :digest "
                 "WHERE site_id = :site AND logbook = :logbook"),
            {"seq": record["seq"], "digest": record["digest"], "site": site_id, "logbook": logbook},
        )  # fmt: skip
        s.commit()
    _publish_signed(record)
    # The spec: an anchor at every seal. The seal is committed; an anchor that cannot be written is
    # not a reason to undo it.
    try:
        anchor = anchor_site(site_id, sealer)
    except AttestRefused:
        anchor = None
    if anchor is not None:
        from . import receipts

        receipts.sealed(record, anchor)
    return record


def record_tombstone(
    *,
    site_id: str,
    logbook: str,
    archive_id: str | None,
    actor: str,
    actor_kind: str,
    roles: Iterable[str] = (),
    answers_to: str = "",
    signer: Signer | None = None,
    seal_id: str | None = None,
) -> dict[str, Any]:
    """Remove the content of a sealed, archived period (or, with ``archive_id`` None and ``seal_id``, a
    sealed period that was never archived: the storage-pressure path of ``archival``, ADR-290 D8) under the log's declared rule, in one step
    (ADR-290 D8; unit LD-6). Works on a plain log and a signed one.

    Signed by the accountable human where one can be traced to ``actor``, else by ``actor``. The rule
    is the authority: it must declare a deletion (``delete_after_days``) and the dry run (the
    platform's retention floor included) must find the period due. Only a person acting for
    themselves is held to the roles the rule names in ``tombstone_by``; nobody removes content outside
    a declared rule."""
    from . import accountability, retention
    from .db_models import AttestTombstone

    if registry.switched_off(logbook):
        raise AttestRefused(switches.SHIFT_LOGS_OFF)
    try:
        lb = registry.get(logbook)
    except LogbookError as exc:
        raise AttestRefused(str(exc)) from None
    rule = lb.retention_rule
    if rule is None or not rule.deletes:
        raise AttestRefused(f"{logbook} declares no rule that removes content")
    who = accountability.resolve(actor, actor_kind, answers_to=answers_to)
    authority: list[str] = []
    if actor_kind == "human":
        authority = [r for r in rule.tombstone_by if r in set(roles) and r not in PLATFORM_ADMIN_ROLES]
        if not authority:
            raise AttestRefused(
                f"{actor} holds no role that may remove content from {logbook} "
                f"(needs one of {list(rule.tombstone_by)}; administration roles never do, ADR-142 rule 8)"
            )
    try:
        if archive_id is None and (seal_id is None or actor_kind == "human"):
            raise AttestRefused("a tombstone names an archive; only the storage-pressure pass tombstones a "
                                "period with none")  # fmt: skip
        content = retention.tombstone_content(site_id, logbook, archive_id, seal_id)
    except retention.RetentionRefused as exc:
        raise AttestRefused(str(exc)) from None
    tb = content["tombstone"]
    sealer = signer or signing.signer()
    now = _now()
    attestation_id = str(uuid.uuid4())
    with store.session_scope() as s:
        seq, prev = _lock_head(s, site_id, logbook)
        seal_row = s.get(AttestRecord, tb["seal"]["attestation_id"])
        if seal_row is None or seal_row.site_id != site_id or seal_row.logbook != logbook:
            raise AttestRefused(f"no seal {tb['seal']['attestation_id']} in {logbook} at {site_id}")
        earlier = s.execute(select(AttestRecord.seq).where(
            AttestRecord.site_id == site_id, AttestRecord.logbook == logbook,
            AttestRecord.kind == "tombstone", AttestRecord.target == seal_row.attestation_id)).scalar()  # fmt: skip
        if earlier is not None:
            raise AttestRefused(f"the period sealed by {seal_row.attestation_id} already has a tombstone at #{earlier}")
        signer_block = who.as_record()
        if authority:
            signer_block["authority"] = {"roles": authority}
        body = normalise({
            "attestation_id": attestation_id, "site_id": site_id, "logbook": logbook,
            "logbook_version": lb.version, "kind": "tombstone", "meaning": "performed",
            "entry_type": None, "target": seal_row.attestation_id, "target_digest": seal_row.digest,
            "reason": None, "subjects": [], "content": content,
            "origin": "human" if actor_kind == "human" else f"{actor_kind}:{actor}", "source": "act",
            "signer": signer_block, "occurred_at": now, "recorded_at": now, **_operation_field(),
        })  # fmt: skip
        record = seal(body, seq=seq + 1, prev_digest=prev, signer=sealer)
        s.add(AttestRecord(
            attestation_id=attestation_id, site_id=site_id, logbook=logbook, seq=record["seq"],
            digest=record["digest"], prev_digest=prev, kind="tombstone", meaning="performed",
            entry_type=None, target=seal_row.attestation_id, signer=who.signer, occurred_at=now,
            recorded_at=now, record=record, response_id=None,
        ))  # fmt: skip
        s.execute(
            text("UPDATE attest_chain_heads SET seq = :seq, digest = :digest "
                 "WHERE site_id = :site AND logbook = :logbook"),
            {"seq": record["seq"], "digest": record["digest"], "site": site_id, "logbook": logbook},
        )  # fmt: skip
        s.add(AttestTombstone(
            tombstone_id=attestation_id, site_id=site_id, logbook=logbook,
            seal_id=tb["seal"]["attestation_id"], archive_id=tb["archive"]["archive_id"],
            from_seq=tb["covers"]["from_seq"], to_seq=tb["covers"]["to_seq"], status="signed",
            created_by=who.signer, created_at=now,
        ))  # fmt: skip
        s.commit()
    _publish_signed(record)
    return record


def _cosign_decl(rec: dict[str, Any]) -> Any:
    """The ``cosign`` declaration of a statement's type, or None (unknown types included)."""
    if rec.get("kind", "statement") != "statement" or not rec.get("entry_type"):
        return None
    try:
        return registry.get(rec["logbook"]).type(rec["entry_type"]).cosign
    except LogbookError:
        return None


def brief(rec: dict[str, Any], *, cosigned: bool | None = None, corrected: bool = False,
          withdrawn: bool = False) -> dict[str, Any]:  # fmt: skip
    """The summary of a record that lists and the live stream carry.

    ``cosign`` is ``"pending"`` or ``"done"`` for a statement whose type declares a co-signature,
    else None (unit L4). Alone, ``brief`` reports ``pending`` for such a statement; a list resolves
    ``done`` in one query through :func:`briefs`, and :func:`thread` from the thread itself."""
    decl = _cosign_decl(rec)
    out = {
        "attestation_id": rec["attestation_id"],
        "seq": rec["seq"],
        "logbook": rec["logbook"],
        "site_id": rec["site_id"],
        "entry_type": rec.get("entry_type"),
        "meaning": rec["meaning"],
        "title": (rec.get("content") or {}).get("title"),
        "signer": rec["signer"]["principal"],
        # The name the signer signed as, so a list names a person, never shows a handle (Log views
        # design 2026-11-13, changes 12 and 17); "" when the record carries none.
        "signer_name": (rec.get("signer") or {}).get("display") or "",
        # True for an entry a person wrote in one step to a plain log (ADR-290): the node sealed it,
        # nobody was shown it and signed. The page marks each entry's kind from this, not the log's.
        "written": (rec.get("signer") or {}).get("kind") == "session",
        # The signed values, so a list can say an entry's fields in one sentence (change 13).
        "fields": dict(((rec.get("content") or {}).get("fields")) or {}),
        "occurred_at": rec["occurred_at"],
        "recorded_at": rec.get("recorded_at"),
        "digest": rec["digest"],
        "kind": rec.get("kind", "statement"),
        "target": rec.get("target"),
        "cosign": None if decl is None else ("done" if cosigned else "pending"),
        # {kind, number[, event]} for a record signed inside a declared interval; null outside any.
        "interval": rec.get("interval"),
    }
    if rec.get("operation"):
        # The ids of the operation that wrote it (ADR-292 D2): ids only, no content.
        out["operation"] = dict(rec["operation"])
    if rec.get("erased"):
        # Its content was removed under the log's retention rule (unit LD-6): the tombstone says so.
        out["removed"] = dict(rec["erased"])
    if out["kind"] == "import":
        # Each imported entry shows its batch, its original time and the source's own name for
        # who wrote it; "corrected" and "withdrawn" are resolved by :func:`briefs` (#1804).
        out["import"] = {
            "batch": rec.get("import_batch"),
            "original_time": rec["occurred_at"],
            "source_ref": rec.get("source_ref"),
            "by": (rec.get("signer") or {}).get("display"),
            "imported_by": rec.get("imported_by"),
            "source": (rec.get("origin") or "").removeprefix("integration:"),
            "source_verified": rec.get("source_verified"),
            "withdrawn": bool(withdrawn),
        }
        out["corrected"] = bool(corrected)
    elif out["kind"] == "import_withdrawal":
        out["import"] = {"batch": rec.get("import_batch"), "withdrawn_by": rec.get("withdrawn_by"),
                         "reason": rec.get("reason"), "entries": len(rec.get("targets") or [])}  # fmt: skip
    from . import presenters

    out["label"] = presenters.label_for(out)  # a consumer's or the base's label, #1802
    return out


def briefs(recs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """:func:`brief` of each record, with ``cosign`` resolved against the store in one query."""
    wanted = [r["attestation_id"] for r in recs if _cosign_decl(r) is not None]
    imported = [r["attestation_id"] for r in recs if r.get("kind") == "import"]
    done: set[str] = set()
    fixed: set[str] = set()
    gone: set[str] = set()
    if wanted:
        with store.session_scope() as s:
            done = set(
                s.execute(
                    select(AttestRecord.target).where(
                        AttestRecord.kind == "cosign", AttestRecord.target.in_(wanted)
                    )
                ).scalars()
            )
    if imported:
        from . import imports

        with store.session_scope() as s:
            # Corrected: a correction or supplement on the imported entry, the existing path.
            fixed = set(
                s.execute(
                    select(AttestRecord.target).where(
                        AttestRecord.kind == "supplement", AttestRecord.target.in_(imported)
                    )
                ).scalars()
            )
        gone = imports.withdrawn_ids(imported)
    return [brief(r, cosigned=r["attestation_id"] in done, corrected=r["attestation_id"] in fixed,
                  withdrawn=r["attestation_id"] in gone) for r in recs]  # fmt: skip


def _publish_signed(rec: dict[str, Any]) -> None:
    """``attest.<logbook>.signed`` on the process bus, after the commit, from
    every signing path. Best effort: the record is the truth and the stream
    replays from the store on reconnect, so a lost event costs latency and
    never a record. A transactional outbox replaces this when the bus has one."""
    try:
        from axiom.infra.bus import get_default_eventbus

        bus = get_default_eventbus()
        bus.publish(
            f"attest.{rec['logbook']}.signed", {"schema_version": 1, **brief(rec)}, source="attest"
        )
        if rec.get("kind") == "supplement":
            bus.publish(
                f"attest.{rec['logbook']}.supplemented",
                {"schema_version": 1, **brief(rec), "reason": rec["reason"],
                 "target_digest": rec["target_digest"]},
                source="attest",
            )  # fmt: skip
        elif rec.get("kind") == "cosign":
            bus.publish(
                f"attest.{rec['logbook']}.cosigned",
                {"schema_version": 1, **brief(rec), "target_digest": rec["target_digest"]},
                source="attest",
            )
        elif rec.get("kind") == "seal":
            bus.publish(
                f"attest.{rec['logbook']}.sealed",
                {"schema_version": 1, **brief(rec), "covers": rec["content"]["seal"]["covers"]},
                source="attest",
            )
        decl = _cosign_decl(rec)
        if decl is not None:
            from . import cosign as cosign_mod

            b = brief(rec)
            who = cosign_roles(rec["site_id"], decl)
            bus.publish(
                f"attest.{rec['logbook']}.cosign_requested",
                {"schema_version": 1, **b, "cosign_roles": list(who)},
                source="attest",
            )
            cosign_mod.request(b, who)
    except Exception:  # noqa: BLE001 - the signature is committed; the stream replays
        pass
    # The field index follows the append, after the commit and never inside it (ADR-268 D4);
    # best effort: a field-filtered read brings the index to the head first anyway.
    from . import field_index

    field_index.after_append(rec["site_id"], rec["logbook"])


# -- reading and verifying ---------------------------------------------------------


def _served(site_id: str, logbook: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows of an archived period come from its package (unit LD-5); every reader here serves
    them through its door, and the read record names the package as the source."""
    if not rows:
        return rows
    from . import archives

    return archives.overlay(site_id, logbook, rows)


def records(
    site_id: str, logbook: str, *, from_seq: int = 1, to_seq: int | None = None
) -> list[dict[str, Any]]:
    """Signed records of one chain, in order; ``to_seq`` bounds a slice in the query (LS-1)."""
    stmt = select(AttestRecord.record).where(
        AttestRecord.site_id == site_id,
        AttestRecord.logbook == logbook,
        AttestRecord.seq >= from_seq,
    )
    if to_seq is not None:
        stmt = stmt.where(AttestRecord.seq <= to_seq)
    with store.session_scope() as s:
        rows = list(s.execute(stmt.order_by(AttestRecord.seq)).scalars())
    return _served(site_id, logbook, rows)


def last_seq(site_id: str, logbook: str) -> int:
    """The highest sequence number of one chain, 0 when it has none: where a streamed read of the
    chain stops, so an entry signed while an export runs is not half in it (#2182)."""
    from sqlalchemy import func

    stmt = select(func.max(AttestRecord.seq)).where(
        AttestRecord.site_id == site_id, AttestRecord.logbook == logbook
    )
    with store.session_scope() as s:
        return int(s.execute(stmt).scalar() or 0)


def targeted(site_id: str, logbook: str, *, to_seq: int) -> set[str]:
    """The records of one chain, up to ``to_seq``, that another record acts on (a supplement, an
    acknowledgement, a co-signature): what a streamed export has to remember as it passes, read
    from the ``target`` index rather than from every record (#2182)."""
    stmt = (
        select(AttestRecord.target)
        .where(
            AttestRecord.site_id == site_id,
            AttestRecord.logbook == logbook,
            AttestRecord.target.isnot(None),
            AttestRecord.seq <= to_seq,
        )
        .distinct()
    )
    with store.session_scope() as s:
        return set(s.execute(stmt).scalars())


def iter_records(site_id: str, logbook: str, *, to_seq: int, batch: int = 1000
                 ) -> Iterator[dict[str, Any]]:  # fmt: skip
    """Signed records of one chain from sequence 1 to ``to_seq``, in order, read ``batch`` at a
    time by sequence range, so a whole chain never sits in memory (#2182)."""
    lo = 1
    while lo <= to_seq:
        hi = min(to_seq, lo + batch - 1)
        yield from records(site_id, logbook, from_seq=lo, to_seq=hi)
        lo = hi + 1


#: The most records one page may hold (unit W3): a surface reads the newest 200 and pages by
#: sequence from there, never the whole chain.
PAGE_LIMIT = 200


def text_query(text_: str) -> str | None:
    """The ``to_tsquery('simple', ...)`` pattern for a person's words: each word a prefix, all
    required, so "pump noted" finds "pumps were noted". None when there is no word in it."""
    words = re.findall(r"\w+", text_ or "", flags=re.UNICODE)
    return " & ".join(f"{w.lower()}:*" for w in words) or None


def records_where(
    site_id: str,
    logbook: str,
    *,
    from_seq: int = 1,
    before_seq: int | None = None,
    after_seq: int | None = None,
    limit: int | None = None,
    entry_types: Iterable[str] | None = None,
    meanings: Iterable[str] | None = None,
    signer: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    interval: tuple[str, Any] | None = None,
    text_: str | None = None,
    order: str = "seq",
    before_key: tuple[datetime, int] | None = None,
    after_key: tuple[datetime, int] | None = None,
    fields: Any = None,
) -> list[dict[str, Any]]:
    """Signed records of one chain that match the filters, in ``seq`` order, read with one
    statement that the database answers from its indexes (unit W3): every filter is a WHERE
    clause, the page is a keyset on ``seq`` (``before_seq`` for older rows, ``after_seq`` for
    newer, the direction a live tail reads) and ``limit`` is applied by the database. Nothing is
    read and then filtered or sliced here. Without ``limit`` it is the whole matching chain, as
    the verifier and the exports need it.

    ``order="occurred"`` sorts by when each entry happened, then by ``seq`` (#1804: an import
    committed after live entries is placed by its own time in every view), and pages by the
    keyset ``before_key`` / ``after_key`` = ``(occurred_at, seq)``.

    ``fields`` are the log's declared field filters (ADR-268): each is ``seq IN`` the entries whose
    current value matches, read from the field index; the caller has brought the index up."""
    from sqlalchemy import func, literal_column, tuple_

    if order not in ("seq", "occurred"):
        raise ValueError(f"order is 'seq' or 'occurred', not {order!r}")

    stmt = select(AttestRecord.record).where(
        AttestRecord.site_id == site_id,
        AttestRecord.logbook == logbook,
        AttestRecord.seq >= from_seq,
    )
    if before_seq is not None:
        stmt = stmt.where(AttestRecord.seq < before_seq)
    if after_seq is not None:
        stmt = stmt.where(AttestRecord.seq > after_seq)
    if entry_types is not None:
        stmt = stmt.where(AttestRecord.entry_type.in_(list(entry_types)))
    if meanings is not None:
        stmt = stmt.where(AttestRecord.meaning.in_(list(meanings)))
    if signer:
        stmt = stmt.where(AttestRecord.signer == signer)
    if since is not None:
        stmt = stmt.where(AttestRecord.occurred_at >= since)
    if until is not None:
        stmt = stmt.where(AttestRecord.occurred_at <= until)
    if interval is not None:
        kind, number = interval
        stmt = stmt.where(
            AttestRecord.record["interval"]["kind"].astext == str(kind),
            AttestRecord.record["interval"]["number"].astext == str(number),
        )
    if fields:
        from . import field_index

        for p in fields:
            stmt = stmt.where(field_index.seq_clause(site_id, logbook, p))
    if text_:
        pattern = text_query(text_)
        if pattern is None:
            return []
        stmt = stmt.where(
            literal_column("search_vector").op("@@")(func.to_tsquery("simple", pattern))
        )
    if order == "occurred":
        key = tuple_(AttestRecord.occurred_at, AttestRecord.seq)
        if before_key is not None:
            stmt = stmt.where(key < tuple_(*before_key))
        if after_key is not None:
            stmt = stmt.where(key > tuple_(*after_key))
        ascending = (AttestRecord.occurred_at, AttestRecord.seq)
        if limit is None:
            stmt = stmt.order_by(*ascending)
        elif after_key is not None:
            stmt = stmt.order_by(*ascending).limit(int(limit))
        else:
            stmt = stmt.order_by(AttestRecord.occurred_at.desc(), AttestRecord.seq.desc()).limit(int(limit))
        with store.session_scope() as s:
            rows = list(s.execute(stmt).scalars())
        rows.sort(key=lambda r: (str(r["occurred_at"]), int(r["seq"])))
        return _served(site_id, logbook, rows)
    if limit is None:
        stmt = stmt.order_by(AttestRecord.seq)
    elif after_seq is not None:
        stmt = stmt.order_by(AttestRecord.seq).limit(int(limit))
    else:
        # The newest page: read newest first from the index, hand it back in chain order.
        stmt = stmt.order_by(AttestRecord.seq.desc()).limit(int(limit))
    with store.session_scope() as s:
        rows = list(s.execute(stmt).scalars())
    rows.sort(key=lambda r: int(r["seq"]))
    return _served(site_id, logbook, rows)


def import_history(
    site_id: str,
    logbook: str,
    path: Any,
    *,
    dry_run: bool = False,
    digest: str | None = None,
    by: str | None = None,
    source: str | None = None,
    state_dir: Any = None,
) -> dict[str, Any]:
    """Import a file of mapped history onto a log's chain (#1804; :mod:`.imports`). A dry run
    unless ``digest`` is given, and then only for ``by``, a person holding the importer role."""
    from pathlib import Path

    from . import imports

    content = Path(path).read_bytes()
    if dry_run or digest is None:
        return imports.dry_run(site_id, logbook, content, source=source)
    if not by:
        raise AttestRefused("an import is committed by a person: name who (by=@name:context)")
    return imports.commit(site_id, logbook, content, digest=digest, by=by, source=source,
                          state_dir=state_dir)  # fmt: skip


def links(attestation_id: str, *, state_dir: Any = None, limit: int = 50) -> dict[str, Any]:
    """What a signed record is linked to (logbook unit X4): the action-ledger records it
    authorised (``authorised_by``), and its own subjects. A missing or unreadable ledger gives
    an empty list, never an error."""
    rec = record(attestation_id)
    subjects = list((rec or {}).get("subjects") or [])
    actions: list[dict[str, Any]] = []
    try:
        from axiom.policy import action_ledger

        out = action_ledger.search_actions(
            authorised_by=attestation_id, limit=limit, state_dir=state_dir
        )
        actions = list(out.get("actions") or [])
    except Exception:  # noqa: BLE001 - the links are a read beside the record, never its failure
        actions = []
    return {"actions": actions, "subjects": subjects}


def record(attestation_id: str) -> dict[str, Any] | None:
    """One signed record by its public id."""
    with store.session_scope() as s:
        row = s.get(AttestRecord, attestation_id)
        if row is None:
            return None
        rec, site_id, logbook = row.record, row.site_id, row.logbook
    return _served(site_id, logbook, [rec])[0]


def thread(attestation_id: str) -> list[dict[str, Any]]:
    """The record and every later record in its chain that acts on it, directly or through
    another one (a supplement of a supplement), in chain order, as :func:`brief` dicts with
    ``reason`` and ``content`` added. Empty
    when there is no such record. A reader takes a field's effective value from the last record
    in the thread that carries it (design note L2, section 6)."""
    with store.session_scope() as s:
        root = s.get(AttestRecord, attestation_id)
        if root is None:
            return []
        later = s.execute(
            select(AttestRecord.attestation_id, AttestRecord.target, AttestRecord.record)
            .where(
                AttestRecord.site_id == root.site_id,
                AttestRecord.logbook == root.logbook,
                AttestRecord.seq > root.seq,
                AttestRecord.target.is_not(None),
            )
            .order_by(AttestRecord.seq)
        ).all()
        ids = {root.attestation_id}
        items = [root.record]
        for row in later:
            if row.target in ids:
                ids.add(row.attestation_id)
                items.append(row.record)
        cosigned = {r["target"] for r in items if r.get("kind") == "cosign"}
        return [_thread_item(r, cosigned=r["attestation_id"] in cosigned) for r in items]


def pending_cosigns(
    site_id: str,
    logbook: str,
    *,
    for_roles: tuple[str, ...] | list[str] | None = None,
    older_than: int | None = None,
    now: datetime | None = None,
    newest: int | None = None,
) -> list[dict[str, Any]]:
    """The statements of one chain whose type declares a co-signature and that no ``cosign``
    record points at, in chain order as :func:`brief` dicts with ``age_seconds`` (unit L4).
    ``for_roles`` keeps those a holder of one of the given roles may co-sign; ``older_than``
    (seconds) those at least that old. ``newest`` keeps only the newest that many, read newest
    first and stopped there, so a page never reads the whole chain (LS-1). A query over the
    records and the registry."""
    cosigns = select(AttestRecord.target).where(
        AttestRecord.site_id == site_id,
        AttestRecord.logbook == logbook,
        AttestRecord.kind == "cosign",
    )
    q = (
        select(AttestRecord.record)
        .where(
            AttestRecord.site_id == site_id,
            AttestRecord.logbook == logbook,
            AttestRecord.kind == "statement",
            AttestRecord.attestation_id.not_in(cosigns),
        )
        .order_by(AttestRecord.seq.desc() if newest is not None else AttestRecord.seq)
    )
    moment = now or _now()
    out: list[dict[str, Any]] = []
    with store.session_scope() as s:
        for rec in s.execute(q.execution_options(yield_per=200)).scalars():
            if newest is not None and len(out) >= newest:
                break
            decl = _cosign_decl(rec)
            if decl is None:
                continue
            who = cosign_roles(site_id, decl)
            if for_roles is not None and not set(for_roles) & set(who):
                continue
            recorded = rec.get("recorded_at")
            at = (
                datetime.fromisoformat(str(recorded).replace("Z", "+00:00")) if recorded else moment
            )
            age = max(0, int((moment - at).total_seconds()))
            if older_than is not None and age < older_than:
                continue
            out.append(
                {**brief(rec, cosigned=False), "age_seconds": age, "cosign_roles": list(who)}
            )
    return list(reversed(out)) if newest is not None else out


def unacknowledged(
    site_id: str,
    logbook: str,
    *,
    by: str | None = None,
    since_seq: int | None = None,
    newest: int | None = None,
) -> list[dict[str, Any]]:
    """The entries (statements and supplements) of one chain that nobody has acknowledged, or
    with ``by``, that ``by`` has not acknowledged, in chain order as :func:`brief` dicts (unit
    L3). A query over the records: there is no second table. Empty while log acknowledgements are
    off: nothing asks anyone to acknowledge (:mod:`.switches`)."""
    if not switches.acks_on():
        return []
    acks = select(AttestRecord.target).where(
        AttestRecord.site_id == site_id,
        AttestRecord.logbook == logbook,
        AttestRecord.kind == "ack",
    )
    if by:
        acks = acks.where(AttestRecord.signer == by)
    q = (
        select(AttestRecord.record)
        .where(
            AttestRecord.site_id == site_id,
            AttestRecord.logbook == logbook,
            AttestRecord.kind.in_(ACKNOWLEDGEABLE_KINDS),
            AttestRecord.attestation_id.not_in(acks),
        )
        .order_by(AttestRecord.seq)
    )
    if since_seq is not None:
        q = q.where(AttestRecord.seq >= since_seq)
    if newest is not None:
        # The newest ``newest`` in chain order, read by a LIMIT, never the chain then a slice.
        q = q.order_by(None).order_by(AttestRecord.seq.desc()).limit(max(1, int(newest)))
        with store.session_scope() as s:
            return [brief(r) for r in reversed(s.execute(q).scalars().all())]
    with store.session_scope() as s:
        return [brief(r) for r in s.execute(q).scalars()]


def _thread_item(rec: dict[str, Any], *, cosigned: bool = False) -> dict[str, Any]:
    """A thread row: the brief, plus what a reader needs to show the entry without fetching
    each record (its ``content``, and an action's ``reason``)."""
    return {
        **brief(rec, cosigned=cosigned),
        "reason": rec.get("reason"),
        "content": rec.get("content"),
    }


def verify_logbook(site_id: str, logbook: str, public_keys: dict[str, bytes]) -> VerifyReport:
    """Walk one chain from genesis and name the first broken record: a broken link or
    signature, or an attachment whose blob does not hash to the name the record signed."""
    rows = records(site_id, logbook)
    return with_attachments(verify_chain(rows, public_keys), rows)


def with_attachments(report: VerifyReport, rows: list[dict[str, Any]]) -> VerifyReport:
    """A chain report, failed at the first record whose attachment does not resolve (LD-4-A2)."""
    if not report.ok:
        return report
    from . import attachments

    bad = attachments.check_rows(rows)
    if bad is None:
        return report
    return VerifyReport(False, report.checked, report.head_seq, report.head_digest, bad[0], bad[1])


# -- anchors ---------------------------------------------------------------------


def anchor_site(site_id: str, signer: Signer) -> dict[str, Any]:
    """Sign a Merkle root over every logbook head at ``site_id`` and store it."""
    with store.session_scope() as s:
        rows = s.execute(
            text(
                "SELECT logbook, seq, digest FROM attest_chain_heads "
                "WHERE site_id = :site AND seq > 0 ORDER BY logbook"
            ),
            {"site": site_id},
        ).all()
        if not rows:
            raise AttestRefused(f"no chains at {site_id} to anchor")
        heads = [{"logbook": r.logbook, "seq": int(r.seq), "digest": r.digest} for r in rows]
        root = merkle_root(heads)
        anchor = {
            "anchor_id": str(uuid.uuid4()),
            "site_id": site_id,
            "created_at": _now(),
            "root": root,
            "heads": heads,
            "node_sig": sign_anchor(root, signer),
        }
        s.add(AttestAnchor(**anchor))
        s.commit()
        return anchor


def anchors(site_id: str) -> list[dict[str, Any]]:
    with store.session_scope() as s:
        rows = s.execute(
            select(AttestAnchor)
            .where(AttestAnchor.site_id == site_id)
            .order_by(AttestAnchor.created_at)
        ).scalars()
        return [
            {
                "anchor_id": a.anchor_id,
                "site_id": a.site_id,
                "created_at": a.created_at,
                "root": a.root,
                "heads": a.heads,
                "node_sig": a.node_sig,
            }
            for a in rows
        ]


def verify_site_anchor(anchor_id: str, public_keys: dict[str, bytes]) -> tuple[bool, str | None]:
    """Check an anchor's signature and root, then that every head it fixed is
    still the record at that position. ``head_rewritten:<logbook>`` means the
    chain was rewritten after the anchor, even if it verifies on its own."""
    with store.session_scope() as s:
        a = s.get(AttestAnchor, anchor_id)
        if a is None:
            raise AttestRefused(f"no anchor {anchor_id}")
        ok, reason = verify_anchor(a.root, a.heads, a.node_sig, public_keys)
        if not ok:
            return ok, reason
        for head in a.heads:
            current = s.execute(
                select(AttestRecord.record).where(
                    AttestRecord.site_id == a.site_id,
                    AttestRecord.logbook == head["logbook"],
                    AttestRecord.seq == head["seq"],
                )
            ).scalar_one_or_none()
            if current is None or current.get("digest") != head["digest"]:
                return False, f"head_rewritten:{head['logbook']}"
    return True, None


__all__ = [
    "ACKNOWLEDGEABLE_KINDS",
    "COSIGN_MEANING",
    "AttestRefused",
    "SigningRules",
    "anchor_site",
    "anchors",
    "brief",
    "briefs",
    "verify_site_anchor",
    "Presentation",
    "RESPONSES",
    "Response",
    "respond",
    "SignResult",
    "Signatory",
    "SUPPLEMENT_MEANINGS",
    "SUPPLEMENT_REASONS",
    "create_ack_draft",
    "create_cosign_draft",
    "create_draft",
    "create_seal_draft",
    "create_supplement_draft",
    "draft",
    "normalised_content",
    "fill",
    "import_history",
    "present",
    "presentation_context",
    "pending_cosigns",
    "record",
    "records",
    "root_entry_type",
    "rules_for",
    "seal_preview",
    "sign",
    "thread",
    "unacknowledged",
    "verify_logbook",
]
