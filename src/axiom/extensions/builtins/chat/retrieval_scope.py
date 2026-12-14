# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Whether a chat turn should retrieve documents: from the question's own words, no model call.

Document retrieval answers questions about documents and knowledge. A data, chart or table
question is answered by a data tool or a prebuilt chart, and passages retrieved beside it are
not only noise: a retrieved passage carries its labels into the route, so an unrelated labelled
report could move a plain data answer to a stricter tier.

Three kinds:

- ``data``: the words ask to be shown, tabulated or aggregated, or a prebuilt chart already
  matched, and nothing asks about a document. No retrieval.
- ``documents``: anything else, including a question that names neither. Retrieval as before.
- ``both``: data words and document words together. Retrieval runs, but a hit below
  :data:`MIN_SIMILARITY_BESIDE_DATA` is dropped before it is placed in the prompt, because only
  what is placed in the prompt changes the route.

Precision-first in the direction that keeps answers whole: an unsure question retrieves.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

DATA = "data"
DOCUMENTS = "documents"
BOTH = "both"

#: The least vector similarity a passage needs to be placed beside a data answer. A keyword-only
#: hit has no similarity to judge, so beside a data answer it counts as weak.
MIN_SIMILARITY_BESIDE_DATA = 0.5

_TABLE = re.compile(
    r"\btable\s+of\b|\bas\s+an?\s+table\b|\bin\s+an?\s+table\b|\b(tabulate|tabular|spreadsheet|csv)\b|"
    r"\blist\s+(every|all|each)\s+(day|days|hour|hours|week|weeks|month|months|time|times|run|runs|"
    r"reading|readings)\b|\bside\s+by\s+side\b",
    re.IGNORECASE,
)
_AGGREGATE = re.compile(
    r"\b(average|averages|mean|median|max|maximum|maxima|min|minimum|minima|peak|peaks|highest|"
    r"lowest|total|sum|how\s+many\s+times)\b",
    re.IGNORECASE,
)
_DOCUMENT = re.compile(
    r"\b(document|documents|docs?|report|reports|procedure|procedures|manual|manuals|policy|"
    r"policies|specification|paper|papers|memo|memos|minutes|handbook|guide|library|file|files|"
    r"pdfs?|section|chapter|appendix|cite|citation|citations|source|sources|according\s+to|"
    r"says?|said|describes?|described|explain|explains|requirement|requirements|regulation|"
    r"regulations|standard|standards|summari[sz]e|summary)\b|"
    r"^\s*(who|whom|whose|why|define)\b|\bwhat\s+does\b.*\bmean\b|\bmeaning\s+of\b|"
    r"\bhow\s+does\b.*\bwork\b|\bhow\s+do\s+i\b|\bwhat\s+is\s+an?\b|"
    r"\b(table|figure|appendix)\s+[a-z]?\d+\b",
    re.IGNORECASE,
)


#: Words that ask to be shown something, or for a transformation a chart or table carries.
_PICTURE = re.compile(
    r"\b(show|plot|chart|graph|draw|display|visuali[sz]e|compare|trend|over\s+time)\b|"
    r"\blook(ed)?\s+like\b|"
    r"\b(hourly|daily|weekly|monthly|histogram|scatter|heatmap|distribution|correlat\w*|versus|vs)\b",
    re.IGNORECASE,
)


def _asks_for_data(question: str) -> bool:
    return bool(_PICTURE.search(question) or _TABLE.search(question) or _AGGREGATE.search(question))


def question_kind(question: str, *, prebuilt_matched: bool = False) -> str:
    """``data``, ``documents`` or ``both`` for ``question`` (see the module docstring)."""
    text = str(question or "")
    documents = bool(_DOCUMENT.search(text))
    data = prebuilt_matched or _asks_for_data(text)
    if data and documents:
        return BOTH
    if data:
        return DATA
    return DOCUMENTS


def strong_enough(chunks: Sequence[Any], minimum: float = MIN_SIMILARITY_BESIDE_DATA) -> list[Any]:
    """The retrieved passages at or above ``minimum`` similarity, in their order."""
    return [c for c in chunks if float(getattr(c, "similarity", 0.0) or 0.0) >= minimum]


def note_kind(scope: Any, kind: str) -> None:
    """Record the turn's retrieval kind on ``turn_data``, where the turn's other facts are. Never raises."""
    try:
        ctx = getattr(getattr(scope, "session", None), "context", None)
        if isinstance(ctx, dict):
            turn_data = ctx.setdefault("turn_data", {})
            if isinstance(turn_data, dict):
                turn_data["retrieval"] = kind
    except Exception:  # noqa: BLE001 - a record of the decision never stops the turn
        pass


__all__ = [
    "BOTH",
    "DATA",
    "DOCUMENTS",
    "MIN_SIMILARITY_BESIDE_DATA",
    "note_kind",
    "question_kind",
    "strong_enough",
]
