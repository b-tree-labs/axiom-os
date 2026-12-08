# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``axi instrument readings``: declare, verify, start, stop and observe readings instruments.

    axi instrument readings add <name> --kind tcp_struct --host <host> --port <port>
                                       --format <struct format> --fields <a,b,c> --time <field>
                                       --channel-map <file> [--sensitivity <class>]
                                       [--max-journal-mb N] [--credential-ref <ref>]
    axi instrument readings verify <name>
    axi instrument readings list [--kinds | --triggers]
    axi instrument readings status [<name>]
    axi instrument readings events [<name>] [--since <iso>]
    axi instrument readings start <name>
    axi instrument readings stop <name>
    axi instrument readings diagnose <name>
    axi instrument readings install       # capture comes back after a reboot
    axi instrument readings uninstall
    axi instrument readings revoke <name>

Readings is instrument kind ``readings`` (ADR-275): the ``instrument`` noun hands this
module the rest of the command line and the command the person typed as ``prog``. Every
verb takes ``--json`` and is a thin wrapper over skill ``readings.<verb>`` (ADR-056). A
source kind's own flags come from its registration. A trigger is attached by
configuration and ``connector reload``, so there is no verb for that, and no verb prints
readings: a trigger reads them.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Any

from ..naming import command as _command

#: Every verb, in the order ``--help`` lists them: video's.
VERBS = (
    "add",
    "verify",
    "list",
    "status",
    "start",
    "stop",
    "diagnose",
    "install",
    "uninstall",
    "revoke",
    "events",
)

#: Prefix of the argparse destinations that hold a kind's own parameters.
SOURCE_PREFIX = "source__"


def skill_for(verb: str) -> str:
    return f"readings.{verb}"


def _cli_name() -> str:
    from ..naming import cli_name

    return cli_name()


def _kind_flags(parser: argparse.ArgumentParser) -> None:
    """``--<param>`` for every parameter any registered kind declares (union, first help wins)."""
    from ..sources import source_kinds

    seen: set[str] = set()
    for kind in source_kinds():
        for param in kind.params:
            if param.name in seen:
                continue
            seen.add(param.name)
            extra: dict[str, Any] = {}
            if param.choices:
                extra["choices"] = list(param.choices)
            parser.add_argument(
                f"--{param.name.replace('_', '-')}",
                dest=f"{SOURCE_PREFIX}{param.name}",
                default=None,
                help=f"({kind.kind}) {param.help}"
                + ("; comma-separated" if param.multiple else "")
                + (f"; default {param.default}" if param.default else ""),
                **extra,
            )


def get_parser(prog: str | None = None) -> argparse.ArgumentParser:
    """The readings verbs. ``prog`` is the command the person typed (``acme instrument readings``)."""
    from ..sources import source_kinds

    cli = _cli_name()
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="print the result envelope as JSON")

    parser = argparse.ArgumentParser(
        prog=prog or _command(),
        description=(
            "Readings instruments: declare, verify, capture and observe sensors that send numbers "
            "(instrument kind readings; ADR-275)."
        ),
    )
    sub = parser.add_subparsers(dest="verb", metavar="{" + ",".join(VERBS) + "}")

    add = sub.add_parser("add", parents=[common], help="declare an instrument and verify it")
    add.add_argument("name", help="the instrument's name (lowercase letters, digits, - and _)")
    add.add_argument(
        "--kind",
        required=True,
        choices=[k.kind for k in source_kinds()],
        help="the reader: how the node reads this instrument",
    )
    add.add_argument(
        "--channel-map",
        dest="channel_map",
        required=True,
        help="the site's channel map: what each channel is, with its unit",
    )
    add.add_argument(
        "--sensitivity",
        default=None,
        help="the class of every record (open, internal, ec-controlled, itar, restricted; "
        "default internal)",
    )
    add.add_argument(
        "--max-journal-mb",
        dest="max_journal_mb",
        type=int,
        default=None,
        help="the journal's size bound in megabytes (default 1024)",
    )
    add.add_argument(
        "--credential-ref",
        dest="credential_ref",
        default=None,
        help=f"where a login is held, for a sensor that needs one (store it with `{cli} vault set`)",
    )
    _kind_flags(add)

    for verb, helptext in (
        ("verify", "read the sensor for a few seconds and record what it sent"),
        ("start", "start capturing a verified instrument"),
        ("stop", "stop capturing an instrument"),
        ("diagnose", "find the first thing that is wrong with an instrument, and its fix"),
        ("revoke", "remove an instrument: stop it, delete its declaration; its journals stay"),
    ):
        p = sub.add_parser(verb, parents=[common], help=helptext)
        p.add_argument("name")

    ls = sub.add_parser(
        "list", parents=[common], help="declared instruments, registered readers, or triggers"
    )
    what = ls.add_mutually_exclusive_group()
    what.add_argument("--kinds", action="store_true", help="list the registered readers instead")
    what.add_argument(
        "--triggers", action="store_true", help="list the triggers that can be attached instead"
    )

    ev = sub.add_parser("events", parents=[common], help="what the triggers saw")
    ev.add_argument("name", nargs="?", default=None, help="optional: one instrument")
    ev.add_argument("--since", default=None, help="only events at or after this ISO-8601 time")

    st = sub.add_parser("status", parents=[common], help="each instrument's capture and counters")
    st.add_argument("name", nargs="?", default=None)

    sub.add_parser(
        "install", parents=[common], help="capture started instruments again after a reboot"
    )
    sub.add_parser(
        "uninstall", parents=[common], help="remove the boot unit; started instruments stay started"
    )
    return parser


