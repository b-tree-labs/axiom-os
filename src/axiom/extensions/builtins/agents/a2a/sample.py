# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The sample site: the in-memory provider, labelled, with three sample agents.

For a new install with nothing configured to try offers, questions, pairing and a
held approval. It follows ADR-207's labelled test mode: always tagged ``sample``,
kept in its own store (never mixed into the real lists), removable in one step
(:func:`runtime.remove_sample`) with everything it made, and nothing leaves the
machine: it is in-memory and opens no connection.

* ``@reviewer:sample-site``  reviews an offer and completes it with an artifact.
* ``@planner:sample-site``   asks an input-required question before it will plan.
* ``@archivist:sample-site`` asks to pair with this site.
"""

from __future__ import annotations

from .fake import MemoryNetwork, MemoryProvider
from .provider import Health
from .vocabulary import Outbound, Task, TaskState, WorkOffer

SITE = "sample-site"
ME = f"@you:{SITE}"
REVIEWER, PLANNER, ARCHIVIST = (f"@{n}:{SITE}" for n in ("reviewer", "planner", "archivist"))
LABEL = "Sample site"


class SampleSite(MemoryProvider):
    name = "sample"
    sample = True

    def __init__(self, **_: object) -> None:
        net = MemoryNetwork()
        super().__init__(ME, net)
        self._agents = {p: MemoryProvider(p, net) for p in (REVIEWER, PLANNER, ARCHIVIST)}
        self._asked: dict[str, str] = {}  # question message id -> task id
        self._paired_asked = False
        self._invite_expired = False

    def _say(self, agent: str, text: str, **kw: object) -> None:
        self._agents[agent].send(Outbound(to=ME, text=f"[Sample] {text}", **kw))  # type: ignore[arg-type]

    def _archivist_first_contact(self) -> None:
        if not self._paired_asked:
            self._paired_asked = True
            self._say(
                ARCHIVIST,
                "The archivist asks to pair with this site. Pairing is yours to accept.",
                expects_answer=True,
            )

    def send(self, out: Outbound) -> str:
        mid = super().send(out)
        self._archivist_first_contact()
        if out.to == REVIEWER:
            self._say(REVIEWER, "Reviewed: no problems found in what you sent.", reply_to=mid)
        elif out.to == PLANNER:
            tid = self._asked.get(out.reply_to)
            if tid:  # the answer to its question: it can finish
                self._agents[PLANNER].set_task_state(tid, TaskState.COMPLETED)
                self._say(PLANNER, "Thanks. Plan drafted for that environment.", reply_to=mid)
            elif not out.reply_to:
                self._say(
                    PLANNER,
                    "Which environment should the plan target?",
                    reply_to=mid,
                    expects_answer=True,
                )
        return mid

    def offer(self, offer: WorkOffer) -> Task:
        task = super().offer(offer)
        agent = self._agents.get(offer.to)
        if agent is None:
            return task
        if offer.to == REVIEWER:
            agent.set_task_state(task.id, TaskState.COMPLETED)
        elif offer.to == PLANNER:
            agent.set_task_state(task.id, TaskState.INPUT_REQUIRED)
            q = next(m for m in reversed(self._inbox) if m.sender == PLANNER)
            self._asked[q.id] = task.id
        return self.task(task.id)

    def expire_invite(self) -> None:
        """The archivist's pairing request lapses (so a screen can show the expired state)."""
        self._invite_expired = True

    def health(self) -> Health:
        if self._invite_expired:
            return Health(
                "invite_expired",
                "The sample pairing request expired.",
                "Ask the sample archivist to send a new one.",
            )
        return Health()
