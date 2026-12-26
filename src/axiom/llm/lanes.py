# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Each model keeps its own append-only lane (spec-routing-strategies C22; ADR-272 D2, D7; ADR-233).

A provider's prompt cache belongs to one model and one exact prefix. Handing a whole conversation to
another model for one hard question makes that model read the history uncached, and going back pays
again. With ``routing.lanes`` on, a conversation gives each model that serves it a thread that only
grows:

- the **home lane** holds the conversation as today;
- the **expert lane** is a stronger model that is given a **brief**, never the history. Its answer
  joins the home lane as an ordinary assistant turn, and the brief and the answer join the expert
  lane, so a second hard question extends the prefix the expert already cached.

A lane is a run under the run manager (``axiom.agents.runs``): it has a run id, its uses are bounded
and drawn from its grant, and each use leaves its own content-free row.

The brief is built by rule, with no model call: the question (with this turn's context tail), a
bounded projection of earlier turns (a summary that already exists, else the last turns up to a
turn and a token bound) and the open goal. It is the same bytes for the same inputs. What the expert
was given is recorded as sizes, counts and hashes, never as text.

Switching is priced (:func:`decide_lane`): input cost is uncached tokens times the price plus cached
tokens times the cached price, for the home model answering, the expert lane with a brief, and moving
the home lane, over this turn and the next. The class the kind of work asks for is a floor. When a
price is unknown the fixed rule stands: the home lane stays where it is and the hard turn takes the
expert lane.

Everything except :class:`LaneBook` is pure. The book is in-process and bounded, like the gateway's
memory of which model served a conversation: a restart starts every lane cold.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

#: The switch. Off, selection is exactly the model-fit rule's.
SETTING = "routing.lanes"

#: The rule code a plan carries when the expert lane took the call (``route_plan.RULES``).
RULE = "expert_lane"

#: The run capability a lane is submitted under.
CAPABILITY = "routing.lane.expert"

#: Bounds. ``routing.lanes.brief_turns``, ``.brief_tokens`` and ``.max_uses`` override the first two and the uses.
BRIEF_MAX_TURNS = 6
BRIEF_MAX_TOKENS = 2000
INLINE_RESULT_CHARS = 8000
READ_BUDGET = 3
READ_MAX_CHARS = 8000
MAX_USES = 8
LANE_MAX_TOKENS = 400_000

#: The price of a cached input token as a share of the input price when the entry declares none
#: (``cache_read_price``). Providers charge between 0.025 and 0.5 (ADR-272); the default is the
#: dearest, so a saving is never overstated.
DEFAULT_CACHED_RATIO = 0.5

#: What a brief is taken to cost in answer quality against the full history, on a 0 to 1 scale. A
#: declared prior, to be replaced by what the comparison harness measures on a site's questions.
BRIEF_QUALITY_LOSS = 0.25

#: Equal weights: the shipped ``balanced`` strategy (C12). A strategy's own balance replaces them.
DEFAULT_BALANCE: Mapping[str, float] = {"cost": 1.0, "quality": 1.0, "speed": 1.0}

_CHARS_PER_TOKEN = 4
_HEADER = "--- Brief for this question (built by rule from the conversation) ---"
_QUESTION = "--- The question ---"
_LANES = 4096


# ---------------------------------------------------------------------------
# Turns
# ---------------------------------------------------------------------------


def text_of(content: Any) -> str:
    """The words of a message's content: a string, or the text blocks of a list."""
    if isinstance(content, str):
        return content
    if isinstance(content, list | tuple):
        return "\n".join(
            str(b.get("text", ""))
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def tokens_of(value: Any) -> int:
    """A size estimate in tokens (four characters each), the same one the marker placer uses."""
    if isinstance(value, str):
        return len(value) // _CHARS_PER_TOKEN
    if isinstance(value, list | tuple):
        return sum(tokens_of(v) for v in value)
    if isinstance(value, dict):
        return sum(tokens_of(v) for v in value.values())
    return 0


def _is_question(message: Mapping[str, Any]) -> bool:
    if message.get("role") != "user":
        return False
    content = message.get("content")
    if isinstance(
        content, list | tuple
    ):  # a tool result carried as a user message is not a question
        return not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    return True


def split_turns(messages: Sequence[Mapping[str, Any]]) -> list[list[dict[str, Any]]]:
    """``messages`` as turns: each starts at a person's message and holds what followed it."""
    turns: list[list[dict[str, Any]]] = []
    for message in messages:
        if _is_question(message) or not turns:
            turns.append([dict(message)])
        else:
            turns[-1].append(dict(message))
    return turns


def _turn_text(turn: Sequence[Mapping[str, Any]], number: int) -> str:
    asked = text_of(turn[0].get("content")) if turn and turn[0].get("role") == "user" else ""
    answer = next(
        (
            text_of(m.get("content"))
            for m in reversed(turn)
            if m.get("role") == "assistant" and text_of(m.get("content")).strip()
        ),
        "",
    )
    lines = [f"[turn {number}] person: {asked}"]
    if answer:
        lines.append(f"[turn {number}] assistant: {answer}")
    return "\n".join(lines)


def _sha(value: Any) -> str:
    if not isinstance(value, str):
        value = json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
        )
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# The brief
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Brief:
    """What a model on another lane is given in place of the history."""

    #: The message sent: the brief's text, then the question as the person sent it.
    message: dict[str, Any]
    #: What was given, by reference: sizes, counts and hashes. No text.
    record: dict[str, Any]


def build_brief(
    messages: Sequence[Mapping[str, Any]],
    *,
    summary: str = "",
    goal: str = "",
    exclude: frozenset[int] | set[int] = frozenset(),
    max_turns: int = BRIEF_MAX_TURNS,
    max_tokens: int = BRIEF_MAX_TOKENS,
) -> Brief:
    """The brief for the newest question in ``messages``. Pure, and byte-stable for the same inputs.

    ``summary`` is a compaction summary that already exists (C7); when given it stands in for the
    earlier turns and nothing is summarised here. Otherwise the newest earlier turns are projected,
    oldest first, stopping before the turn that would pass ``max_turns`` or ``max_tokens``; a turn is
    never cut. ``exclude`` are turn numbers the receiving lane already holds. Tool calls and results
    of earlier turns are not projected: the person's words and the answer are.
    """
    turns = split_turns(messages)
    if not turns:
        raise ValueError("a brief needs a question")
    earlier, question = turns[:-1], turns[-1][0]
    parts = [_HEADER]
    if goal:
        parts.append(f"Open goal: {goal}")
    included: list[int] = []
    used = 0
    if summary:
        text = summary[: max_tokens * _CHARS_PER_TOKEN]
        used = tokens_of(text)
        parts.append("Summary of the earlier conversation:\n" + text)
    else:
        chosen: list[str] = []
        for number in range(len(earlier), 0, -1):
            if number in exclude:
                continue
            block = _turn_text(earlier[number - 1], number)
            cost = tokens_of(block)
            if len(included) >= max_turns or used + cost > max_tokens:
                break
            chosen.append(block)
            included.append(number)
            used += cost
        included.reverse()
        if chosen:
            parts.append("Earlier turns, oldest first:\n" + "\n".join(reversed(chosen)))
    held = len([n for n in exclude if 1 <= n <= len(earlier)])
    left_out = len(earlier) - len(included) - held
    if not summary and left_out:
        parts.append(f"Earlier turns not shown: {left_out}.")
    parts.append(_QUESTION)
    text = "\n\n".join(parts) + "\n"
    content = question.get("content")
    if isinstance(content, list | tuple):
        sent: Any = [{"type": "text", "text": text}, *content]
    else:
        sent = text + str(content or "")
    record = {
        "sha256": _sha(sent),
        "history_sha256": _sha([dict(m) for turn in earlier for m in turn]),
        "brief_chars": len(text),
        "brief_tokens": tokens_of(sent),
        "question_chars": len(text_of(content)),
        "projection_tokens": used,
        "turns_total": len(earlier),
        "turns_included": len(included),
        "first_turn": included[0] if included else None,
        "last_turn": included[-1] if included else None,
        "turns_in_lane": held,
        "summary_used": bool(summary),
        "goal": bool(goal),
        "max_turns": max_turns,
        "max_tokens": max_tokens,
    }
    return Brief(message={**question, "content": sent}, record=record)


def by_reference(
    rounds: Sequence[Mapping[str, Any]], *, inline_chars: int = INLINE_RESULT_CHARS
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """This turn's tool rounds with each result over ``inline_chars`` replaced by a typed summary and a
    handle (C7). Returns the rounds to send and the full results by handle."""
    out: list[dict[str, Any]] = []
    refs: dict[str, str] = {}
    for message in rounds:
        content = message.get("content")
        if (
            message.get("role") == "tool"
            and isinstance(content, str)
            and len(content) > inline_chars
        ):
            digest = _sha(content)
            handle = f"result:{digest[:12]}"
            refs[handle] = content
            head = content[: max(0, inline_chars // 4)]
            summary = f"[result by reference] handle={handle} chars={len(content)} sha256={digest[:12]}\n{head}"
            out.append({**message, "content": summary})
        else:
            out.append(dict(message))
    return out, refs


#: The one bounded tool a lane may be offered, in the shape of C7's ``read_result(handle, range)``.
READ_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "read_turns",
        "description": (
            "Read an earlier turn of this conversation by number (handle 'turn:<n>'), or a tool "
            "result passed by reference (handle 'result:<id>'). A small number of reads is allowed."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "handle": {"type": "string"},
                "range": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "optional [start, end) in characters",
                },
            },
            "required": ["handle"],
        },
    },
}


