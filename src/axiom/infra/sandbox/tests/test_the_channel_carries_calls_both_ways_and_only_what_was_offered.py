# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-20261207-1637 D4: framed JSON-RPC over a dedicated descriptor pair, calls both ways."""

from __future__ import annotations

import os
import threading

import pytest

from axiom.infra.sandbox import channel as ch


def _pair(node_offers=None, guest_offers=None, **node_kw):
    """A node end and a guest end joined by two pipes; the guest serves on a thread."""
    g_in, n_out = os.pipe()
    n_in, g_out = os.pipe()
    holder = {}
    guest_offers = guest_offers(holder) if callable(guest_offers) else (guest_offers or {})
    guest = ch.Channel(g_in, g_out, offered=guest_offers)
    holder["c"] = guest
    node = ch.Channel(n_in, n_out, offered=node_offers or {}, **node_kw)
    t = threading.Thread(target=guest.serve, daemon=True)
    t.start()
    return node, guest, (n_out, t)


def _close(node_and_thread):
    fd, t = node_and_thread
    os.close(fd)
    t.join(timeout=5)
    assert not t.is_alive(), "the guest loop ends when the node closes the channel"


def test_the_first_exchange_is_a_version_handshake():
    node, guest, end = _pair()
    node.hello(timeout=5)
    assert node.peer_protocol == ch.PROTOCOL and guest.peer_protocol == ch.PROTOCOL
    _close(end)


def test_a_peer_that_speaks_another_version_is_refused(monkeypatch):
    node, _, end = _pair()
    monkeypatch.setattr(ch.Channel, "call", lambda self, *a, **k: {"protocol": 99})
    with pytest.raises(ch.ProtocolMismatch, match="99"):
        node.hello()
    monkeypatch.undo()
    _close(end)


def test_the_node_calls_the_guest_and_gets_its_result():
    node, _, end = _pair(guest_offers={"double": lambda n: {"n": n * 2}})
    assert node.call("double", {"n": 21}, timeout=5) == {"n": 42}
    _close(end)


def test_the_guest_calls_the_node_in_the_middle_of_a_request():
    # This is how data gets in: the node reads on the guest's behalf.
    def guest_offers(holder):
        return {"total": lambda: sum(holder["c"].call("readings")["value"])}

    node, _, end = _pair(
        node_offers={"readings": lambda: {"value": [1, 2, 3]}}, guest_offers=guest_offers
    )
    assert node.call("total", timeout=5) == 6
    _close(end)


def test_a_call_for_a_function_that_was_not_offered_is_an_error_not_a_lookup():
    def guest_offers(holder):
        def reach():
            try:
                holder["c"].call("vault.read", {"name": "anything"})
            except ch.RemoteError as exc:
                return {"code": exc.code, "message": exc.message}
            return {"code": 0}

        return {"reach": reach}

    node, _, end = _pair(node_offers={"readings": lambda: []}, guest_offers=guest_offers)
    got = node.call("reach", timeout=5)
    assert got["code"] == ch.METHOD_NOT_OFFERED and "vault.read" in got["message"]
    _close(end)


def test_a_refused_call_the_guest_does_not_catch_fails_that_request_and_the_guest_goes_on():
    def guest_offers(holder):
        return {"reach": lambda: holder["c"].call("vault.read"), "ok": lambda: "fine"}

    node, _, end = _pair(node_offers={"readings": lambda: []}, guest_offers=guest_offers)
    with pytest.raises(ch.RemoteError, match="vault.read") as refused:
        node.call("reach", timeout=5)
    assert refused.value.code == ch.METHOD_NOT_OFFERED
    assert node.call("ok", timeout=5) == "fine"
    _close(end)


def test_the_node_answers_only_as_many_calls_as_the_session_was_given():
    def guest_offers(holder):
        def ask(times):
            out = []
            for _ in range(times):
                try:
                    out.append(holder["c"].call("readings"))
                except ch.RemoteError as exc:
                    out.append(exc.code)
            return out

        return {"ask": ask}

    node, _, end = _pair(
        node_offers={"readings": lambda: 1}, guest_offers=guest_offers, max_calls=2
    )
    assert node.call("ask", {"times": 3}, timeout=5) == [1, 1, ch.BUDGET_EXCEEDED]
    _close(end)


def test_a_frame_can_carry_bytes_with_a_declared_type():
    def echo(payload=None):
        return {"n": len(payload.data), "kind": payload.kind}, ch.Payload(
            payload.data[::-1], "x/reversed"
        )

    node, _, end = _pair(guest_offers={"echo": echo})
    result, back = node.call(
        "echo", payload=ch.Payload(b"\x00\x01\x02", "x/raw"), timeout=5, with_payload=True
    )
    assert result == {"n": 3, "kind": "x/raw"}
    assert back.data == b"\x02\x01\x00" and back.kind == "x/reversed"
    _close(end)


def test_a_frame_over_the_limit_is_refused_before_it_is_read():
    g_in, n_out = os.pipe()
    n_in, g_out = os.pipe()
    node = ch.Channel(n_in, n_out, max_frame_bytes=64)
    os.write(g_out, b"Content-Length: 1000000\r\n\r\n")  # the body never arrives
    with pytest.raises(ch.FrameTooLarge, match="1000000"):
        node._read_frame(None)
    for fd in (g_in, n_out, n_in, g_out):
        os.close(fd)


def test_a_guest_function_that_raises_is_an_error_to_the_caller_and_the_guest_goes_on():
    def boom():
        raise RuntimeError("bad input")

    node, _, end = _pair(guest_offers={"boom": boom, "ok": lambda: "fine"})
    with pytest.raises(ch.RemoteError, match="RuntimeError: bad input"):
        node.call("boom", timeout=5)
    assert node.call("ok", timeout=5) == "fine"
    _close(end)


def test_a_guest_that_does_not_answer_is_a_timeout_not_a_hang():
    g_in, n_out = os.pipe()
    n_in, g_out = os.pipe()
    node = ch.Channel(n_in, n_out)
    with pytest.raises(ch.ChannelTimeout):
        node.call("anything", timeout=0.05)
    for fd in (g_in, n_out, n_in, g_out):
        os.close(fd)


def test_a_guest_that_goes_away_is_a_closed_channel():
    g_in, n_out = os.pipe()
    n_in, g_out = os.pipe()
    node = ch.Channel(n_in, n_out)
    os.close(g_out)
    with pytest.raises(ch.ChannelClosed):
        node.call("anything", timeout=5)
    for fd in (g_in, n_out, n_in):
        os.close(fd)


def test_the_wire_never_uses_pickle():
    import pathlib

    import axiom_guest

    for path in pathlib.Path(axiom_guest.__file__).parent.glob("*.py"):
        assert "pickle" not in path.read_text(encoding="utf-8").replace(
            "Nothing here uses pickle", ""
        )
