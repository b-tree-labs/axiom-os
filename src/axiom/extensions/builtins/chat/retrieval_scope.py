# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Whether a chat turn should retrieve documents: from the question's own words, no model call.

Document retrieval answers questions about documents and knowledge. A data, chart or table
question is answered by a data tool or a prebuilt chart, and passages retrieved beside it are
not only noise: a retrieved passage carries its labels into the route, so an unrelated labelled
report could move a plain data answer to a stricter tier.

Four kinds:

- ``conversation``: a greeting, thanks, an acknowledgement or a farewell and nothing else
  ("good morning", "thanks!", "ok", "bye", optionally followed by the assistant's name). No
  embedding, no retrieval, no sources: there is nothing in the documents to find.
- ``data``: the words ask to be shown, tabulated or aggregated, or a prebuilt chart already
  matched, and nothing asks about a document. No retrieval.
- ``documents``: anything else, including a question that names neither. Retrieval runs, and a
  passage only the vector ranking found, with similarity below :data:`MIN_SIMILARITY_FOR_DOCUMENTS`,
  is never placed in the prompt or cited. A passage a keyword ranking found is kept whatever its
  vector score (a keyword-only hit has none: 0.0). The floor is applied inside the shared
  retriever, so every surface returns the same list for the same question.
- ``both``: data words and document words together. Retrieval runs, but a hit below
  :data:`MIN_SIMILARITY_BESIDE_DATA` is dropped before it is placed in the prompt, because only
  what is placed in the prompt changes the route.

Precision-first in the direction that keeps answers whole: an unsure question retrieves. The
conversation matcher is whole-message only, so anything asked after a greeting ("good morning,
what is ...?") is not conversation.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from axiom.rag.retriever import MIN_VECTOR_ONLY_SIMILARITY

CONVERSATION = "conversation"
DATA = "data"
DOCUMENTS = "documents"
BOTH = "both"

#: The least vector similarity a passage needs to be placed beside a data answer. A keyword-only
#: hit has no similarity to judge, so beside a data answer it counts as weak.
MIN_SIMILARITY_BESIDE_DATA = 0.5

#: The least vector similarity a passage needs, for a documents question, to be placed in the
#: prompt and cited when only the vector ranking found it. It is the shared retriever's floor
#: (``axiom.rag.retriever.MIN_VECTOR_ONLY_SIMILARITY``, applied in ``retrieve()``), so chat, the
#: search tool, MCP and the CLI agree. Deliberately low (0.15, the agent's existing "weak best
#: match" line): it removes only passages nearly orthogonal to the question, and embedders differ
#: in range (some score related text at 0.3 to 0.4), so a higher floor would cost real answers. A
#: passage any keyword, identifier or name ranking also found is kept whatever its vector score:
#: the words matched, and keyword-only retrieval (a corpus in ``keyword_only_corpora``, or no
#: embedding provider, where every similarity is 0.0) is unchanged.
MIN_SIMILARITY_FOR_DOCUMENTS = MIN_VECTOR_ONLY_SIMILARITY

#: A whole message that is only a pleasantry, matched against the message with case and
#: punctuation folded away. Never a prefix match: anything asked after it is not small talk.
_PLEASANTRY = re.compile(
    r"^(?:(?:good\s+)?(?:morning|afternoon|evening)|good\s+day|hi|hiya|hello|hey|howdy|yo|greetings|"
    r"hi\s+there|hello\s+there|hey\s+there|"
    r"thanks?(?:\s+(?:you|a\s+lot|so\s+much))?(?:\s+(?:so|very)\s+much)?|thank\s+you(?:\s+(?:so|very)\s+much)?|"
    r"thx|ty|cheers|much\s+appreciated|appreciate\s+it|"
    r"ok|okay|k|kk|got\s+it|sounds\s+good|great|cool|nice|perfect|awesome|understood|sure|alright|"
    r"(?:ok|okay|cool|great|perfect)\s+thanks?(?:\s+you)?|"
    r"bye|goodbye|good\s+bye|bye\s+bye|see\s+you(?:\s+(?:later|soon|tomorrow))?|see\s+ya|later|"
    r"take\s+care|have\s+a\s+good\s+(?:one|day|night|evening|weekend)|good\s+night)$"
)
#: Words that may follow a pleasantry without a comma ("thanks axi", "hi all"). After a comma any
#: one short word is taken as a name ("good morning, Sam"); without one, only these, so "morning
#: readings" stays a question.
_ADDRESSEES = frozenset({"axi", "assistant", "bot", "all", "everyone", "everybody", "folks", "team", "friend"})
_NAME = re.compile(r"^[a-z][a-z0-9_.-]{0,20}$")
_PUNCTUATION = re.compile(r"[^\w\s,'-]+")


def _fold(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("'", "")).strip(" ,")


def is_conversation(text: str) -> bool:
    """True when ``text`` is only a greeting, thanks, acknowledgement or farewell."""
    lowered = _PUNCTUATION.sub(" ", str(text or "").lower())
    if not lowered.strip() or len(lowered.strip()) > 48:
        return False
    folded = _fold(lowered.replace(",", " "))
    if _PLEASANTRY.match(folded):
        return True
    # A pleasantry followed by a name: after a comma any one short word, else a known addressee.
    if "," in lowered:
        head, _, tail = lowered.rpartition(",")
        if _PLEASANTRY.match(_fold(head.replace(",", " "))) and _NAME.match(_fold(tail)):
            return True
    body, _, last = folded.rpartition(" ")
    return bool(body and last in _ADDRESSEES and _PLEASANTRY.match(body))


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
    """``conversation``, ``data``, ``documents`` or ``both`` for ``question`` (module docstring)."""
    text = str(question or "")
    if not prebuilt_matched and is_conversation(text):
        return CONVERSATION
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
    "CONVERSATION",
    "DATA",
    "DOCUMENTS",
    "MIN_SIMILARITY_BESIDE_DATA",
    "MIN_SIMILARITY_FOR_DOCUMENTS",
    "is_conversation",
    "note_kind",
    "question_kind",
    "strong_enough",
]
