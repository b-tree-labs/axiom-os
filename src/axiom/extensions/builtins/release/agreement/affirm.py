# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A conservative reading of a short reply. Rules only, no model call.

The reading can say yes, say no/hold, or say it cannot tell. Only a short reply
that opens with an affirmative phrase and carries no hedge is a yes. Anything
that looks like a question, a condition or a long explanation cannot be told, and
"cannot tell" blocks. Quoted text and code blocks are removed first, so words the
owner pasted from somewhere else are never the owner's words.
"""

from __future__ import annotations

import re

YES = "yes"
HOLD = "hold"
UNCLEAR = "unclear"

#: A yes this short is a reply to the message just above it; a longer one is a conversation.
MAX_YES_WORDS = 14

_FENCE = re.compile(r"```.*?(```|$)", re.DOTALL)
#: The harness closes a paste with the id it opened it with. A close tag without that id is part
#: of the paste, so pasted text cannot end its own block and speak as the owner after it.
_PASTED = re.compile(
    r"<pasted_content\s+id=\"([^\"]*)\"[^>]*>.*?(?:</pasted_content\s+id=\"\1\"\s*>|$)"
    r"|<pasted_content\b.*(?:</pasted_content[^>]*>|$)",
    re.DOTALL,
)
#: Blocks the harness or a tool may add to a person's row. Cut to the last close tag.
_INJECTED = re.compile(
    r"<(system-reminder|task-notification|cross-session-message|artifact-[\w-]+|local-command-[\w-]+|"
    r"bash-[\w-]+|command-[\w-]+)\b.*(?:</\1>|$)",
    re.DOTALL,
)
_IMAGE = re.compile(r"\[Image[^\]]*\]")

_AFFIRM_OPENINGS = (
    "yes",
    "yep",
    "yeah",
    "yup",
    "sure",
    "ok",
    "okay",
    "approved",
    "approve",
    "go ahead",
    "go for it",
    "go",
    "do it",
    "build it",
    "ship it",
    "land it",
    "merge it",
    "tag it",
    "release it",
    "deploy it",
    "looks good",
    "lgtm",
    "sounds good",
    "proceed",
    "confirmed",
    "agreed",
    "correct",
    "that works",
    "perfect",
    "great",
    "good",
    "fine",
    "please do",
    "please proceed",
    "make it so",
    "run it",
    "start",
    "begin",
    "continue",
)
_OPENING = re.compile(
    r"^(?:"
    + "|".join(re.escape(p) for p in sorted(_AFFIRM_OPENINGS, key=len, reverse=True))
    + r")\b[\s,.!:;-]*",
    re.IGNORECASE,
)
_HEDGE = re.compile(
    r"\b(but|except|only|unless|if|though|although|however|maybe|perhaps|not|wait|hold|before|first|"
    r"instead|rather|what|why|how|when|where|which|who|should|could|would|can|do you|are you|is it)\b|n't|\?",
    re.IGNORECASE,
)
_FOLLOWING = frozenset(
    [
        "and",
        "then",
        "also",
        "it",
        "that",
        "this",
        "them",
        "these",
        "those",
        "all",
        "both",
        "everything",
        "everything's",
        "please",
        "now",
        "thanks",
        "thank",
        "you",
        "land",
        "lands",
        "merge",
        "merged",
        "tag",
        "tags",
        "build",
        "builds",
        "ship",
        "release",
        "deploy",
        "push",
        "open",
        "the",
        "pr",
        "prs",
        "pull",
        "request",
        "go",
        "ahead",
        "do",
        "yes",
        "yep",
        "yeah",
        "ok",
        "okay",
        "sure",
        "approve",
        "approved",
        "looks",
        "good",
        "great",
        "proceed",
        "with",
        "as",
        "is",
        "one",
        "two",
        "three",
        "work",
        "plan",
        "change",
        "changes",
        "up",
        "me",
        "for",
        "team",
        "over",
        "done",
        "really",
        "definitely",
        "absolutely",
        "exactly",
        "right",
        "correct",
        "perfect",
        "fine",
        "s",
        "ll",
        "ve",
    ]
)
_HOLD = re.compile(
    r"\b(hold|wait|stop|pause|cancel|abort|revert|undo|scrap|never ?mind|reject|rejected|"
    r"don't|do not|dont|not yet|not now)\b|^\W*(no|nope|nah)(?=\W*$|[,.!;:]|\s+(wait|stop|don't|do|not|hold|let|please|cancel|revert))",
    re.IGNORECASE,
)
#: "no problem", "no worries" and the like are not a refusal.
_NOT_A_NO = re.compile(r"\bno (problem|worries|rush|doubt)\b", re.IGNORECASE)


def owner_words(text: str) -> str:
    """The reply without quoted lines, code fences, pasted or injected blocks, or image markers."""
    text = _PASTED.sub(" ", text)
    text = _INJECTED.sub(" ", text)
    text = _FENCE.sub(" ", text)
    text = _IMAGE.sub(" ", text)
    kept = [line for line in text.splitlines() if not line.lstrip().startswith(">")]
    return re.sub(r"\s+", " ", " ".join(kept)).strip()


def reading(text: str) -> str:
    """``yes``, ``hold`` (a no, a stop, a wait) or ``unclear``."""
    words = owner_words(text)
    if not words:
        return UNCLEAR
    lowered = _NOT_A_NO.sub(" ", words)
    opening = _OPENING.match(lowered)
    if opening is None:
        # A refusal that does not open with a yes-word is still a refusal.
        return HOLD if len(words.split()) <= MAX_YES_WORDS and _HOLD.search(lowered) else UNCLEAR
    rest = lowered[opening.end() :]
    if len(words.split()) > MAX_YES_WORDS or "?" in words:
        return UNCLEAR
    if _HEDGE.search(rest):
        return UNCLEAR
    # What follows a yes may only be more agreement or an action word the owner is
    # approving. A new instruction ("go look at the dashboard") is not a yes.
    tokens = re.findall(r"[a-z0-9']+", rest)
    if any(token not in _FOLLOWING for token in tokens):
        return UNCLEAR
    return YES


_CLAUSE = re.compile(r"(?<=[.!?;])\s+")
#: "land #12", "please merge #12 and #13", "approved: #12": an order that names the pull request.
_ORDER = re.compile(
    r"^\W*(?:(?:yes|ok|okay|and|then|also|please|go ahead and)\W+)*(?:approved?|land|merge|ship)\b",
    re.IGNORECASE,
)
#: A word that makes an order a condition, a question or its opposite.
_NOT_AN_ORDER = re.compile(
    r"\b(but|except|only|unless|if|though|although|however|maybe|perhaps|not|never|wait|hold|stop|before|after|"
    r"until|once|when|instead|rather|actually|yet|later|soon|tomorrow|tonight|next|"
    r"(?:mon|tues|wednes|thurs|fri|satur|sun)day|why|how|what|which|who|should|could|would|can|did|does)\b|n't|\?",
    re.IGNORECASE,
)


#: "approve 12 and 13", "yes for 12": the numbers straight after the order, and nothing they count.
_BARE = re.compile(
    r"^\W*(?:(?:yes|ok|okay|and|then|also|please)\W+)*(?:(?:approved?|land|merge|ship)|yes (?:for|to|on))\W+"
    r"(\d+(?:(?:\s*,\s*|\s+and\s+)\d+)*)(?=\s*(?:$|[.;!,]|and\b|to (?:land|merge|ship)\b))",
    re.IGNORECASE,
)


def orders_number(clause: str, pr: int) -> bool:
    """Does the clause order this number landed, without a "#"? The session check still applies."""
    found = _BARE.match(clause)
    return bool(found) and str(pr) in re.findall(r"\d+", found.group(1))


def names_pull(text: str, *, repo: str, pr: int) -> bool:
    """Does the text name this pull request? A link to another repository's is not this one."""
    links = re.findall(r"([\w.-]+/[\w.-]+)/pull/(\d+)", text)
    if any(name.lower() == repo.lower() and int(n) == pr for name, n in links):
        return True
    if any(int(n) == pr for _name, n in links):
        return False
    return bool(
        re.search(
            rf"(?<![\w/])#{pr}\b|\b(?:pr|pull request|pull)\s*#?{pr}\b|(?<![\w.-])/pull/{pr}\b",
            text,
            re.I,
        )
    )


