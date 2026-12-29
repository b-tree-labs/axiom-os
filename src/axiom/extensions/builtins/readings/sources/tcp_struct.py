# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Source kind ``tcp_struct``: fixed-size binary records over one TCP connection (RDG-002).

The sensor sends records of ``struct.calcsize(format)`` bytes, back to back. ``fields``
names each value the format yields, in order; ``time`` names the field that holds the
record's time in seconds since the epoch, on the sensor's clock. Every other field is a
channel. The format must say its byte order, so a record decodes the same on every
machine, and may hold only numbers and pad bytes.

A session reads whole records. A connection closed in the middle of one ends the
session; the part is dropped and counted. A float that is not finite is ``None``. A
record whose time is not finite, or not a date from 2000 to 2100, is refused with
``bad-record``: on a byte stream with no record markers that is what a read that landed
mid-record decodes to, so the session ends and the next one starts on a record boundary.
The kind reads; it never writes to the sensor.
"""

from __future__ import annotations

import contextlib
import math
import re
import socket
import struct
import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from . import (
    Instant,
    InvalidSourceConfig,
    ReadingsSourceError,
    SourceKind,
    SourceParam,
    StallTimeout,
)

if TYPE_CHECKING:
    from axiom.extensions.builtins.connector.detect import DetectResult

NAME = "tcp_struct"
DEFAULT_CONNECT_TIMEOUT_S = 10.0
#: The byte orders a format may start with: ``@`` (native) and none are refused.
BYTE_ORDERS = "<>!="
#: ``struct`` codes that yield a number; ``x`` is a pad byte and yields nothing.
NUMBERS = set("bBhHiIlLqQnNefd?")
#: The years a time in seconds since the epoch is believed in.
PLAUSIBLE = (
    datetime(2000, 1, 1, tzinfo=UTC).timestamp(),
    datetime(2100, 1, 1, tzinfo=UTC).timestamp(),
)
DETECT_STEPS = ("host-resolves", "port-accepts", "record-arrives", "time-is-epoch-seconds")

_CHANNEL = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,63}$")
_CODE = re.compile(r"(\d*)([a-zA-Z?])")


def _codes(fmt: str) -> list[str]:
    """Each value's code in ``fmt``, pad bytes left out."""
    out: list[str] = []
    for count, code in _CODE.findall(fmt[1:]):
        if code == "x":
            continue
        out += [code] * (int(count) if count else 1)
    return out


def _checked_format(fmt: Any) -> str:
    if not isinstance(fmt, str) or not fmt:
        raise InvalidSourceConfig(
            "format is a struct format, for example <d11f",
            fix='set format = "<d11f" (or the sensor\'s own layout) under [connector.params.source]',
        )
    try:
        struct.calcsize(fmt)
    except struct.error as exc:
        raise InvalidSourceConfig(
            f"format {fmt!r} is not a struct format ({exc})",
            fix="write it as Python's struct module reads it, for example <d11f",
        ) from None
    if fmt[0] not in BYTE_ORDERS:
        raise InvalidSourceConfig(
            f"format {fmt!r} does not say its byte order, so it would decode differently on "
            "another machine",
            fix=f"start it with < (little-endian) or > (big-endian), for example <{fmt.lstrip('@')}",
        )
    text = sorted({c for c in _codes(fmt) if c not in NUMBERS})
    if text:
        raise InvalidSourceConfig(
            f"format {fmt!r} holds {', '.join(text)}, which is not a number: every field is a "
            "channel's reading or the time",
            fix="describe text or flags as pad bytes (x), or read them with another reader",
        )
    return fmt


def _checked_port(port: Any) -> int:
    try:
        value = int(port)
    except (TypeError, ValueError):
        value = -1
    if not 1 <= value <= 65535:
        raise InvalidSourceConfig(
            f"port is a TCP port from 1 to 65535, got {port!r}",
            fix="set port = <the sensor's port> under [connector.params.source]",
        )
    return value