class LaneReader:
    """The bounded read behind :data:`READ_TOOL`: earlier turns by number, results by handle."""

    def __init__(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        refs: Mapping[str, str] | None = None,
        max_reads: int = READ_BUDGET,
        max_chars: int = READ_MAX_CHARS,
    ) -> None:
        self._earlier = split_turns(messages)[:-1]
        self._refs = dict(refs or {})
        self._left = max_reads
        self._max_chars = max_chars

    @staticmethod
    def _unmet(code: str, why: str, fix: str) -> dict[str, Any]:
        return {"ok": False, "unmet": [{"id": code, "why": why, "fix": fix}]}

    def read(self, handle: str, range: Sequence[int] | None = None) -> dict[str, Any]:  # noqa: A002 - C7's name
        """The text behind ``handle``, or the reason it was refused, as data."""
        if self._left <= 0:
            return self._unmet(
                "read_budget_exhausted",
                "this lane has used its reads",
                "answer from what was given",
            )
        kind, _, key = str(handle).partition(":")
        text: str | None = None
        if kind == "turn" and key.isdigit() and 1 <= int(key) <= len(self._earlier):
            text = _turn_text(self._earlier[int(key) - 1], int(key))
        elif kind == "result":
            text = self._refs.get(str(handle))
        if text is None:
            return self._unmet(
                "unknown_handle",
                f"nothing is held under {str(handle)!r}",
                "name an earlier turn or a given handle",
            )
        start, end = (int(range[0]), int(range[1])) if range and len(range) == 2 else (0, len(text))
        start = max(0, start)
        piece = text[start : min(end, start + self._max_chars)]
        self._left -= 1
        return {
            "ok": True,
            "handle": str(handle),
            "text": piece,
            "chars": len(text),
            "reads_left": self._left,
        }


