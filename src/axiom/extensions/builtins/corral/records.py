# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The core record and artifact pointers (spec-model-corral 2.2 and 2.3).

A revision is immutable and is named by its ref. Its identity is ``content_sha256``, the hash of
the canonical JSON of its declared fields (everything but ``derived`` and the registration facts).
Its lifecycle state is not part of it (see :mod:`.lifecycle`).

The registry holds identity and integrity, never content: an artifact pointer names where the
bytes live and what they must hash to, and has no field for the bytes themselves.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import refs
from .errors import Refused

if TYPE_CHECKING:
    from .kinds import KindRegistry

RECORD_TYPES = ("trained_model", "input_model", "code", "execution_target", "recipe")
CORE_ROLES = frozenset({"weights", "environment", "package", "input", "validation-report", "checkpoint",
                        "endpoint", "source"})
URI_SCHEMES = ("file:", "s3:", "gs:", "oci:", "https:")
SIGNATURE_SCHEMES = ("sigstore", "keep-ed25519")
_HEX = frozenset("0123456789abcdef")

#: The fields ``content_sha256`` covers, in the spec's order.
HASHED_FIELDS = ("ref", "record_type", "kind", "kind_schema_version", "name", "revision", "title",
                 "description", "owner", "labels", "parents", "artifacts", "kind_fields")


def is_sha256(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and set(value) <= _HEX


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _freeze(value: Any) -> Any:
    """Deep-copy plain JSON so a revision's dicts cannot be shared with the caller's."""
    return json.loads(canonical_json(value))


@dataclass(frozen=True)
class Signature:
    scheme: str
    key_id: str
    value: str

    def to_dict(self) -> dict[str, str]:
        return {"scheme": self.scheme, "key_id": self.key_id, "value": self.value}


@dataclass(frozen=True)
class ArtifactPointer:
    """Where an artifact lives and what it must be. Never its content."""

    role: str
    uri: str
    sha256: str | None = None
    bytes: int | None = None
    signature: Signature | None = None
    media_type: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"role": self.role, "uri": self.uri, "sha256": self.sha256, "bytes": self.bytes,
                               "signature": self.signature.to_dict() if self.signature else None,
                               "media_type": self.media_type}
        return out

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> ArtifactPointer:
        sig = d.get("signature")
        return cls(role=str(d.get("role") or ""), uri=str(d.get("uri") or ""), sha256=d.get("sha256"),
                   bytes=d.get("bytes"), signature=Signature(**sig) if isinstance(sig, Mapping) else None,
                   media_type=d.get("media_type"))


def check_pointer(p: Mapping[str, Any], *, roles: frozenset[str], schemes: tuple[str, ...], signed: frozenset[str],
                  path: str) -> ArtifactPointer:
    """One pointer, checked against the spec's rules and the kind's roles; refuses ``pointer_invalid``."""
    if not isinstance(p, Mapping):
        raise Refused("pointer_invalid", "an artifact pointer is an object", path)
    unknown = set(p) - {"role", "uri", "sha256", "bytes", "signature", "media_type"}
    if unknown:
        raise Refused("pointer_invalid", f"an artifact pointer has no field {sorted(unknown)[0]!r}; "
                                         "the registry holds pointers, never content", f"{path}.{sorted(unknown)[0]}")
    role, uri = p.get("role"), p.get("uri")
    if role not in roles:
        raise Refused("pointer_invalid", f"role {role!r} is not one this kind declares: {sorted(roles)}", f"{path}.role")
    if not isinstance(uri, str) or not uri.startswith(schemes):
        raise Refused("pointer_invalid", f"uri {uri!r} must start with one of {list(schemes)}", f"{path}.uri")
    sha, size = p.get("sha256"), p.get("bytes")
    if role != "endpoint" and sha is None:
        raise Refused("pointer_invalid", f"a {role} pointer needs sha256 (only an endpoint has none)", f"{path}.sha256")
    if sha is not None and not is_sha256(sha):
        raise Refused("pointer_invalid", "sha256 is 64 lowercase hex characters", f"{path}.sha256")
    if sha is not None and (not isinstance(size, int) or isinstance(size, bool) or size < 0):
        raise Refused("pointer_invalid", "bytes is required, a non-negative integer, when sha256 is set", f"{path}.bytes")
    sig = p.get("signature")
    if sig is not None:
        if not (isinstance(sig, Mapping) and sig.get("scheme") in SIGNATURE_SCHEMES and sig.get("key_id")
                and sig.get("value")):
            raise Refused("pointer_invalid", f"a signature is {{scheme: {'|'.join(SIGNATURE_SCHEMES)}, key_id, value}}",
                          f"{path}.signature")
    elif role in signed:
        raise Refused("pointer_invalid", f"this kind requires a signature on its {role} artifacts", f"{path}.signature")
    return ArtifactPointer.from_dict(p)


