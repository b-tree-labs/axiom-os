# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""What code in a sandbox may touch (ADR-20261207-1637 D1).

Limits, read-only mounts, one private scratch directory, and seven dials. Every dial is
closed unless the policy opens it by name. Some settings force others; ``check`` refuses a
policy where they do not hold, and a runtime starts nothing from a policy that was not
checked.

A sandbox never holds a platform credential, a database login or the platform's
environment, so there is no field here that could carry one.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum


class PolicyRefused(ValueError):
    """The policy asks for a combination that is not allowed; the message says which."""


class Tier(str, Enum):
    """The boundary. ``PROCESS`` shares the machine's kernel; ``KERNEL`` has its own."""

    PROCESS = "process"
    KERNEL = "kernel"


class Lifetime(str, Enum):
    CALL = "call"  # one call or one pass, then gone
    PERSISTENT = "persistent"  # named; may sleep and resume


class State(str, Enum):
    NONE = "none"  # wiped when the sandbox ends
    KEPT = "kept"  # files, a browser profile, history


class Attach(str, Enum):
    NOBODY = "nobody"
    WATCH = "watch"
    TAKE_OVER = "take_over"


#: Stands for "any destination", through the gate. Never combined with named ones.
OPEN_WEB = "*"


@dataclass(frozen=True)
class Limits:
    """Every limit is stated. Zero or less is refused: there is no "unlimited"."""

    cpu_cores: float = 1.0
    memory_mb: int = 512
    processes: int = 16
    wall_clock_seconds: int = 60
    scratch_mb: int = 64
    #: The most bytes the node will accept back over the channel in one frame.
    reply_bytes: int = 8 * 1024 * 1024


@dataclass(frozen=True)
class Mount:
    """A directory or file the code may read, under a name it is told. Never writable."""

    name: str
    source: str


@dataclass(frozen=True)
class SandboxPolicy:
    limits: Limits = Limits()
    mounts: tuple[Mount, ...] = ()
    # ---- the seven dials, each closed by default -----------------------------------------
    tier: Tier = Tier.PROCESS
    lifetime: Lifetime = Lifetime.CALL
    state: State = State.NONE
    egress: tuple[str, ...] = ()
    credentials: tuple[str, ...] = ()
    attach: Attach = Attach.NOBODY
    devices: tuple[str, ...] = ()
    # ---- what the forced settings need ---------------------------------------------------
    #: A model decides what runs (its code, or its commands), with no person's review.
    model_driven: bool = False
    owner: str = ""
    expires_at: datetime | None = None
    #: Who agreed to be attached, recorded before anyone watches or takes over.
    attach_consent: str = ""

    def check(self) -> SandboxPolicy:
        """Return the policy, or raise :class:`PolicyRefused` naming the first rule broken."""
        for name in (
            "cpu_cores",
            "memory_mb",
            "processes",
            "wall_clock_seconds",
            "scratch_mb",
            "reply_bytes",
        ):
            if getattr(self.limits, name) <= 0:
                raise PolicyRefused(
                    f"limit {name} must be stated and above zero; there is no unlimited"
                )
        seen: set[str] = set()
        for m in self.mounts:
            if not m.name or "/" in m.name or m.name in seen:
                raise PolicyRefused(f"mount name {m.name!r} must be a unique plain name")
            if not m.source:
                raise PolicyRefused(f"mount {m.name!r} names no source")
            seen.add(m.name)
        if OPEN_WEB in self.egress and len(self.egress) > 1:
            raise PolicyRefused("egress is either named destinations or the open web, not both")
        if self.model_driven and self.egress and self.tier is not Tier.KERNEL:
            raise PolicyRefused("model-driven work with any egress needs the kernel tier")
        if self.credentials and not self.egress:
            raise PolicyRefused(
                "a credential is attached at the gate, so it needs an egress destination"
            )
        if self.state is State.KEPT and self.lifetime is not Lifetime.PERSISTENT:
            raise PolicyRefused("kept state needs a persistent lifetime")
        if self.lifetime is Lifetime.PERSISTENT:
            if not self.owner:
                raise PolicyRefused("a persistent sandbox needs an owner")
            if self.expires_at is None:
                raise PolicyRefused("a persistent sandbox needs an expiry")
            if self.expires_at.tzinfo is None:
                raise PolicyRefused("the expiry must carry a zone")
        if self.attach is not Attach.NOBODY and not self.attach_consent:
            raise PolicyRefused("an attached person needs a recorded consent")
        return self

    def dial_class(self) -> str:
        """Which class of place this is, for the probe: a pass for one says nothing of another.

        The most open dial names the class: ``attached``, ``persistent``, ``egress``, ``sealed``.
        """
        if self.attach is not Attach.NOBODY:
            return "attached"
        if self.lifetime is Lifetime.PERSISTENT:
            return "persistent"
        if self.egress:
            return "egress"
        return "sealed"

    def accepts(self, runtime_tier: Tier) -> bool:
        """A policy states the least tier it accepts; a kernel-tier runtime meets either."""
        return runtime_tier is Tier.KERNEL or self.tier is Tier.PROCESS
