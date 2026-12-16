# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The readings skills, declared once: ``readings.add``, ``readings.verify``, ``readings.list``,
``readings.status``, ``readings.start``, ``readings.stop``, ``readings.diagnose``,
``readings.install``, ``readings.uninstall``, ``readings.revoke``, ``readings.events``
(ADR-056, RDG-015).

Every ``<cli> instrument readings`` verb is a thin wrapper over one of these, through
``invoke_capability``, so the command line, MCP and an agent reach the same function and
get the same answer. ``axi skills emit-md --ext readings`` turns these into each skill's
SKILL.md and the manifest's skill blocks.

Reads (list, status, diagnose, events) reach MCP and agents. The verbs that change a
node's capture stay on its own command line. A trigger is attached by configuration and
``connector reload``, and nothing prints readings: a trigger reads them.
"""

from __future__ import annotations

from axiom.infra.skill_declarations import NextStep
from axiom.infra.skills import SkillRegistry, SkillSpec, default_registry

from . import add as _add
from . import diagnose as _diagnose
from . import events as _events
from . import install as _install
from . import listing as _listing
from . import revoke as _revoke
from . import start as _start
from . import status as _status
from . import stop as _stop
from . import uninstall as _uninstall
from . import verify as _verify
from ._checks import INSTRUMENT_DECLARED, INSTRUMENT_VERIFIED
from ._common import checks_the_name

_READS = ("cli", "mcp", "agent_tool")
_WRITES = ("cli",)

_DIAGNOSE_ON_ERROR = NextStep(
    "readings.diagnose", "error", "find the rung that fails and its exact fix"
)

SPECS = (
    SkillSpec(
        name="readings.add",
        fn=_add.run,
        description=(
            "Declare a readings instrument (a connector of kind readings: a sensor that sends "
            "numbers) and verify it. Writes the connector file with the reader's settings (for "
            "tcp_struct: host, port, the record's struct format, a name for each field and which "
            "field is the time) and the site's channel map, which says what each channel is and its "
            "unit. Refuses a channel the reader yields that the map does not declare, and one the "
            "map declares that the reader does not yield. Then reads the sensor for a few seconds; "
            "the instrument is declared even when that fails, and is not active until a verify "
            "passes."
        ),
        inputs={
            "name": "the instrument's name (lowercase letters, digits, - and _)",
            "kind": "the reader, e.g. tcp_struct (`readings.list` with kinds=true lists them)",
            "channel_map": "the absolute path of the site's channel map",
            "sensitivity": "the class of every record (default internal)",
            "max_journal_mb": "the journal's size bound in megabytes (default 1024)",
            "credential_ref": "optional secret ref, for a sensor that needs a login",
            "source": "the reader's settings, e.g. {host, port, format, fields, time}; or pass them as top-level params",
        },
        surfaces=_WRITES,
        side_effects=True,
        idempotent=False,
        open_world=True,
        risk="reversible-write",
        requires=(),
        next_steps=(
            NextStep("readings.start", "ok", "start capturing the verified instrument"),
            _DIAGNOSE_ON_ERROR,
        ),
    ),
    SkillSpec(
        name="readings.verify",
        fn=checks_the_name(_verify.run),
        description=(
            "Read a declared readings instrument's sensor for a few seconds, as capture does, and "
            "record what it sent: the records read, their rate, each channel with its unit, the "
            "sensor's clock against this machine's (never corrected) and how long the first record "
            "took. Checks the channels against the channel map first. A pass makes the instrument "
            "active; a failure records the classified error and its fix."
        ),
        inputs={"name": "the declared instrument"},
        surfaces=_WRITES,
        side_effects=True,
        idempotent=True,
        open_world=True,
        risk="reversible-write",
        requires=(INSTRUMENT_DECLARED,),
        next_steps=(
            NextStep("readings.start", "ok", "start capturing it"),
            _DIAGNOSE_ON_ERROR,
        ),
    ),
    SkillSpec(
        name="readings.list",
        fn=_listing.run,
        description=(
            "List the declared readings instruments with their reader, health and capture "
            "state; with kinds=true, the registered readers and their settings; with "
            "triggers=true, the triggers that can be attached (name, version, where each comes "
            "from, what it does) and any refused or declared twice, with the reason. Reads only."
        ),
        inputs={
            "kinds": "list the registered readers instead of the instruments",
            "triggers": "list the triggers that can be attached instead of the instruments",
        },
        surfaces=_READS,
        side_effects=False,
        idempotent=True,
        open_world=False,
        risk="read",
        requires=(),
        next_steps=(
            NextStep("readings.status", "always", "see each instrument's capture and counters"),
        ),
    ),
    SkillSpec(
        name="readings.status",
        fn=checks_the_name(_status.run),
        description=(
            "Every readings instrument's capture as it is now: health (ready, degraded, failed, "
            "unmounted), state, the process holding it, records journaled, rate, the last record's "
            "age, reconnects, partial records, repeats dropped, the sensor's clock against this "
            "machine's, the journal (records, bytes, dropped, refused), each trigger's health, the "
            "last verify, and any error with its fix. Credentials are never shown, only the "
            "reference to them. Answers 'is the console feed alive'. Reads only."
        ),
        inputs={"name": "optional: one instrument"},
        surfaces=_READS,
        side_effects=False,
        idempotent=True,
        open_world=False,
        risk="read",
        requires=(),
        next_steps=(
            NextStep(
                "readings.diagnose", "always", "find out why an instrument is degraded or failed"
            ),
        ),
    ),
    SkillSpec(
        name="readings.start",
        fn=checks_the_name(_start.run),
        description=(
            "Start capturing a verified readings instrument: mark it started and bring up a "
            "capture service that takes its claim, holds a session on the sensor, journals every "
            "record first and reconnects when it is lost. An instrument is captured whether or not "
            "a trigger is attached. Starting one that a live copy already holds is a no-op that "
            "says so."
        ),
        inputs={"name": "the instrument to capture"},
        surfaces=_WRITES,
        side_effects=True,
        idempotent=True,
        open_world=True,
        risk="reversible-write",
        requires=(INSTRUMENT_DECLARED, INSTRUMENT_VERIFIED),
        next_steps=(
            NextStep("readings.status", "ok", "watch its counters advance"),
            _DIAGNOSE_ON_ERROR,
        ),
    ),
    SkillSpec(
        name="readings.stop",
        fn=checks_the_name(_stop.run),
        description=(
            "Stop capturing a readings instrument: clear its started mark; the copy holding it "
            "closes its session, closes its triggers' episodes and releases the claim within the "
            "drain time. Stopping one that is not running says so."
        ),
        inputs={"name": "the instrument to stop"},
        surfaces=_WRITES,
        side_effects=True,
        idempotent=True,
        open_world=False,
        risk="reversible-write",
        requires=(),
        next_steps=(NextStep("readings.status", "ok", "confirm nothing holds it"),),
    ),
    SkillSpec(
        name="readings.install",
        fn=_install.run,
        description=(
            "Make readings capture come back after a reboot: register a capture service that "
            "captures every started instrument as a unit this machine's service manager starts at "
            "boot (a systemd user unit, launchd or Task Scheduler), pinned to this install's state "
            "directory, and start it. Refused where nothing would survive a reboot. Says whether a "
            "systemd unit will outlive the login."
        ),
        inputs={},
        surfaces=_WRITES,
        side_effects=True,
        idempotent=True,
        open_world=False,
        risk="reversible-write",
        requires=(),
        next_steps=(
            NextStep("readings.status", "ok", "see that the service holds the started instruments"),
        ),
    ),
    SkillSpec(
        name="readings.uninstall",
        fn=_uninstall.run,
        description=(
            "Stop the boot-time readings capture service and remove its unit. Started instruments "
            "stay started; after this they are captured only by `instrument readings start` until "
            "the service is installed again."
        ),
        inputs={},
        surfaces=_WRITES,
        side_effects=True,
        idempotent=True,
        open_world=False,
        risk="reversible-write",
        requires=(),
        next_steps=(
            NextStep("readings.status", "ok", "see which started instruments nothing captures now"),
        ),
    ),
    SkillSpec(
        name="readings.revoke",
        fn=checks_the_name(_revoke.run),
        description=(
            "Remove a readings instrument: stop capturing it, release it, close any episode left "
            "open, and delete its declaration and what was recorded about it (the last verify, its "
            "session). Its journal of readings and its journal of events stay, and so does any "
            "login in the vault. Undo by adding the instrument again."
        ),
        inputs={"name": "the instrument to remove"},
        surfaces=_WRITES,
        side_effects=True,
        idempotent=True,
        open_world=False,
        risk="reversible-write",
        requires=(INSTRUMENT_DECLARED,),
        next_steps=(NextStep("readings.list", "ok", "confirm it is gone"),),
    ),
    SkillSpec(
        name="readings.events",
        fn=checks_the_name(_events.run),
        description=(
            "What the triggers on the readings instruments saw, from each instrument's event "
            "journal, oldest first: each event's instrument, trigger and version, time, kind (an "
            "episode's started and ended share one incident key; occurred is a moment), severity, "
            "score and detail. Optionally one instrument, optionally since a time. Reads only."
        ),
        inputs={
            "name": "optional: one instrument (its history, even if it is no longer declared)",
            "since": "optional: only events at or after this ISO-8601 time (no offset means local time)",
        },
        surfaces=_READS,
        side_effects=False,
        idempotent=True,
        open_world=False,
        risk="read",
        requires=(),
        next_steps=(
            NextStep(
                "readings.status", "always", "see each instrument's triggers and their health"
            ),
        ),
    ),
    SkillSpec(
        name="readings.diagnose",
        fn=checks_the_name(_diagnose.run),
        description=(
            "Find out why a readings instrument does not work, as a ladder whose first failing rung "
            "names the exact fix: declared, its reader registered, its channel map readable, "
            "its credential resolvable, then the kind's own rungs (for tcp_struct: the host "
            "resolves, the port accepts, a whole record arrives, its time reads as seconds since "
            "the epoch), then the channels against the map, then a few seconds of records. "
            "Contacts the sensor; changes nothing."
        ),
        inputs={"name": "the instrument to diagnose"},
        surfaces=_READS,
        side_effects=False,
        idempotent=True,
        open_world=True,
        risk="read",
        requires=(),
        next_steps=(
            NextStep(
                "readings.verify", "ok", "record a passing verify so the instrument is active"
            ),
        ),
    ),
)


def bind(registry: SkillRegistry) -> list[str]:
    names = []
    for spec in SPECS:
        if not registry.has(spec.name):
            registry.register_skill(spec, mutating=spec.side_effects is True)
        names.append(spec.name)
    return names


def bind_default() -> SkillRegistry:
    """Bind into the process-default registry (what ``axi skills emit-md`` and MCP read)."""
    registry = default_registry()
    bind(registry)
    return registry


__all__ = ["SPECS", "bind", "bind_default"]
