# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The ref: ``corral:<name>@<revision>`` (spec-model-corral 2.1).

``<name>`` is lowercase kebab, at most 200 characters, with at most one namespace prefix
(``<namespace>/<name>``). ``<revision>`` is any string without ``@`` or whitespace, at most 100
characters. Any other string is not a ref.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .errors import Refused

PREFIX = "corral:"
_KEBAB = r"[a-z0-9]+(?:-[a-z0-9]+)*"
_NAME = re.compile(rf"^(?:{_KEBAB}/)?{_KEBAB}$")
_REVISION = re.compile(r"^[^@\s]{1,100}$")
MAX_NAME = 200


@dataclass(frozen=True)
class Ref:
    name: str
    revision: str

    def __str__(self) -> str:
        return format_ref(self.name, self.revision)


def valid_name(name: str) -> bool:
    return isinstance(name, str) and len(name) <= MAX_NAME and bool(_NAME.match(name))


def parse(text: str) -> Ref:
    """Parse a ref, or refuse with ``bad_ref``."""
    if not isinstance(text, str) or not text.startswith(PREFIX) or text.count("@") != 1:
        raise Refused("bad_ref", f"{text!r} is not a ref; a ref is corral:<name>@<revision>")
    name, revision = text[len(PREFIX):].split("@", 1)
    if not valid_name(name):
        raise Refused("bad_ref", f"{name!r} is not a name: lowercase kebab, at most {MAX_NAME} characters, "
                                 "with at most one namespace prefix")
    if not _REVISION.match(revision):
        raise Refused("bad_ref", f"{revision!r} is not a revision: 1 to 100 characters, no '@' or whitespace")
    return Ref(name, revision)


def format_ref(name: str, revision: str) -> str:
    return f"{PREFIX}{name}@{revision}"


def is_ref(text: str) -> bool:
    try:
        parse(text)
    except Refused:
        return False
    return True


def slug(text: str) -> str:
    """A lowercase kebab name from free text (for read adapters naming legacy entries)."""
    out = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")
    return out[:MAX_NAME].rstrip("-") or "unnamed"


__all__ = ["MAX_NAME", "PREFIX", "Ref", "format_ref", "is_ref", "parse", "slug", "valid_name"]
