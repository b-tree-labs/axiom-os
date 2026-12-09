# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A session: a started sandbox and the node's end of its channel (ADR-20261207-1637 D4).

The channel carries the calls. The session adds what only the node's side needs: one
wall clock for the whole session, the end of the child when anything goes wrong, what
the guest printed returned with the failure, and a check on every reply before the
caller sees it. A failure in guest code leaves the session open; anything wrong with
the channel itself ends it.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any

from axiom.infra.sandbox import channel as ch
from axiom.infra.sandbox.runtimes import Child


class SandboxError(Exception):
    """A session failed. ``stderr`` is the bounded tail of what the guest printed."""

    def __init__(self, message: str, *, stderr: str = ""):
        super().__init__(message)
        self.stderr = stderr


class GuestFailed(SandboxError):
    """The guest answered with an error: its code raised, or it refused the call."""

    def __init__(self, message: str, *, code: int = 0, data: Any = None, stderr: str = ""):
        super().__init__(message, stderr=stderr)
        self.code = code
        self.data = data


class SessionEnded(SandboxError):
    """The session was ended: the guest went away, broke the protocol, ran past a limit,
    or sent a reply that was refused. ``reason`` names which."""

    def __init__(self, reason: str, message: str, *, stderr: str = ""):
        super().__init__(message, stderr=stderr)
        self.reason = reason


class Session:
    """One open sandbox. Use as a context manager; closing ends the child."""

    def __init__(
        self,
        child: Child,
        *,
        offered: ch.Offered | None = None,
        max_calls: int | None = 1000,
        wall_clock_seconds: float = 60.0,
        max_frame_bytes: int = ch.DEFAULT_MAX_FRAME_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.child = child
        self.channel = ch.Channel(
            child.read_fd,
            child.write_fd,
            offered=offered,
            max_frame_bytes=max_frame_bytes,
            max_calls=max_calls,
        )
        self.guest: dict[str, Any] = {}
        self._clock = clock
        self._deadline = clock() + wall_clock_seconds
        self._closed = False

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self.child.close()

    def _end(self, reason: str, message: str) -> SessionEnded:
        self.child.kill()
        error = SessionEnded(reason, message, stderr=self.child.stderr_tail())
        self.close()
        return error

    def call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        check: Callable[[Any], None] | None = None,
    ) -> Any:
        """Call the guest and return its result.

        ``check`` raises if the result does not have the declared shape; the reply is
        then refused and the session ended.
        """
        if self._closed:
            raise SessionEnded("closed", "the session is closed")
        left = self._deadline - self._clock()
        if left <= 0:
            raise self._end("wall_clock", "the session ran past its wall clock")
        try:
            result = self.channel.call(method, params, timeout=left)
        except ch.RemoteError as exc:
            raise GuestFailed(
                exc.message[:1000],
                code=exc.code,
                data=exc.data,
                stderr=self.child.stderr_tail(),
            ) from None
        except ch.ChannelTimeout:
            raise self._end("wall_clock", "the session ran past its wall clock") from None
        except ch.FrameTooLarge as exc:
            raise self._end("frame_bytes", str(exc)) from None
        except ch.ChannelClosed:
            code = self.child.proc.poll()
            raise self._end(
                "guest_gone",
                "the guest ended before it answered"
                + (f" (exit {code})" if code is not None else ""),
            ) from None
        except ch.ChannelError as exc:
            raise self._end("protocol", str(exc)) from None
        if check is not None:
            try:
                check(result)
            except Exception as exc:  # noqa: BLE001 - any complaint refuses the reply
                raise self._end("reply_refused", f"the guest's reply was refused: {exc}") from None
        return result

    def hello(self) -> dict[str, Any]:
        """The first exchange: agree the wire version and learn what the guest registered."""
        left = max(self._deadline - self._clock(), 0.001)
        try:
            self.channel.hello(timeout=left)
        except ch.ChannelError as exc:
            code = self.child.proc.poll()
            ended = "" if code is None else f" (the guest ended with exit code {code:#x})"
            raise self._end("handshake", f"the handshake failed: {exc}{ended}") from None

        def shape(result: Any) -> None:
            if not isinstance(result, dict):
                raise ValueError("the guest did not describe itself")

        self.guest = self.call("guest.describe", check=shape)
        return self.guest


__all__ = ["GuestFailed", "SandboxError", "Session", "SessionEnded"]