# ---------------------------------------------------------------------------
# The price of a switch
# ---------------------------------------------------------------------------


def price_of(provider: Any) -> dict[str, Any]:
    """The provider facts pricing reads: the input price and the cached price as a share of it."""
    price = getattr(provider, "cost_per_1k_input", None)
    ratio = getattr(provider, "cache_read_price", None)
    return {
        "input_per_1k": float(price) if price is not None else None,
        "cached_ratio": float(ratio) if ratio is not None else DEFAULT_CACHED_RATIO,
        "ratio_declared": ratio is not None,
    }


def caches(provider: Any) -> bool:
    """Whether the entry is declared to cache a prefix. Nothing declared earns no credit (ADR-272 D1)."""
    from axiom.llm.cache_markers import facts_of

    facts = facts_of(provider)
    return facts is not None and facts.mode != "none"


@dataclass(frozen=True)
class LaneChoice:
    """What the lane rule chose for a turn whose work asks for more than the home model."""

    #: ``expert`` (a brief to the stronger model) or ``switch`` (the home lane moves to it).
    mode: str
    #: One of ``route_plan.LANE_REASONS``.
    reason: str
    #: The numbers the choice was made on, or None when a price was unknown.
    estimate: dict[str, Any] | None = None


def _option(
    uncached: int, cached: int, price: Mapping[str, Any], later: float, meets: bool
) -> dict[str, Any]:
    per_token = float(price["input_per_1k"]) / 1000.0
    now = (uncached + cached * float(price["cached_ratio"])) * per_token
    return {
        "uncached_tokens": int(uncached),
        "cached_tokens": int(cached),
        "cost_this_turn": round(now, 6),
        "cost_next_turn": round(later, 6),
        "cost": round(now + later, 6),
        "meets_class": meets,
    }


