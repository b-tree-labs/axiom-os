# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``/local-only`` and ``/send-anyway``: local-only mode for a session, and the answer to a held turn.

Local-only sends every model call to a local placement and asks no classifier. Entering is immediate;
leaving takes ``/local-only off``, and a workspace declaration (setting ``routing.local_only``) cannot be
left from a session. Every change is an audit record.
"""

from __future__ import annotations

from axiom.llm import local_only

from ..agent import record_mode_change
from ..command_registry import CliSpec, command
from ..follow_ups import FollowUp, result
from ..user_commands import UserCommandPrompt

FOLLOW_UPS = {
    "on": FollowUp(
        "/local-only on", "every model runs locally for this session; no classifier is asked"
    ),
    "off": FollowUp("/local-only off", "leave local-only; questions route by the classifier again"),
    "where": FollowUp("/where", "which model answers and where it runs"),
}
LOCAL_ONLY = "local_only"
_LOCAL_MODES = (LOCAL_ONLY, "export_controlled")


def _workspace_declared() -> bool:
    from axiom.llm.router import _workspace_local_only

    return _workspace_local_only()


def _resend_held(scope, name: str, follow_ups: tuple = ()) -> UserCommandPrompt | None:
    held = scope.held_turn
    if not held:
        return None
    scope.held_turn = ""
    return UserCommandPrompt(command_name=name, prompt=held, follow_ups=follow_ups)


@command(
    "/local-only",
    "Local-only mode: every model runs locally and no classifier is asked (off leaves it)",
    "Model & routing",
    usage="/local-only [on|off|status]",
    follow_ups=FOLLOW_UPS,
    mutates=True,
    cli=CliSpec(("--local-only",), line="/local-only on", help="start the chat in local-only mode"),
    subcommands={
        "on": "Enter local-only mode now (answers a held question locally)",
        "off": "Leave local-only mode",
        "status": "Show whether this session is local-only, and why",
    },
)
def local_only_command(ctx, args):
    scope = ctx.agent.scope
    action = args[0].lower() if args else "status"
    declared = _workspace_declared()
    current = scope.session_mode
    if action == "on":
        # A slash command runs in a terminal chat, one person's process: every call it makes, not only
        # this session's turns, is local-only from here (ADR-293).
        local_only.declare_process()
        if current != LOCAL_ONLY:
            scope.session_mode = LOCAL_ONLY
            record_mode_change(scope, "local_only_on", current, "command")
        resend = _resend_held(scope, "local-only")
        if resend is not None:
            return resend
        return result(
            "/local-only",
            "\n  Local-only is ON for this session: every model call runs on a local model, and no "
            "classifier is asked. /local-only off leaves it.\n",
            "off",
            "where",
        )
    if action == "off":
        if declared:
            return result(
                "/local-only",
                "\n  This workspace is declared local-only (setting routing.local_only), so a session "
                "cannot leave it. Change the setting to leave.\n",
                "where",
            )
        was_process = local_only.process_declared()
        local_only.clear_process()
        if current in _LOCAL_MODES or was_process:
            scope.session_mode = "auto"
            record_mode_change(scope, "local_only_off", current, "command")
        return result(
            "/local-only",
            "\n  Local-only is OFF for this session. Questions may go to any configured model; a "
            "question that looks export-controlled is held for you to decide.\n",
            "on",
            "where",
        )
    if action != "status":
        return "\n  Usage: /local-only [on|off|status]\n"
    if declared:
        state = "ON, declared by this workspace (setting routing.local_only)"
    elif current in _LOCAL_MODES or local_only.process_declared():
        state = "ON for this session (/local-only off leaves it)"
    else:
        state = "OFF"
    return result(
        "/local-only",
        f"\n  Local-only is {state}.\n",
        "off" if declared or current in _LOCAL_MODES or local_only.process_declared() else "on",
        "where",
    )


@command(
    "/send-anyway",
    "Send a held question as is, to any configured model (once)",
    "Model & routing",
    follow_ups=FOLLOW_UPS,
    mutates=True,
)
def send_anyway_command(ctx, args):
    scope = ctx.agent.scope
    held = scope.held_turn
    if not held:
        return "\n  Nothing is held. A question is held only when it looks export-controlled.\n"
    scope.send_anyway = held
    record_mode_change(scope, "send_anyway", scope.session_mode, "command")
    return _resend_held(scope, "send-anyway")