def _params(args: argparse.Namespace) -> dict[str, Any]:
    if args.verb == "add":
        source = {
            key[len(SOURCE_PREFIX) :]: value
            for key, value in vars(args).items()
            if key.startswith(SOURCE_PREFIX) and value is not None
        }
        params: dict[str, Any] = {
            "name": args.name,
            "kind": args.kind,
            "channel_map": args.channel_map,
            "source": source,
        }
        for key in ("sensitivity", "max_journal_mb", "credential_ref"):
            if getattr(args, key) is not None:
                params[key] = getattr(args, key)
        return params
    if args.verb == "list":
        return {"kinds": bool(args.kinds), "triggers": bool(args.triggers)}
    if args.verb == "events":
        return {k: v for k, v in (("name", args.name), ("since", args.since)) if v}
    if args.verb == "status":
        return {"name": args.name} if args.name else {}
    if args.verb in ("install", "uninstall"):
        return {}
    return {"name": args.name}


def _invoke(capability: str, params: dict[str, Any]):
    from axiom.infra.paths import get_user_state_dir
    from axiom.infra.skill_dispatch import CLI_SURFACE, invoke_capability
    from axiom.infra.skills import SkillContext, SkillRegistry

    from ..skills import bind

    registry = SkillRegistry()
    bind(registry)
    ctx = SkillContext(
        registry=registry, state_dir=get_user_state_dir(), logger=logging.getLogger("axi.readings")
    )
    return invoke_capability(registry, capability, params, ctx, surface=CLI_SURFACE)


# ---- rendering ----------------------------------------------------------------


def _age(seconds: Any) -> str:
    return "never" if seconds is None else f"{float(seconds):.1f} s ago"


def _verify_line(report: dict[str, Any]) -> str:
    rate = f" at {report['rate_hz']:g} Hz" if report.get("rate_hz") else ""
    channels = ", ".join(f"{c} ({u})" for c, u in (report.get("channels") or {}).items())
    offset = report.get("clock_offset_s")
    clock = (
        f"; the sensor's clock is {offset:+g} s from this machine's" if offset is not None else ""
    )
    return f"{report.get('records')} records{rate}; channels {channels}{clock}"


def _print_verify(name: str, record: dict[str, Any]) -> None:
    if record.get("ok"):
        report = record.get("report") or {}
        print(f"{name}: {_verify_line(report)}; first record in {report.get('latency_ms'):.0f} ms")
    else:
        print(f"{name}: not verified: {record.get('error')}")
        if record.get("fix"):
            print(f"  fix: {record['fix']}")


def _print_service(service: dict[str, Any]) -> None:
    if not service:
        return
    pids = ", ".join(str(s["pid"]) for s in service.get("running") or [])
    running = f"running (pid {pids})" if pids else "not running"
    installed = (
        f"installed ({service.get('provider')})" if service.get("installed") else "not installed"
    )
    print(f"boot service: {installed}, {running}")
    if service.get("note"):
        print(f"  note: {service['note']}")


