# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Stand-in readings triggers: one that remembers what it saw, one that fires on a level."""

from __future__ import annotations

import threading
import time
from typing import Any

from axiom.extensions.builtins.readings.triggers import (
    BaseTrigger,
    TriggerCatalog,
    TriggerEntry,
    TriggerEvent,
)


class Spy(BaseTrigger):
    """Remembers every record it observes, optionally slowly."""

    name = "spy"
    version = "0.1.0"
    description = "remembers what it saw"
    seen: list[Any]

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        self.delay_s = float(self.config.get("delay_s", 0.0))
        self.seen = []
        self.events: list[TriggerEvent] = []
        self.lock = threading.Lock()

    def observe(self, record: Any) -> list[TriggerEvent]:
        if self.delay_s:
            time.sleep(self.delay_s)
        with self.lock:
            self.seen.append(record)
        return []

    def on_event(self, event: TriggerEvent) -> list[TriggerEvent]:
        with self.lock:
            self.events.append(event)
        return []

    def health(self) -> dict[str, Any]:
        return {"seen": len(self.seen)}


class Level(BaseTrigger):
    """``started`` when a channel goes above a level, ``ended`` when it comes back."""

    name = "level"
    version = "0.1.0"
    description = "a channel above a level"
    sensitivity = "restricted"

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        self.channel = str(self.config.get("channel", "position"))
        self.above = float(self.config.get("above", 10))
        self.episode = 0
        self.open = False

    def observe(self, record: Any) -> list[TriggerEvent]:
        value = record.values.get(self.channel)
        if value is None:
            return []
        if value > self.above and not self.open:
            self.open, self.episode = True, self.episode + 1
            return [self.event(record, "started", str(self.episode), score=value)]
        if value <= self.above and self.open:
            self.open = False
            return [self.event(record, "ended", str(self.episode), score=value)]
        return []


class Made:
    """A factory that keeps every trigger it built, so a test can look at them."""

    def __init__(self, cls: type) -> None:
        self.cls = cls
        self.built: list[Any] = []
        self.version = cls.version
        self.description = cls.description
        self.sensitivity = cls.sensitivity

    def __call__(self, config: dict[str, Any]) -> Any:
        trigger = self.cls(config)
        self.built.append(trigger)
        return trigger


def catalog(**factories: Any) -> TriggerCatalog:
    return TriggerCatalog(
        entries={name: TriggerEntry(name, f, "test") for name, f in factories.items()}
    )


__all__ = ["Level", "Made", "Spy", "catalog"]
