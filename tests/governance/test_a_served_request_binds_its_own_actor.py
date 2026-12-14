# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A served request is acted for by the person who made it, and by nobody else (#2676).

The actor binding used to be a thread-local, and nothing on a served path set it, so an
export-controlled turn from a signed-in person was refused as unattributed. The binding
is now a context variable that a request scope sets for its duration: it follows the work
into an asyncio task and into a thread started with a copy of the context, it is cleared
when the scope ends, and inside a served request the process-wide ``AXIOM_ACTOR`` never
stands in for the person.
"""

from __future__ import annotations

import asyncio
import contextvars
import threading

import pytest

from axiom.governance.simple import (
    AuthnUnavailable,
    acting_for,
    get_current_actor,
    request_actor_handle,
)


@pytest.fixture(autouse=True)
def _process_identity(monkeypatch):
    """A node that sets a process identity, which a served request must never borrow."""
    monkeypatch.setenv("AXIOM_ACTOR", "@process:node")


def test_the_bound_person_is_the_actor_inside_the_scope():
    with acting_for("@alice:example"):
        assert get_current_actor().handle == "@alice:example"
        assert request_actor_handle() == (True, "@alice:example")


def test_the_binding_is_cleared_when_the_scope_ends():
    with acting_for("@alice:example"):
        pass
    assert request_actor_handle() == (False, None)
    assert get_current_actor().handle == "@process:node"


def test_an_anonymous_request_never_borrows_the_process_identity():
    with acting_for(None):
        assert request_actor_handle() == (True, None)
        with pytest.raises(AuthnUnavailable):
            get_current_actor()


def test_a_thread_started_with_the_context_inherits_the_binding():
    seen: list = []
    with acting_for("@alice:example"):
        ctx = contextvars.copy_context()
        t = threading.Thread(target=lambda: ctx.run(lambda: seen.append(request_actor_handle())))
        t.start()
        t.join()
    assert seen == [(True, "@alice:example")]


def test_an_asyncio_task_inherits_the_binding():
    async def main():
        with acting_for("@alice:example"):
            return await asyncio.create_task(asyncio.sleep(0, result=request_actor_handle()))

    assert asyncio.run(main()) == (True, "@alice:example")


def test_two_concurrent_scopes_do_not_bleed():
    barrier = threading.Barrier(2)
    seen: dict[str, tuple] = {}

    def run(handle: str) -> None:
        with acting_for(handle):
            barrier.wait()
            seen[handle] = request_actor_handle()
            barrier.wait()

    threads = [threading.Thread(target=run, args=(h,)) for h in ("@a:example", "@b:example")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert seen == {"@a:example": (True, "@a:example"), "@b:example": (True, "@b:example")}