def agreeing_words(text: str, *, repo: str = "", pr: int = 0) -> tuple[str, bool]:
    """The owner's words that agree, and whether they name the pull request themselves.

    Two shapes, no model: the whole message is a yes, or one clause orders this pull request
    landed by number. A yes with more after it is not one: the rest may answer another question
    or set a condition. Only the words that agree are returned, so nothing else is ever quoted.
    """
    words = owner_words(text)
    if not words:
        return "", False
    clauses = [clause.strip() for clause in _CLAUSE.split(words) if clause.strip()]
    if repo and pr:
        for at, clause in enumerate(clauses):
            after = " ".join(clauses[at + 1 :])
            if (
                (
                    orders_number(clause, pr)
                    or (_ORDER.match(clause) and names_pull(clause, repo=repo, pr=pr))
                )
                and not _NOT_AN_ORDER.search(clause)
                and not _HOLD.search(after)
                and not _NOT_AN_ORDER.search(" ".join(clauses[at + 1 : at + 2]))
            ):
                return clause, True
    if reading(text) == YES:
        return words, False
    return "", False


_OFFER = re.compile(
    r"\b(?:shall|should|may|can) (?:i|we|rivet)\b|\b(?:want|like) (?:me|us|rivet) to\b"
    r"|\b(?:ok|okay|good|ready|happy) (?:for me )?to\b"
    r"|^\W*(?:approve|land|merge|ship|build|implement|start|go ahead|proceed)\b",
    re.IGNORECASE,
)
_LANDING = re.compile(r"\b(?:land|merge|ship|approve)(?:ing)?\b|\bmerging\b", re.IGNORECASE)
#: Words that make a question a choice, or ask for the opposite of the work.
_CHOICE = re.compile(
    r"\b(or|which|not|never|no|hold|wait|stop|instead|rather|delay|postpone|close|revert)\b|n't",
    re.IGNORECASE,
)
_POINTS_BACK = re.compile(r"\b(it|this|that|them|these)\b|^\W*\w+\s*\?$", re.IGNORECASE)
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")


