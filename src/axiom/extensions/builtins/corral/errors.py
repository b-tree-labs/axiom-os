# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""One refusal type for every Corral check: a code from a closed set, a sentence, and a field path."""

from __future__ import annotations

#: Every code a registration, transition or artifact check can refuse with.
CODES = frozenset({
    "bad_ref", "ref_conflict", "unknown_kind", "kind_fields_invalid", "derived_supplied",
    "pointer_invalid", "artifact_mismatch", "illegal_transition", "person_required",
    "approval_missing", "reason_required", "read_only",
})


class Refused(ValueError):
    """A refused registration, transition or load. ``code`` is machine-readable; ``path`` names the field."""

    def __init__(self, code: str, message: str, path: str = "") -> None:
        if code not in CODES:
            raise ValueError(f"unknown refusal code {code!r}")
        super().__init__(message)
        self.code = code
        self.path = path

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": str(self), "path": self.path}


__all__ = ["CODES", "Refused"]