def _n(count: Any, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


def _print_status(rows: list[dict[str, Any]]) -> None:
    if not rows:
        print(f"(no readings instruments are declared; `{_command()} add` declares one)")
        return
    for row in rows:
        print(
            f"{row['name']}  {row['kind']}  {row['health']}  {row['state']}"
            + ("  (started)" if row["started"] else "")
        )
        shown = {k: v for k, v in (row.get("source") or {}).items() if k != "kind"}
        if shown:
            print("  reader: " + ", ".join(f"{k}={v}" for k, v in shown.items()))
        print(f"  channel map: {row.get('channel_map')}; sensitivity {row.get('sensitivity')}")
        if row.get("credential_ref"):
            print(f"  login: {row['credential_ref']}")
        if row.get("pid"):
            rate = f"{row['rate_hz']:g} Hz" if row.get("rate_hz") else "rate unknown"
            offset = row.get("clock_offset_s")
            clock = f", sensor clock {offset:+g} s" if offset is not None else ""
            print(
                f"  pid {row['pid']}: {_n(row['records'], 'record')}, {rate}, last record "
                f"{_age(row.get('last_record_age_s'))}, {_n(row['reconnects'], 'reconnect')}, "
                f"{_n(row['partial'], 'partial record')}, {_n(row['repeats'], 'repeat')}{clock}"
            )
        journal = row.get("journal") or {}
        if journal:
            print(
                f"  journal: {_n(journal.get('records'), 'record')}, {journal.get('bytes')} bytes, "
                f"{journal.get('dropped')} dropped, {journal.get('unwritten')} refused"
            )
        verify = row.get("verify") or {}
        if verify:
            result = (
                _verify_line(verify.get("report") or {})
                if verify.get("ok")
                else verify.get("error")
            )
            print(f"  last verify {verify.get('at')}: {result}")
        for key in ("error", "fix", "note"):
            if row.get(key):
                print(f"  {key}: {row[key]}")
        for copy in row.get("standby") or []:
            print(f"  waiting copy: pid {copy.get('pid')}, {copy.get('buffered') or 0} kept")
        for t in row.get("triggers") or []:
            parts = [_n(t["records"], "record"), _n(t["events"], "event")]
            if t.get("on"):
                parts.append(
                    f"on {', '.join(t['on'])} ({_n(t.get('events_in') or 0, 'event')} given)"
                )
            if t.get("errors"):
                parts.append(_n(t["errors"], "error"))
            print(f"  trigger {t.get('trigger') or t['name']}: {t['state']}, " + ", ".join(parts))
            if t.get("last_error") and (t.get("state") == "failed" or t.get("errors")):
                print(f"    last error: {t['last_error']}")
            if t.get("fix"):
                print(f"    fix: {t['fix']}")
        running = {t["name"] for t in row.get("triggers") or []}
        idle = [n for n in row.get("attached") or [] if n not in running]
        if idle:
            print(f"  attached: {', '.join(idle)} (they run while the instrument is captured)")


def _print_table(rows: list[dict[str, Any]], columns: tuple[str, ...]) -> None:
    from axiom.infra.cli_format import Column, table, terminal_width

    for line in table(
        [tuple(str(r.get(c, "")) for c in columns) for r in rows],
        [Column(c, wrap=(c == columns[-1])) for c in columns],
        width=terminal_width(reserve=2),
        headers=True,
    ):
        print(line)


def _local_time(ts: Any) -> str:
    from datetime import datetime

    try:
        return datetime.fromisoformat(str(ts)).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return str(ts)


def _print_events(rows: list[dict[str, Any]]) -> None:
    if not rows:
        print("(no events yet: a trigger attached to a started instrument writes them here)")
        return
    _print_table(
        [
            {
                "time": _local_time(r.get("ts", "")),
                "kind": r.get("kind", ""),
                "severity": r.get("severity", ""),
                "incident key": r.get("incident_key", ""),
            }
            for r in rows
        ],
        ("time", "kind", "severity", "incident key"),
    )


def _print_ladder(ladder: dict[str, Any]) -> None:
    from axiom.infra.cli_format import Column, table, terminal_width

    rows = []
    for step in ladder.get("steps") or []:
        mark = {True: "✓", False: "✗", None: "·"}[step["ok"]]
        rows.append((mark, step["step"], step["detail"]))
        if step["ok"] is False and step.get("fix"):
            rows.append(("", "", f"fix: {step['fix']}"))
    for line in table(
        rows,
        [Column(""), Column("rung"), Column("detail", wrap=True)],
        width=terminal_width(reserve=2),
    ):
        print(line)


def _render(verb: str, value: Any, result: Any) -> None:
    value = value or {}
    if verb == "add" and "verify" in value:
        print(f"declared {value['name']} ({value['kind']}) at {value['path']}")
        _print_verify(value["name"], value["verify"])
    elif verb == "verify" and "ok" in value:
        _print_verify(value["name"], value)
    elif verb == "list" and "triggers" in value:
        rows = [
            {
                **r,
                "what it does": r.get("description")
                if r["state"] == "registered"
                else r.get("reason"),
            }
            for r in value["triggers"]
        ]
        if rows:
            _print_table(rows, ("name", "version", "state", "origin", "what it does"))
        else:
            print("(no triggers are registered: a portfolio package adds them)")
    elif verb == "events" and "events" in value:
        _print_events(value["events"])
    elif verb == "list" and "kinds" in value:
        _print_table(value["kinds"], ("kind", "description"))
    elif verb == "list":
        if value.get("instruments"):
            _print_table(value["instruments"], ("name", "kind", "health", "state"))
        else:
            print(f"(no readings instruments are declared; `{_command()} add` declares one)")
    elif verb == "status":
        _print_status(value.get("instruments") or [])
        _print_service(value.get("service") or {})
    elif verb == "diagnose" and "steps" in value:
        _print_ladder(value)
    else:
        for action in result.actions_taken:
            print(action)


def main(argv: list[str] | None = None, prog: str | None = None) -> int:
    parser = get_parser(prog)
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if not args.verb:
        parser.print_help()
        return 2
    result = _invoke(skill_for(args.verb), _params(args))
    if args.json:
        envelope = {
            "ok": result.ok,
            "value": result.value,
            "errors": result.errors,
            "actions_taken": result.actions_taken,
        }
        if result.unmet:
            envelope["unmet"] = result.unmet
        print(json.dumps(envelope, indent=2, default=str))
        return 0 if result.ok else 1
    if result.ok or result.value:
        _render(args.verb, result.value, result)
    for error in result.errors:
        print(f"error: {error}", file=sys.stderr)
    return 0 if result.ok else 1


cli = main

__all__ = ["SOURCE_PREFIX", "VERBS", "get_parser", "main", "skill_for"]