def is_question(sentence: str) -> bool:
    return sentence.rstrip(" *_)`\"'").endswith("?")


def asked(proposal: str, reply: str) -> str:
    """The part of the assistant's message a bare yes answers, or "" when it cannot be told.

    A yes covers what was asked and not everything the message mentions: a status report that
    names a pull request, followed by a question about something else, asks nothing about it.
    So the message must hold exactly one question, and that question must offer to do the work.
    One that points back ("Shall I land it?") is read with the sentence before it. A message
    with no question is answered only by a reply that says what to do ("build it").
    """
    sentences = [part.strip() for part in _SENTENCE.split(proposal) if part.strip()]
    questions = [i for i, part in enumerate(sentences) if is_question(part)]
    if not questions:
        return (
            proposal
            if _ORDER.match(reply) or re.match(r"^\W*(yes\W+)?build\b", reply, re.I)
            else ""
        )
    if len(questions) > 1:
        return ""
    at = questions[0]
    question = sentences[at]
    bare = _WAIVER.sub(" ", re.sub(r"https?://\S+", " ", question))
    if not _OFFER.search(question) or _CHOICE.search(bare):
        return ""
    if at and _POINTS_BACK.search(question) and not re.search(r"/pull/\d+|#\d+", question):
        return f"{sentences[at - 1]} {question}"
    return question


def asks_landing(focus: str, reply: str) -> bool:
    """Was the yes to landing it? Asked only of a pull request that was already there: a yes
    to more work on it is not a yes to land it."""
    return bool(
        _LANDING.search(reply)
        or any(_LANDING.search(s) for s in _SENTENCE.split(focus) if is_question(s))
    )


def other_pulls(focus: str, *, work: str, pr: int) -> bool:
    """Another pull request or ticket is named beside this one, so "it" could be either."""
    named = {int(n) for n in re.findall(r"(?:#|/pull/|/issues/)(\d+)\b", focus)}
    return bool(named - {pr} - {int(n) for n in re.findall(r"#(\d+)", work)})


#: What the owner says when the work is no longer wanted.
_DROPPED = re.compile(r"\b(?:close|drop|abandon|revert|undo|scrap)\b", re.IGNORECASE)