def read_checked(pointer: ArtifactPointer, path: Path) -> bytes:
    """An adapter's load: size, then hash, before anything is handed over (CR-P2). Nothing partial loads.

    Signature checks (CR-P3) arrive with the site key in the signed-copy slice.
    """
    data = Path(path).read_bytes()
    if pointer.bytes is not None and len(data) != pointer.bytes:
        raise Refused("artifact_mismatch", f"{pointer.uri} is {len(data)} bytes; the record says {pointer.bytes}")
    if pointer.sha256 is not None and hashlib.sha256(data).hexdigest() != pointer.sha256:
        raise Refused("artifact_mismatch", f"{pointer.uri} does not hash to the record's sha256")
    return data


@dataclass(frozen=True)
class Revision:
    """One immutable revision of one record (spec 2.2)."""

    ref: str
    record_type: str
    kind: str
    kind_schema_version: int
    name: str
    revision: str
    title: str
    owner: str
    content_sha256: str
    created_at: datetime
    created_by: str
    description: str | None = None
    labels: tuple[str, ...] = ()
    parents: tuple[str, ...] = ()
    artifacts: tuple[ArtifactPointer, ...] = ()
    kind_fields: Mapping[str, Any] = field(default_factory=dict)
    derived: Mapping[str, Any] = field(default_factory=dict)
    source: str = "native"

    def hashed(self) -> dict[str, Any]:
        d = self.to_dict()
        return {k: d[k] for k in HASHED_FIELDS}

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref, "record_type": self.record_type, "kind": self.kind,
            "kind_schema_version": self.kind_schema_version, "name": self.name, "revision": self.revision,
            "title": self.title, "description": self.description, "owner": self.owner,
            "labels": list(self.labels), "parents": list(self.parents),
            "artifacts": [a.to_dict() for a in self.artifacts], "kind_fields": _freeze(self.kind_fields),
            "derived": _freeze(self.derived), "content_sha256": self.content_sha256,
            "created_at": self.created_at.isoformat(), "created_by": self.created_by, "source": self.source,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> Revision:
        at = d["created_at"]
        return cls(
            ref=d["ref"], record_type=d["record_type"], kind=d["kind"],
            kind_schema_version=int(d["kind_schema_version"]), name=d["name"], revision=d["revision"],
            title=d["title"], description=d.get("description"), owner=d["owner"],
            labels=tuple(d.get("labels") or ()), parents=tuple(d.get("parents") or ()),
            artifacts=tuple(ArtifactPointer.from_dict(a) for a in d.get("artifacts") or ()),
            kind_fields=_freeze(d.get("kind_fields") or {}), derived=_freeze(d.get("derived") or {}),
            content_sha256=d["content_sha256"],
            created_at=at if isinstance(at, datetime) else datetime.fromisoformat(at),
            created_by=d["created_by"], source=d.get("source") or "native",
        )

    @property
    def core(self) -> Mapping[str, Any]:
        """The record type's core fields (``kind_fields.core``)."""
        return self.kind_fields.get("core") or {}


def canonical_sha256(rev: Revision | Mapping[str, Any]) -> str:
    hashed = rev.hashed() if isinstance(rev, Revision) else {k: rev.get(k) for k in HASHED_FIELDS}
    return hashlib.sha256(canonical_json(hashed).encode()).hexdigest()


_DRAFT_FIELDS = frozenset({"ref", "record_type", "kind", "title", "description", "owner", "labels", "parents",
                           "artifacts", "kind_fields", "derived"})