class TcpStructSource:
    """One sensor that sends fixed-size records over TCP."""

    kind = NAME

    def __init__(
        self,
        *,
        host: str,
        port: int,
        format: str,
        fields: list[str],
        time_field: str,
        connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
    ) -> None:
        self.host = host
        self.port = port
        self.format = format
        self.fields = tuple(fields)
        self.time_field = time_field
        self.connect_timeout_s = connect_timeout_s
        self._struct = struct.Struct(format)
        self._time_at = self.fields.index(time_field)
        self.channels = tuple(f for f in self.fields if f != time_field)

    @classmethod
    def from_params(cls, params: Mapping[str, Any], credential: Any = None) -> TcpStructSource:
        host = params.get("host")
        if not isinstance(host, str) or not host.strip():
            raise InvalidSourceConfig(
                "host is the sensor's address, and none is set",
                fix="set host = <the sensor's name or IP address> under [connector.params.source]",
            )
        port = _checked_port(params.get("port"))
        fmt = _checked_format(params.get("format"))
        fields = params.get("fields")
        if isinstance(fields, str):
            fields = [f.strip() for f in fields.split(",") if f.strip()]
        count = len(_codes(fmt))
        if not isinstance(fields, list) or len(fields) != count:
            got = len(fields) if isinstance(fields, list) else 0
            raise InvalidSourceConfig(
                f"format {fmt!r} yields {count} values, and fields names {got}",
                fix=f"name each of the {count} values in fields, in order",
            )
        bad = [f for f in fields if not isinstance(f, str) or not _CHANNEL.match(f)]
        if bad:
            raise InvalidSourceConfig(
                f"fields has {bad[0]!r}, which is not a channel name",
                fix="name each field with a letter, then letters, digits, _ . : or -",
            )
        twice = sorted({f for f in fields if fields.count(f) > 1})
        if twice:
            raise InvalidSourceConfig(
                f"fields names {', '.join(twice)} twice",
                fix="give every field its own name",
            )
        time_field = params.get("time")
        if time_field not in fields:
            raise InvalidSourceConfig(
                f"time is {time_field!r}, which is not one of the fields ({', '.join(fields)})",
                fix="set time = <the field that holds the record's time in seconds since the epoch>",
            )
        try:
            timeout = float(params.get("connect_timeout_s", DEFAULT_CONNECT_TIMEOUT_S))
        except (TypeError, ValueError):
            timeout = -1.0
        if not 0 < timeout <= 600:
            raise InvalidSourceConfig(
                f"connect_timeout_s is seconds from 0 to 600, got {params.get('connect_timeout_s')!r}",
                fix=f"set connect_timeout_s = {DEFAULT_CONNECT_TIMEOUT_S:g}",
            )
        return cls(
            host=host.strip(),
            port=port,
            format=fmt,
            fields=list(fields),
            time_field=str(time_field),
            connect_timeout_s=timeout,
        )

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    def decode(self, raw: bytes) -> Instant:
        """One record's instant. Raises ``bad-record`` for a time that is not one."""
        values = self._struct.unpack(raw)
        ts = float(values[self._time_at])
        low, high = PLAUSIBLE
        if not (math.isfinite(ts) and low <= ts < high):
            raise ReadingsSourceError(
                f"{self.time_field} reads {ts!r}, which is not a date from 2000 to 2100",
                code="bad-record",
                fix="capture reconnects by itself and starts on the next whole record; if it "
                f"keeps happening, time names the wrong field ({self.time_field!r}) or format "
                "does not match the sensor's records",
            )
        channels: dict[str, float | int | None] = {}
        for name, value in zip(self.fields, values, strict=True):
            if name == self.time_field:
                continue
            if isinstance(value, bool):
                value = int(value)
            if isinstance(value, float) and not math.isfinite(value):
                value = None
            channels[name] = value
        return Instant(ts=ts, values=channels)

    def _connect(self) -> socket.socket:
        try:
            return socket.create_connection((self.host, self.port), timeout=self.connect_timeout_s)
        except socket.gaierror as exc:
            raise ReadingsSourceError(
                f"{self.host} does not resolve ({exc.strerror or exc})",
                code="unreachable",
                fix="check host under [connector.params.source], or use the sensor's IP address",
            ) from None
        except (TimeoutError, OSError) as exc:
            raise ReadingsSourceError(
                f"nothing accepted a connection at {self.address} ({getattr(exc, 'strerror', None) or exc})",
                code="unreachable",
                fix=f"check that the sensor serves {self.address} and that this machine can reach it",
            ) from None

    def open(self) -> _Session:
        return _Session(self, self._connect())

    def detect(self) -> DetectResult:
        from axiom.extensions.builtins.connector.detect import ConnectorState, DetectResult

        steps: list[dict[str, Any]] = []

        def rung(step: str, ok: bool, detail: str, fix: str = "") -> bool:
            steps.append({"step": step, "ok": ok, "detail": detail, "fix": "" if ok else fix})
            return ok

        def finish() -> DetectResult:
            for name in DETECT_STEPS[len(steps) :]:
                steps.append(
                    {
                        "step": name,
                        "ok": None,
                        "detail": "skipped: an earlier rung failed",
                        "fix": "",
                    }
                )
            failed = next((s for s in steps if s["ok"] is False), None)
            if failed is None:
                return DetectResult(
                    ConnectorState.CONFIGURED,
                    summary=f"{self.address} sends records that decode, timed in seconds since the epoch",
                    details={"steps": steps},
                )
            return DetectResult(
                ConnectorState.BROKEN,
                summary=failed["detail"],
                next_action=failed["fix"],
                details={"steps": steps},
            )

        try:
            address = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)[0][4][0]
        except (socket.gaierror, UnicodeError) as exc:
            rung(
                "host-resolves",
                False,
                f"{self.host} does not resolve ({getattr(exc, 'strerror', None) or exc})",
                "check host under [connector.params.source], or use the sensor's IP address",
            )
            return finish()
        rung("host-resolves", True, f"{self.host} is {address}")
        try:
            session = self.open()
        except ReadingsSourceError as exc:
            rung("port-accepts", False, str(exc), exc.fix)
            return finish()
        rung("port-accepts", True, f"{self.address} accepted a connection")
        try:
            time_fix = (
                f"time names the field that holds seconds since the epoch; {self.time_field!r} "
                "does not, or format does not match the sensor's records"
            )
            try:
                instant = session.read(self.connect_timeout_s)
            except ReadingsSourceError as exc:
                if exc.code == "bad-record":  # a whole record arrived; its time is not one
                    rung("record-arrives", True, f"a record of {self._struct.size} bytes arrived")
                    rung("time-is-epoch-seconds", False, str(exc), time_fix)
                    return finish()
                instant, why = None, str(exc)
            except StallTimeout as exc:
                instant, why = None, str(exc)
            else:
                why = "the sensor closed the connection"
            if instant is None:
                rung(
                    "record-arrives",
                    False,
                    f"no whole record of {self._struct.size} bytes in {self.connect_timeout_s:g} s: {why}",
                    "check that the sensor is sending, and that format matches its records",
                )
                return finish()
            rung("record-arrives", True, f"a record of {self._struct.size} bytes arrived")
            when = datetime.fromtimestamp(instant.ts, UTC).isoformat()
            rung("time-is-epoch-seconds", True, f"{self.time_field} reads {when}")
            return finish()
        finally:
            session.close()

    def redacted(self) -> dict[str, Any]:
        return {
            "kind": NAME,
            "host": self.host,
            "port": self.port,
            "format": self.format,
            "fields": list(self.fields),
            "time": self.time_field,
        }