def decide_lane(
    *,
    home: Any,
    expert: Any,
    prefix_tokens: int,
    history_tokens: int,
    turn_tokens: int,
    brief_tokens: int,
    lane_tokens: int = 0,
    home_warm: bool = True,
    expert_warm: bool = False,
    balance: Mapping[str, float] | None = None,
) -> LaneChoice:
    """Choose between the expert lane with a brief and moving the home lane, on estimated input cost.

    ``prefix_tokens`` is the system text and tool definitions, ``history_tokens`` the earlier turns,
    ``turn_tokens`` this turn's question and rounds, ``brief_tokens`` the brief (it holds the question)
    and ``lane_tokens`` what the expert lane already holds. ``home_warm`` and ``expert_warm`` say
    whether that model has already served this conversation, so its prefix may be cached.

    Each option is priced over this turn and the next one (taken to be an everyday turn on the home
    lane, or on the expert when the home lane moved), because the cost of a switch is paid on the way
    back. "The home model answers" is priced and recorded, and is below the floor: the work asks for
    a class above it. The remaining two are scored on cost, on what a brief may lose in quality and
    on uncached tokens as time to the first token, weighted by ``balance``; the lowest score wins.
    """
    hp, ep = price_of(home), price_of(expert)
    if (
        not (hp["input_per_1k"] and ep["input_per_1k"])
        or hp["input_per_1k"] <= 0
        or ep["input_per_1k"] <= 0
    ):
        return LaneChoice("expert", "prices_unknown")
    weights = {
        **DEFAULT_BALANCE,
        **{k: float(v) for k, v in (balance or {}).items() if k in DEFAULT_BALANCE},
    }
    home_cached = caches(home)
    expert_cached = caches(expert)
    h_token, e_token = hp["input_per_1k"] / 1000.0, ep["input_per_1k"] / 1000.0
    full = prefix_tokens + history_tokens

    def later_home(cached: int, uncached: int) -> float:
        return (uncached + cached * hp["cached_ratio"]) * h_token

    warm_home = full if (home_cached and home_warm) else 0
    # After the home model answers, the next turn finds this one cached too.
    after_home = full + turn_tokens
    home_option = _option(
        full - warm_home + turn_tokens,
        warm_home,
        hp,
        later_home(after_home, turn_tokens)
        if home_cached
        else later_home(0, after_home + turn_tokens),
        False,
    )
    warm_expert = (prefix_tokens + lane_tokens) if (expert_cached and expert_warm) else 0
    expert_option = _option(
        prefix_tokens + lane_tokens - warm_expert + brief_tokens,
        warm_expert,
        ep,
        # The home lane never saw this turn's request: its cache holds what it held before.
        later_home(warm_home, full - warm_home + 2 * turn_tokens),
        True,
    )
    switch_option = _option(
        full + turn_tokens,
        0,
        ep,
        (
            ((full + turn_tokens) * ep["cached_ratio"] + turn_tokens) * e_token
            if expert_cached
            else (full + 2 * turn_tokens) * e_token
        ),
        True,
    )
    options = {"home": home_option, "expert": expert_option, "switch": switch_option}
    dearest = max(expert_option["cost"], switch_option["cost"]) or 1.0
    slowest = max(expert_option["uncached_tokens"], switch_option["uncached_tokens"]) or 1
    scores = {
        name: round(
            weights["cost"] * options[name]["cost"] / dearest
            + weights["quality"] * (BRIEF_QUALITY_LOSS if name == "expert" else 0.0)
            + weights["speed"] * options[name]["uncached_tokens"] / slowest,
            6,
        )
        for name in ("expert", "switch")
    }
    choice = "expert" if scores["expert"] <= scores["switch"] else "switch"
    estimate = {
        "options": options,
        "scores": scores,
        "choice": choice,
        "balance": weights,
        "brief_quality_loss": BRIEF_QUALITY_LOSS,
        "prices": {"home": hp, "expert": ep},
        "tokens": {
            "prefix": int(prefix_tokens),
            "history": int(history_tokens),
            "turn": int(turn_tokens),
            "brief": int(brief_tokens),
            "lane": int(lane_tokens),
        },
    }
    return LaneChoice(choice, "priced", estimate)


# ---------------------------------------------------------------------------
# The book of lanes
# ---------------------------------------------------------------------------


