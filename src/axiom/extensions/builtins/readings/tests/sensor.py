# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A stand-in sensor: a TCP server that sends fixed-size binary records, as a console does.

Every record is ``<d3f``: the sensor's time (seconds since the epoch, on its own clock,
``skew_s`` from the host's), then three channels, ``temp``, ``power`` and ``position``.
Every reader connected gets every record. The sensor can pause (a stall), drop its
readers, cut a record in half, send a value that is not a number, and send a record
whose time is not one. It remembers
the time of every record it sent while somebody was reading, and the power it sent with
it, so a test can check the journal against what was sent.

``pause`` returns when the sensor is silent: a record on its way out when ``pause`` was
called has been sent, and no other is until ``resume``. A test that pauses and then
connects a reader is not sent one last record.
"""

from __future__ import annotations

import contextlib
import math
import socket
import struct
import threading
import time
from collections.abc import Iterator

FORMAT = "<d3f"
FIELDS = ["ts", "temp", "power", "position"]
CHANNELS = {"temp": "degC", "power": "W", "position": "count"}
SIZE = struct.calcsize(FORMAT)


class FakeSensor:
    def __init__(self, *, interval_s: float = 0.02, skew_s: float = -55.0) -> None:
        self.interval_s = interval_s
        self.skew_s = skew_s
        self._server = socket.create_server(("127.0.0.1", 0))
        self._server.settimeout(0.05)
        self.host, self.port = "127.0.0.1", self._server.getsockname()[1]
        self._clients: list[socket.socket] = []
        self._lock = threading.Lock()
        #: Held while one record is made and sent, and by ``pause`` while it sets the flag.
        self._sending = threading.Lock()
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._last = 0.0
        self._nan_next = False
        self._half_next = False
        self._time_next: float | None = None
        self.n = 0
        #: The time of every record sent while at least one reader was connected.
        self.sent: list[float] = []
        #: The power sent in the record of each time in ``sent``.
        self.power: dict[float, float] = {}
        self.connections = 0
        self._threads = [
            threading.Thread(target=self._accept, name="sensor-accept", daemon=True),
            threading.Thread(target=self._send, name="sensor-send", daemon=True),
        ]
        for t in self._threads:
            t.start()

    # ---- what a test does to it ------------------------------------------------------

    def pause(self) -> None:
        """Send nothing more until ``resume``. Returns once the record being sent, if any, is."""
        with self._sending:
            self._paused.set()

    def resume(self) -> None:
        self._paused.clear()

    def drop_readers(self) -> None:
        with self._lock:
            clients, self._clients = self._clients, []
        for c in clients:
            with contextlib.suppress(OSError):
                c.shutdown(socket.SHUT_RDWR)
            c.close()

    def nan_next(self) -> None:
        self._nan_next = True

    def time_next(self, value: float) -> None:
        """Send ``value`` where the next record's time goes: what a misread stream decodes to."""
        self._time_next = value

    def half_next(self) -> None:
        """Send half of the next record, then drop every reader."""
        self._half_next = True

    @property
    def readers(self) -> int:
        with self._lock:
            return len(self._clients)

    def close(self) -> None:
        self._stop.set()
        self.drop_readers()
        self._server.close()
        for t in self._threads:
            t.join(timeout=2)

    # ---- the sensor ---------------------------------------------------------------------

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._server.accept()
            except (TimeoutError, OSError):
                continue
            with self._lock:
                self._clients.append(conn)
                self.connections += 1

    def _record(self) -> tuple[float, float, bytes]:
        ts = max(self._last + 1e-3, time.time() + self.skew_s)
        self._last = ts
        self.n += 1
        power = math.nan if self._nan_next else 1000.0 + self.n
        self._nan_next = False
        return ts, power, struct.pack(FORMAT, ts, 20.0 + self.n / 100, power, float(self.n % 960))

    def _send(self) -> None:
        while not self._stop.wait(self.interval_s):
            with self._sending:
                if not self._paused.is_set():
                    self._send_one()

    def _send_one(self) -> None:
        ts, power, packet = self._record()
        bad_time, self._time_next = self._time_next, None
        if bad_time is not None:
            packet = struct.pack(FORMAT, bad_time, *struct.unpack(FORMAT, packet)[1:])
        if self._half_next:
            self._half_next = False
            with self._lock:
                clients = list(self._clients)
            for c in clients:
                with contextlib.suppress(OSError):
                    c.sendall(packet[: SIZE // 2])
            self.drop_readers()
            return
        with self._lock:
            clients = list(self._clients)
        if clients and bad_time is None:
            self.power[ts] = power
            self.sent.append(ts)
        dead = []
        for c in clients:
            try:
                c.sendall(packet)
            except OSError:
                dead.append(c)
        if dead:
            with self._lock:
                self._clients = [c for c in self._clients if c not in dead]


def until(check, timeout: float = 10.0, step: float = 0.02) -> bool:
    """Wait until ``check()`` is true; ``False`` if it never was."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(step)
    return bool(check())


@contextlib.contextmanager
def running(sensor: FakeSensor) -> Iterator[FakeSensor]:
    try:
        yield sensor
    finally:
        sensor.close()


__all__ = ["CHANNELS", "FIELDS", "FORMAT", "SIZE", "FakeSensor", "running", "until"]