class _Session:
    """One connection: whole records off the socket, one at a time."""

    def __init__(self, source: TcpStructSource, sock: socket.socket) -> None:
        self._source = source
        self._sock = sock
        self._size = source._struct.size
        self._buf = bytearray()
        self._closed = threading.Event()
        self._ended = False
        self.partial = 0

    def read(self, timeout_s: float) -> Instant | None:
        if self._ended or self._closed.is_set():
            return None
        deadline = time.monotonic() + max(0.0, timeout_s)
        while len(self._buf) < self._size:
            left = deadline - time.monotonic()
            if left <= 0:
                raise StallTimeout(f"no record from {self._source.address} for {timeout_s:g} s")
            try:
                self._sock.settimeout(left)
                chunk = self._sock.recv(max(4096, self._size))
            except TimeoutError:
                continue
            except OSError as exc:
                if self._closed.is_set():
                    return self._end()
                raise ReadingsSourceError(
                    f"the connection to {self._source.address} failed: {exc}",
                    code="unreachable",
                    fix="capture reconnects by itself; if it keeps failing, check the sensor",
                ) from None
            if not chunk:
                return self._end()
            self._buf += chunk
        raw, self._buf = bytes(self._buf[: self._size]), self._buf[self._size :]
        return self._source.decode(raw)

    def _end(self) -> None:
        if self._buf:
            self.partial += 1
            self._buf.clear()
        self._ended = True
        return None

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            self._sock.close()


KIND = SourceKind(
    kind=NAME,
    factory=TcpStructSource.from_params,
    params=(
        SourceParam("host", "the sensor's name or IP address", required=True),
        SourceParam("port", "the sensor's TCP port", required=True, kind="int"),
        SourceParam(
            "format", "the record's struct format, with its byte order, e.g. <d11f", required=True
        ),
        SourceParam(
            "fields", "a name for each value in the record, in order", required=True, multiple=True
        ),
        SourceParam(
            "time", "the field holding the record's time in seconds since the epoch", required=True
        ),
        SourceParam(
            "connect_timeout_s",
            "seconds to wait for the connection and the first record",
            default=None,
            kind="float",
        ),
    ),
    description="fixed-size binary records over TCP, decoded by a struct format",
)

__all__ = ["DETECT_STEPS", "KIND", "NAME", "TcpStructSource"]