def is_hold(text: str, *, pr: int, branch: str = "", work_terms: tuple[str, ...] = ()) -> bool:
    """Does a later message take the agreement back? Errs toward yes, because a void only blocks.

    A short message with a hold word voids, wherever it was said. A longer one voids
    only when it names this pull request, its branch or its work.
    """
    words = owner_words(text)
    if _DROPPED.search(words) and re.search(rf"(?<![\w.]){pr}\b", words):
        return True
    if not words or not _HOLD.search(_NOT_A_NO.sub(" ", words)):
        return False
    if len(words.split()) <= 12:
        return True
    lowered = words.lower()
    if re.search(rf"(?<![\w/])#{pr}\b|/pull/{pr}\b|\bpr {pr}\b|\bpull request {pr}\b", lowered):
        return True
    if branch and branch.lower() in lowered:
        return True
    hits = [t for t in work_terms if t and t.lower() in lowered]
    return len(hits) >= 2


# --- naming the work and the irreversible actions ---------------------------

_STOP = frozenset(
    [
        "the",
        "a",
        "an",
        "and",
        "or",
        "of",
        "to",
        "for",
        "in",
        "on",
        "at",
        "by",
        "with",
        "from",
        "this",
        "that",
        "it",
        "its",
        "is",
        "are",
        "be",
        "as",
        "into",
        "onto",
        "per",
        "via",
        "add",
        "adds",
        "added",
        "make",
        "makes",
        "build",
        "builds",
        "change",
        "changes",
        "new",
        "use",
        "uses",
        "using",
        "work",
    ]
)

#: Each irreversible action and the words that name it. A yes to a message that
#: names none of these does not cover the action.
ACTION_WORDS: dict[str, tuple[str, ...]] = {
    "release": (
        "release",
        "releasing",
        "publish",
        "ship the release",
        "cut the release",
        "cut a release",
    ),
    "tag": ("tag", "tags", "tagging", "tagged", "retag"),
    "node_change": (
        "deploy",
        "deploying",
        "rollout",
        "roll out",
        "roll back",
        "rollback",
        "node",
        "restart",
        "install on",
    ),
    "secrets": (
        "secret",
        "secrets",
        "credential",
        "credentials",
        "vault",
        "rotate",
        "rotation",
        "api key",
        "token",
    ),
    "delete_data": (
        "delete",
        "deleting",
        "drop",
        "purge",
        "wipe",
        "truncate",
        "destroy",
        "remove the data",
        "destructive",
    ),
    "permissions": ("permission", "permissions", "iam", "rbac", "access rights", "access control"),
    # Not a step: a review RIVET itself waits on, which the owner may say not to wait for.
    "waive_review": ("without waiting", "without review", "without a review", "skip the review"),
}


def content_words(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9][a-z0-9_/.\-]{2,}", text.lower())
    return [w for w in dict.fromkeys(words) if w not in _STOP and len(w) >= 4]


def names_work(message: str, *, work: str, pr: int, branch: str = "") -> bool:
    """Does the assistant's message say what the work is? A ticket, the branch, or most of its words."""
    lowered = message.lower()
    if re.search(rf"(?<![\w/])#{pr}\b|/pull/{pr}\b", lowered):
        return True
    if branch and branch.lower() in lowered:
        return True
    tickets = re.findall(r"#\d{2,}", work)
    if tickets:
        return all(t in message for t in tickets)
    wanted = content_words(work)
    if not wanted:
        return False
    present = [w for w in wanted if w in lowered]
    if len(wanted) == 1:
        return bool(present)
    return len(present) >= 2 and len(present) / len(wanted) >= 0.6


_WAIVER = re.compile(r"\bwithout (waiting\b.*|(\S+ ){0,2}review)", re.IGNORECASE)
_NEGATED = re.compile(r"\b(not|never|without|no)\b|n't", re.IGNORECASE)


def asks_action(proposal: str, action: str) -> bool:
    """Did the message the owner answered ask about this step? Only a question counts.

    A step mentioned in passing ("I will deploy later") was not asked, so a yes does not
    cover it, and neither does one the question ruled out ("land it without deploying?").
    """
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", proposal):
        if not sentence.rstrip(" *_)`\"'").endswith("?"):
            continue
        if action != "waive_review" and _NEGATED.search(_WAIVER.sub(" ", sentence)):
            continue
        if names_action(sentence, action):
            return True
    return False


def names_action(text: str, action: str) -> bool:
    words = ACTION_WORDS.get(action, (action.replace("_", " "),))
    lowered = text.lower()
    if action == "waive_review" and _WAIVER.search(text):
        return True
    return any(re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", lowered) for w in words)