def build_revision(draft: Mapping[str, Any], *, kinds: KindRegistry, created_by: str, now: datetime | None = None,
                   source: str = "native", default_label: str = "internal",
                   derived: Mapping[str, Any] | None = None) -> Revision:
    """Check a caller's draft and return the revision it registers, or refuse.

    ``derived`` is what Corral (or a read adapter) computed; a caller's draft may never carry it.
    """
    unknown = set(draft) - _DRAFT_FIELDS
    if unknown:
        name = sorted(unknown)[0]
        code = "derived_supplied" if name in {"content_sha256", "kind_schema_version"} else "kind_fields_invalid"
        raise Refused(code, f"a draft has no field {name!r}", name)
    if draft.get("derived"):
        raise Refused("derived_supplied", "derived fields are computed by Corral, never supplied", "derived")
    ref = refs.parse(str(draft.get("ref") or ""))
    record_type = draft.get("record_type")
    if record_type not in RECORD_TYPES:
        raise Refused("kind_fields_invalid", f"record_type must be one of {list(RECORD_TYPES)}", "record_type")
    spec = kinds.resolve(str(draft.get("kind") or ""), record_type)
    kind_fields = _freeze(draft.get("kind_fields") or {})
    if not isinstance(kind_fields, dict):
        raise Refused("kind_fields_invalid", "kind_fields is an object", "kind_fields")
    kinds.check_fields(spec, record_type, kind_fields)
    title, owner = draft.get("title"), draft.get("owner")
    if not isinstance(title, str) or not title.strip():
        raise Refused("kind_fields_invalid", "a record needs a title", "title")
    if not isinstance(owner, str) or not owner.startswith("@"):
        raise Refused("kind_fields_invalid", "owner is a principal id (@name:context)", "owner")
    parents = tuple(str(p) for p in draft.get("parents") or ())
    for i, parent in enumerate(parents):
        try:
            refs.parse(parent)
        except Refused as exc:
            raise Refused("bad_ref", str(exc), f"parents[{i}]") from exc
    roles = CORE_ROLES | frozenset(r.role for r in spec.roles)
    signed = frozenset(r.role for r in spec.roles if r.signed)
    schemes = URI_SCHEMES + tuple(spec.uri_schemes)
    artifacts = tuple(
        check_pointer(p, roles=roles, schemes=schemes, signed=signed, path=f"artifacts[{i}]")
        for i, p in enumerate(draft.get("artifacts") or ()))
    labels = tuple(str(x) for x in (draft.get("labels") or (default_label,)))
    fields: dict[str, Any] = {
        "ref": str(ref), "record_type": record_type, "kind": spec.id, "kind_schema_version": spec.schema_version,
        "name": ref.name, "revision": ref.revision, "title": title.strip(), "description": draft.get("description"),
        "owner": owner, "labels": list(labels), "parents": list(parents),
        "artifacts": [a.to_dict() for a in artifacts], "kind_fields": kind_fields,
    }
    return Revision(
        ref=str(ref), record_type=record_type, kind=spec.id, kind_schema_version=spec.schema_version,
        name=ref.name, revision=ref.revision, title=title.strip(), description=draft.get("description"),
        owner=owner, labels=labels, parents=parents, artifacts=artifacts, kind_fields=kind_fields,
        derived=_freeze(dict(derived or {})), content_sha256=canonical_sha256(fields),
        created_at=now or datetime.now(UTC), created_by=created_by, source=source,
    )


def check_not_conflicting(new: Revision, *, existing: Revision | None) -> None:
    """A ref names one content forever: the same ref with other content is refused (CR-R2)."""
    if existing is not None and existing.content_sha256 != new.content_sha256:
        raise Refused("ref_conflict", f"{new.ref} is already registered with other content; register a new revision",
                      "ref")


__all__ = [
    "CORE_ROLES", "HASHED_FIELDS", "RECORD_TYPES", "SIGNATURE_SCHEMES", "URI_SCHEMES", "ArtifactPointer", "Refused",
    "Revision", "Signature", "build_revision", "canonical_json", "canonical_sha256", "check_not_conflicting",
    "check_pointer", "is_sha256", "read_checked",
]
