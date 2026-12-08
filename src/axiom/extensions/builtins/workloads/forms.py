# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The five forms one party's wish of another can take (ADR-297 D0).

Three questions change what the system must do: is a result owed, must another
party agree to take it on, and does it outlive the exchange. They separate a
call, a run and a workload. An event and a message answer all three the same
way (nothing is owed, nobody accepts, nothing outlives), and differ only in
whether there is an addressee, so :func:`classify` takes that as a fourth,
defaulted argument.

Nothing here runs or sends anything. A conformance test states what an exchange
is and asks :func:`classify` what form that warrants.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Form(str, Enum):
    EVENT = "event"
    MESSAGE = "message"
    CALL = "call"
    RUN = "run"
    WORKLOAD = "workload"


#: Lightest to heaviest: what each form asks of the system and of the other party.
_WEIGHT = {form: i for i, form in enumerate(Form)}


class FormError(ValueError):
    """The answers describe no form. Nothing is guessed."""


class PromotionRefused(ValueError):
    """A change of form that is not one of the three allowed promotions."""


def classify(
    *,
    result_owed: bool,
    must_accept: bool,
    outlives_exchange: bool,
    addressed: bool = True,
) -> Form:
    """The form an exchange is, from the three questions.

    ``must_accept`` is the only thing that makes a workload: a party other than
    the requester must take responsibility. Size, slowness and importance are
    not arguments here because they do not decide it.
    """
    if not addressed:
        if result_owed or must_accept:
            raise FormError(
                "an exchange with no addressee is an event, and nobody owes an event's "
                "sender a result or an acceptance; address it to the party that must answer"
            )
        if outlives_exchange:
            raise FormError(
                "an event is over when it is published; work that outlives the exchange "
                "is a run under the caller's own authority"
            )
        return Form.EVENT
    if must_accept:
        if not result_owed:
            raise FormError(
                "another party cannot be asked to take responsibility for work that owes "
                "no result; something that expects an answer and is owed none is a message"
            )
        return Form.WORKLOAD
    if outlives_exchange:
        return Form.RUN
    if result_owed:
        return Form.CALL
    return Form.MESSAGE


@dataclass(frozen=True)
class Promotion:
    source: Form
    target: Form
    when: str


#: The three allowed promotions. Each is explicit, never inferred from wording.
PROMOTIONS: tuple[Promotion, ...] = (
    Promotion(
        Form.MESSAGE,
        Form.WORKLOAD,
        "the receiver answers that this is work and names the kind to offer",
    ),
    Promotion(
        Form.CALL,
        Form.RUN,
        "the call cannot finish inside the exchange, so the dispatcher returns a handle; "
        "authority does not change",
    ),
    Promotion(
        Form.RUN,
        Form.WORKLOAD,
        "the run needs what the caller does not hold: another steward's responsibility, "
        "another node's capacity, or a ceiling the caller's own executor is under",
    ),
)

_ALLOWED = {(p.source, p.target): p for p in PROMOTIONS}


def promote(source: Form, target: Form) -> Promotion:
    """The promotion from ``source`` to ``target``, or :class:`PromotionRefused`."""
    found = _ALLOWED.get((Form(source), Form(target)))
    if found is None:
        allowed = "; ".join(f"{p.source.value} to {p.target.value}" for p in PROMOTIONS)
        raise PromotionRefused(
            f"{Form(source).value} to {Form(target).value} is not a promotion; "
            f"the promotions are {allowed}"
        )
    return found


def heavier_than_needed(used: Form, warranted: Form) -> bool:
    """True when ``used`` asks more of the system than the exchange warrants.

    A workload where a call or an event would do is the case ADR-297 D8 fails.
    """
    return _WEIGHT[Form(used)] > _WEIGHT[Form(warranted)]


__all__ = [
    "PROMOTIONS",
    "Form",
    "FormError",
    "Promotion",
    "PromotionRefused",
    "classify",
    "heavier_than_needed",
    "promote",
]