@dataclass
class Lane:
    """One model's thread in one conversation. ``messages`` only ever grows at its end."""

    run_id: str
    messages: list[dict[str, Any]] = field(default_factory=list)
    #: Home-lane turn numbers this lane answered.
    served: set[int] = field(default_factory=set)
    uses: int = 0
    #: The turn in flight: its number, its brief and what was last sent after the lane's messages.
    pending: dict[str, Any] | None = None


@dataclass(frozen=True)
class LaneRequest:
    """What to send on a lane for one call, and what was given, by reference."""

    messages: list[dict[str, Any]]
    brief: dict[str, Any]
    run_id: str
    use: int


class LaneBook:
    """The lanes of the conversations one gateway serves. Thread-safe, bounded, in this process."""

    def __init__(
        self, *, manager: Any = None, settings: Callable[[str, Any], Any] | None = None
    ) -> None:
        from axiom.agents.runs import RunManager

        self.manager = manager if manager is not None else RunManager()
        self._settings = settings or (lambda key, default: default)
        self._lanes: OrderedDict[tuple[str, str, str], Lane] = OrderedDict()
        self._lock = threading.RLock()

    def _number(self, name: str, default: int) -> int:
        try:
            return max(1, int(self._settings(name, default)))
        except (TypeError, ValueError):
            return default

    def lane(self, session: str, task: str, provider: str) -> Lane | None:
        with self._lock:
            return self._lanes.get((session, task, provider))

    def in_flight(self, session: str, task: str, provider: str, turn: int) -> bool:
        """Whether ``provider``'s lane holds ``turn`` of this conversation as the turn it is answering."""
        lane = self.lane(session, task, provider)
        return bool(lane and lane.pending and lane.pending["turn"] == turn)

    def has_room(self, session: str, task: str, provider: str) -> bool:
        """Whether the lane may be used again: its run is live and its grant is not spent."""
        lane = self.lane(session, task, provider)
        if lane is None:
            return True
        handle = self.manager.get(lane.run_id)
        if handle is None or handle.terminal:
            return False
        left = self.manager.remaining(lane.run_id)
        return left is None or (left.turns > 0 and left.tokens > 0)

    def tokens_held(self, session: str, task: str, provider: str) -> int:
        lane = self.lane(session, task, provider)
        return tokens_of(lane.messages) if lane else 0

    def _open(self, session: str, task: str, provider: str, principal: str) -> Lane | None:
        from axiom.governance.budget import BudgetEnvelope

        grant = BudgetEnvelope(
            turns=self._number("routing.lanes.max_uses", MAX_USES),
            tokens=LANE_MAX_TOKENS,
            dollars=float("inf"),
            wall_clock_seconds=float("inf"),
        )
        submitted = self.manager.submit(CAPABILITY, principal=principal or "@unknown", grant=grant)
        if not submitted.ok:
            return None
        self.manager.start(submitted.handle.id)
        lane = Lane(run_id=submitted.handle.id)
        self._lanes[(session, task, provider)] = lane
        while len(self._lanes) > _LANES:
            _key, old = self._lanes.popitem(last=False)
            self.manager.cancel(old.run_id, cause="lane_evicted")
        return lane

    def _settle(self, lane: Lane, turns: list[list[dict[str, Any]]]) -> None:
        """Append the turn that was in flight, with its answer as the home lane recorded it."""
        pending = lane.pending
        if pending is None or pending["turn"] >= len(turns):
            return
        lane.pending = None
        home_turn = turns[pending["turn"] - 1]
        last = home_turn[-1] if len(home_turn) > 1 else None
        if not last or last.get("role") != "assistant" or last.get("tool_calls"):
            return  # the turn never got an answer: the lane is what it was
        lane.messages.extend(pending["sent"])
        lane.messages.append(dict(last))
        lane.served.add(pending["turn"])

    def request(
        self,
        session: str,
        task: str,
        provider: str,
        messages: Sequence[Mapping[str, Any]],
        *,
        principal: str = "",
        summary: str = "",
        goal: str = "",
    ) -> LaneRequest | None:
        """The messages to send ``provider`` for the newest turn of ``messages``, on its own lane.

        The lane's earlier requests and answers come first, unchanged; then this turn's brief; then
        this turn's tool rounds as the caller holds them. A later call of the same turn gets the same
        brief. Returns None when the lane cannot be used (its grant is spent): the caller then sends
        the history as it would have.
        """
        turns = split_turns(messages)
        if not turns:
            return None
        number = len(turns)
        with self._lock:
            lane = self._lanes.get((session, task, provider)) or self._open(
                session, task, provider, principal
            )
            if lane is None:
                return None
            self._lanes.move_to_end((session, task, provider))
            self._settle(lane, turns)
            if lane.pending is None:
                if not self.manager.draw(lane.run_id, turns=1).ok:
                    return None
                lane.uses += 1
                brief = build_brief(
                    messages,
                    summary=summary,
                    goal=goal,
                    exclude=frozenset(lane.served),
                    max_turns=self._number("routing.lanes.brief_turns", BRIEF_MAX_TURNS),
                    max_tokens=self._number("routing.lanes.brief_tokens", BRIEF_MAX_TOKENS),
                )
                lane.pending = {"turn": number, "brief": brief}
            brief = lane.pending["brief"]
            rounds, refs = by_reference(turns[-1][1:])
            sent = [dict(brief.message), *rounds]
            lane.pending["sent"] = sent
            record = {
                **brief.record,
                "results_by_reference": len(refs),
                "lane_tokens": tokens_of(lane.messages),
            }
            return LaneRequest(
                [*(dict(m) for m in lane.messages), *sent], record, lane.run_id, lane.uses
            )

    def spent(self, session: str, task: str, provider: str, tokens: int) -> None:
        """Draw the tokens a use took from the lane's grant."""
        lane = self.lane(session, task, provider)
        if lane is not None and tokens > 0:
            self.manager.draw(lane.run_id, tokens=tokens)

    def abandon(self, session: str, task: str, provider: str) -> None:
        """The turn in flight was answered by somebody else: the lane keeps what it held."""
        with self._lock:
            lane = self._lanes.get((session, task, provider))
            if lane is not None:
                lane.pending = None


