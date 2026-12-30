# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The one channel between a node and code it runs in a sandbox (ADR-20261207-1637 D4).

JSON-RPC 2.0 messages with a length header, over a dedicated pair of file descriptors, so a
``print()`` in guest code cannot corrupt it. Either side can call. A side answers only the
functions it was opened with (``offered``); a call for anything else is an error, never a
lookup. A frame may carry a binary payload after the message. The first exchange is a
version handshake. Nothing here uses pickle.

This module has no dependency outside the standard library and does not import ``axiom``:
it is mounted into the sandbox as part of ``axiom_guest``, and the node uses the same code
(``axiom.infra.sandbox.channel``), so there is one definition of the wire.

One thread per side. While a side waits for the answer to its own call it serves the calls
the other side makes, which is how a guest function asks the node for data in the middle of
a request without a second connection.
"""

from __future__ import annotations

import json
import os
import select
import sys
import time
from collections.abc import Callable, Mapping
from typing import Any

#: The wire version. A side that speaks another refuses the session at the handshake.
PROTOCOL = 1

#: A frame larger than this is refused before it is read, let alone parsed.
DEFAULT_MAX_FRAME_BYTES = 8 * 1024 * 1024

HELLO = "channel.hello"
_HEADER_LIMIT = 512

METHOD_NOT_OFFERED = -32601
INVALID_REQUEST = -32600
INTERNAL_ERROR = -32603
BUDGET_EXCEEDED = -32001


class ChannelError(Exception):
    """The channel cannot go on; the message says why."""


class ChannelClosed(ChannelError):
    """The other side went away."""


class FrameTooLarge(ChannelError):
    """A frame's declared size is over the limit. It was not read."""


class ProtocolMismatch(ChannelError):
    """The two sides speak different wire versions."""


class ChannelTimeout(ChannelError):
    """The other side did not answer by the deadline."""


class RemoteError(ChannelError):
    """The other side answered a call with an error."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class Refuse(Exception):  # noqa: N818 - an answer, not a failure of the channel
    """Raised by an offered function to answer with an error the caller will see."""

    def __init__(self, message: str, *, code: int = INVALID_REQUEST, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


class Payload:
    """Bytes that travel after a message, with a declared type."""

    __slots__ = ("data", "kind")

    def __init__(self, data: bytes, kind: str = "application/octet-stream") -> None:
        self.data = data
        self.kind = kind


Offered = Mapping[str, Callable[..., Any]]


class Channel:
    """One end of the channel.

    ``offered`` maps a method name to the function that answers it. A function is called
    with the request's ``params`` (as keyword arguments when it is an object) and, when the
    frame carried one, ``payload=``. It returns the result, or ``(result, Payload)``.

    ``max_calls`` bounds how many calls this side will answer in the session; ``None`` is no
    bound and is for the guest side, which answers the node.
    """

    def __init__(
        self,
        fd_in: int,
        fd_out: int,
        *,
        offered: Offered | None = None,
        max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
        max_calls: int | None = None,
    ) -> None:
        self._in = fd_in
        self._out = fd_out
        self._offered = dict(offered or {})
        self._max = max_frame_bytes
        self._calls_left = max_calls
        self._next_id = 0
        self._buffer = b""
        self.peer_protocol: int | None = None
        self.closed = False

    # ---- frames --------------------------------------------------------------------------

    def _read_some(self, deadline: float | None) -> bytes:
        if deadline is not None:
            self._wait(deadline)
        try:
            got = os.read(self._in, 65536)
        except OSError as exc:
            self.closed = True
            raise ChannelClosed(f"the channel could not be read: {exc}") from exc
        if not got:
            self.closed = True
            raise ChannelClosed("the other side closed the channel")
        return got

    def _wait(self, deadline: float) -> None:
        """Return when there is something to read, or raise at the deadline."""
        if sys.platform == "win32":
            # select() does not take pipes on Windows; ask the pipe how much is waiting.
            import ctypes
            import msvcrt

            handle = ctypes.c_void_p(msvcrt.get_osfhandle(self._in))
            waiting = ctypes.c_ulong()
            peek = ctypes.windll.kernel32.PeekNamedPipe
            while True:
                if not peek(handle, None, 0, None, ctypes.byref(waiting), None) or waiting.value:
                    return  # data, or a broken pipe that the read will report
                if time.monotonic() >= deadline:
                    raise ChannelTimeout("no answer by the deadline")
                time.sleep(0.005)
        left = deadline - time.monotonic()
        if left <= 0 or not select.select([self._in], [], [], left)[0]:
            raise ChannelTimeout("no answer by the deadline")

    def _take(self, n: int, deadline: float | None) -> bytes:
        while len(self._buffer) < n:
            self._buffer += self._read_some(deadline)
        out, self._buffer = self._buffer[:n], self._buffer[n:]
        return out

    def _read_frame(self, deadline: float | None) -> tuple[dict[str, Any], Payload | None]:
        while b"\r\n\r\n" not in self._buffer:
            if len(self._buffer) > _HEADER_LIMIT:
                raise ChannelError("a frame header is longer than any this channel writes")
            self._buffer += self._read_some(deadline)
        head, _, self._buffer = self._buffer.partition(b"\r\n\r\n")
        fields: dict[str, str] = {}
        for line in head.decode("ascii", "replace").split("\r\n"):
            name, sep, value = line.partition(":")
            if not sep:
                raise ChannelError(f"a frame header line has no name: {line!r}")
            fields[name.strip().lower()] = value.strip()
        try:
            length = int(fields["content-length"])
            extra = int(fields.get("payload-length", "0"))
        except (KeyError, ValueError) as exc:
            raise ChannelError("a frame did not state its length") from exc
        if length < 0 or extra < 0 or length + extra > self._max:
            raise FrameTooLarge(
                f"a frame of {length + extra} bytes is over this channel's limit of {self._max}"
            )
        try:
            message = json.loads(self._take(length, deadline))
        except ValueError as exc:
            raise ChannelError(f"a frame was not JSON: {exc}") from exc
        if not isinstance(message, dict):
            raise ChannelError("a frame was not a JSON object")
        payload = None
        if extra:
            payload = Payload(self._take(extra, deadline), fields.get("payload-type", ""))
        return message, payload

    def _write_frame(self, message: dict[str, Any], payload: Payload | None = None) -> None:
        body = json.dumps(message, separators=(",", ":")).encode("utf-8")
        head = f"Content-Length: {len(body)}\r\n"
        if payload is not None:
            head += f"Payload-Length: {len(payload.data)}\r\nPayload-Type: {payload.kind}\r\n"
        data = head.encode("ascii") + b"\r\n" + body + (payload.data if payload else b"")
        if len(body) + (len(payload.data) if payload else 0) > self._max:
            raise FrameTooLarge(
                f"a frame of {len(data)} bytes is over this channel's limit of {self._max}"
            )
        view = memoryview(data)
        try:
            while view:
                view = view[os.write(self._out, view) :]
        except OSError as exc:
            self.closed = True
            raise ChannelClosed(f"the channel could not be written: {exc}") from exc

    # ---- answering -----------------------------------------------------------------------

    def _answer(self, message: dict[str, Any], payload: Payload | None) -> None:
        ident, method = message.get("id"), message.get("method")
        try:
            if method == HELLO:
                self.peer_protocol = (message.get("params") or {}).get("protocol")
                result: Any = {"protocol": PROTOCOL}
                out = None
            else:
                fn = self._offered.get(method) if isinstance(method, str) else None
                if fn is None:
                    raise Refuse(
                        f"{method!r} is not offered on this channel", code=METHOD_NOT_OFFERED
                    )
                if self._calls_left is not None:
                    if self._calls_left <= 0:
                        raise Refuse(
                            "this session has used all the calls it was given",
                            code=BUDGET_EXCEEDED,
                        )
                    self._calls_left -= 1
                params = message.get("params")
                extra = {"payload": payload} if payload is not None else {}
                if isinstance(params, dict):
                    result = fn(**params, **extra)
                elif params is None:
                    result = fn(**extra)
                else:
                    raise Refuse("params must be an object")
                out = None
                if (
                    isinstance(result, tuple)
                    and len(result) == 2
                    and isinstance(result[1], Payload)
                ):
                    result, out = result
        except Refuse as exc:
            error = {"code": exc.code, "message": str(exc)}
            if exc.data is not None:
                error["data"] = exc.data
            if ident is not None:
                self._write_frame({"jsonrpc": "2.0", "id": ident, "error": error})
            return
        except RemoteError as exc:
            # The function made a call of its own and was told no. That is its failure to
            # report, not a fault of the channel: the caller is told and this side goes on.
            if ident is not None:
                self._write_frame(
                    {
                        "jsonrpc": "2.0",
                        "id": ident,
                        "error": {"code": exc.code, "message": exc.message},
                    }
                )
            return
        except ChannelError:
            raise
        except Exception as exc:  # noqa: BLE001 - the caller is told; this side goes on
            if ident is not None:
                self._write_frame(
                    {
                        "jsonrpc": "2.0",
                        "id": ident,
                        "error": {
                            "code": INTERNAL_ERROR,
                            "message": f"{type(exc).__name__}: {exc}",
                        },
                    }
                )
            return
        if ident is not None:
            self._write_frame({"jsonrpc": "2.0", "id": ident, "result": result}, out)

    # ---- calling -------------------------------------------------------------------------

    def call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        payload: Payload | None = None,
        timeout: float | None = None,
        with_payload: bool = False,
    ) -> Any:
        """Call the other side and return its result, serving its calls while waiting.

        With ``with_payload`` the return is ``(result, Payload | None)``.
        """
        self._next_id += 1
        ident = self._next_id
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": ident, "method": method}
        if params is not None:
            message["params"] = dict(params)
        self._write_frame(message, payload)
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            reply, got = self._read_frame(deadline)
            if "method" in reply:
                self._answer(reply, got)
                continue
            if reply.get("id") != ident:
                raise ChannelError(
                    f"an answer arrived for a call that was not waiting ({reply.get('id')!r})"
                )
            if "error" in reply:
                err = reply["error"] if isinstance(reply["error"], dict) else {}
                raise RemoteError(
                    int(err.get("code", INTERNAL_ERROR)),
                    str(err.get("message", "")),
                    err.get("data"),
                )
            return (reply.get("result"), got) if with_payload else reply.get("result")

    def hello(self, *, timeout: float | None = None) -> None:
        """The first exchange. Refuses a peer that speaks another wire version."""
        answer = self.call(HELLO, {"protocol": PROTOCOL}, timeout=timeout)
        theirs = answer.get("protocol") if isinstance(answer, dict) else None
        self.peer_protocol = theirs
        if theirs != PROTOCOL:
            raise ProtocolMismatch(
                f"this side speaks channel version {PROTOCOL}, the other {theirs!r}"
            )

    def serve(self) -> None:
        """Answer calls until the other side closes the channel."""
        while True:
            try:
                message, payload = self._read_frame(None)
            except ChannelClosed:
                return
            if "method" in message:
                self._answer(message, payload)