# ---------------------------------------------------------------------------
# What a conversation's cache did
# ---------------------------------------------------------------------------


def conversation_summary(
    session_id: str, rows: Sequence[Mapping[str, Any]] | None = None
) -> dict[str, Any]:
    """One conversation's cache use, from the content-free rows the model-fit seat wrote.

    ``cache_hit_ratio`` is cached input over all input, on the calls whose provider reported cache
    use; None when none did, which is not zero. ``tokens_reread_after_switch`` is the uncached input
    of the calls that moved the conversation to another model. ``turns_by_lane`` counts user turns.
    """
    if rows is None:
        from axiom.infra import routing_audit

        path = routing_audit.audit_path()
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        rows = [json.loads(line) for line in lines if line.strip()]
    mine = [
        r
        for r in rows
        if r.get("record") == "decision"
        and r.get("seat_id") == "model-fit"
        and r.get("session_id") == session_id
    ]
    reported = [r for r in mine if r.get("cached_input_tokens") is not None]
    cached = sum(int(r["cached_input_tokens"]) for r in reported)
    uncached = sum(int(r.get("uncached_input_tokens") or 0) for r in reported)
    switches = [r for r in mine if str(r.get("continuity", "")).startswith("switched")]
    by_lane: dict[str, int] = {}
    for r in mine:
        if r.get("continuity") == "same_turn" or r.get("lane_round"):
            continue  # a later call of a turn already counted
        lane = str(r.get("lane") or "home")
        by_lane[lane] = by_lane.get(lane, 0) + 1
    return {
        "session_id": session_id,
        "calls": len(mine),
        "cache_reported_calls": len(reported),
        "cached_input_tokens": cached,
        "uncached_input_tokens": uncached,
        "cache_write_tokens": sum(int(r.get("cache_write_tokens") or 0) for r in reported),
        "cache_hit_ratio": round(cached / (cached + uncached), 4)
        if reported and (cached + uncached)
        else None,
        "switches": len(switches),
        "tokens_reread_after_switch": sum(
            int(r.get("uncached_input_tokens") or r.get("input_tokens") or 0) for r in switches
        ),
        "turns_by_lane": by_lane,
    }


__all__ = [
    "BRIEF_MAX_TOKENS",
    "BRIEF_MAX_TURNS",
    "BRIEF_QUALITY_LOSS",
    "CAPABILITY",
    "DEFAULT_BALANCE",
    "DEFAULT_CACHED_RATIO",
    "READ_TOOL",
    "RULE",
    "SETTING",
    "Brief",
    "Lane",
    "LaneBook",
    "LaneChoice",
    "LaneReader",
    "LaneRequest",
    "build_brief",
    "by_reference",
    "caches",
    "conversation_summary",
    "decide_lane",
    "price_of",
    "split_turns",
    "text_of",
    "tokens_of",
]
