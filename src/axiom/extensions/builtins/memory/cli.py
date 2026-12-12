# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``axi memory`` — inspect, record, and migrate the per-principal memory ledger.

Reads, writes, and migrations all flow through CompositionService.
PostgreSQL (or SQLite for smaller nodes) remains the source of truth.

Subcommands:

- ``axi memory show <principal>`` — list the N most-recent episodic
  fragments for a principal, with the composed session-memory
  summary that would flow into a new chat turn.
- ``axi memory record`` — record a single conversation turn into the
  ledger. Same write path the axiom-memory MCP server's append tool
  uses. Accepts flags or JSON-on-stdin (``--json-stdin``); shell
  automation, hooks, and ingest backstops all share this entry point.
- ``axi memory migrate --backfill-accountable-human <scope>`` — walk
  pre-bump (v1) fragments in the scope and assign accountable humans
  where the chain can be unambiguously inferred per ADR-035 §D7.
  Tombstone the original; write a v2 fragment that supersedes it.
- ``axi memory forget`` — redact fragments from recall (soft-delete /
  tombstone), gated on Right.CONTROL, with an audit trail. Select by
  explicit fragment id(s) or by ``--principal`` narrowed with ``--match``
  (a full-history purge requires ``--all``); ``--dry-run`` previews.
- ``axi memory absorb`` — ingest a harness's native memory (ADR-087
  D8): read-only adapter scan → origin-stamped fragments via the D2
  import primitive. Re-absorb is a no-op.
- ``axi memory conflicts list`` — the kept-both dedup conflict queue,
  read-only in P2 (no adjudication verbs yet).
- ``axi memory dedup recluster`` — invocable corpus-health
  entity-resolution pass (no scheduler wiring in P2).

Summary regeneration and hard (crypto-shred) erasure remain follow-ons.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from axiom.setup.renderer import _c, _Colors, _use_color
from axiom.infra.paths import get_user_state_dir


def _brand_cli() -> str:
    """The command the operator actually typed.

    These lines said "axi" unconditionally, so a consumer distribution's CLI
    told the operator to run a command that does not exist on their machine.
    """
    try:
        from axiom.infra.branding import get_branding

        return get_branding().cli_name
    except Exception:  # noqa: BLE001
        return "axi"


def _h1(text: str) -> str:
    """Top-level header — bold accent-blue when color, raw otherwise."""
    return _c(_Colors.BOLD + _Colors.ACCENT_BLUE, text) if _use_color() else f"# {text}"


def _h2(text: str) -> str:
    """Subheader — bold when color, raw otherwise."""
    return _c(_Colors.BOLD, text) if _use_color() else f"## {text}"


def _bold(text: str) -> str:
    return _c(_Colors.BOLD, text) if _use_color() else f"**{text}**"


def _code_inline(text: str) -> str:
    return _c(_Colors.CYAN, text) if _use_color() else f"`{text}`"


def _dim_italic(text: str) -> str:
    """Italic-via-dim. Pure terminals lack italic; dim is the closest semantic."""
    return _c(_Colors.DIM, text) if _use_color() else f"_{text}_"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=f"{_brand_cli()} memory",
        description="Inspect, record, and migrate a principal's memory ledger.",
    )
    sub = parser.add_subparsers(dest="action")

    p_show = sub.add_parser(
        "show",
        help="Show a principal's prior-session fragments.",
    )
    p_show.add_argument(
        "principal",
        nargs="?",
        default=None,
        help=(
            "Principal id (e.g. @alice:demo, user@example.org). "
            "Falls back to memory.default_principal setting when omitted."
        ),
    )
    p_show.add_argument(
        "--limit", type=int, default=10,
        help="Maximum fragments to display (default: 10).",
    )
    p_show.add_argument(
        "--classroom-id", default="", dest="classroom_id",
        help=(
            "Optional classroom id to scope the read to a classroom's "
            "composition service. Defaults to the default runtime "
            "composition service."
        ),
    )
    p_show.add_argument("--json", action="store_true", default=False)

    # ----- record -----------------------------------------------------------
    p_record = sub.add_parser(
        "record",
        help="Record a conversation turn into the ledger.",
        description=(
            "Append a single conversation turn through the same common "
            f"path the MCP write tool and {_brand_cli()} chat use. Provide values "
            "via flags, or pipe a JSON event on stdin via --json-stdin."
        ),
    )
    p_record.add_argument(
        "--principal", dest="principal_id", default=None,
        help="Principal id (e.g. user@example.org). Required unless --json-stdin.",
    )
    p_record.add_argument(
        "--tool", default=None,
        help=(
            "Originating tool — claude-code, chatgpt, gemini, opencode, "
            "axi-chat. Required unless --json-stdin."
        ),
    )
    p_record.add_argument(
        "--model", default=None,
        help="Model id (opus-4-7, gpt-4, gemini-2-flash). Optional.",
    )
    p_record.add_argument(
        "--user-input", dest="user_input", default="",
        help="The user's prompt for this turn.",
    )
    p_record.add_argument(
        "--assistant-output", dest="assistant_output", default="",
        help="The assistant's response text.",
    )
    p_record.add_argument(
        "--summary", default=None,
        help="Optional one-line summary; auto-generated if omitted.",
    )
    p_record.add_argument(
        "--scope", default="user",
        help="Logical scope (default: 'user' for cross-tool memory).",
    )
    p_record.add_argument(
        "--json-stdin", dest="json_stdin", action="store_true", default=False,
        help="Read a JSON event from stdin instead of using flags.",
    )
    p_record.add_argument(
        "--json", action="store_true", default=False,
        help="Emit the resulting fragment summary as JSON.",
    )

    # ----- forget -----------------------------------------------------------
    # ----- capture-sweep ------------------------------------------------------
    p_sweep = sub.add_parser(
        "capture-sweep",
        help="Sweep every harness on disk into the ledger (cross-tool capture).",
        description=(
            "One pass over Claude Code, Codex and Cursor transcripts, folding "
            "new conversation turns into the principal's ledger. Reports "
            "FRAGMENTS WRITTEN per tool — not files touched — and fails when "
            "the ledger's newest captured turn is older than the staleness "
            "threshold, which is the signal a watchdog should alert on."
        ),
    )
    p_sweep.add_argument(
        "--principal", default=None,
        help="Ledger owner (defaults to memory.default_principal).",
    )
    p_sweep.add_argument(
        "--claude-projects", default=None,
        help="Claude Code project root (default: ~/.claude/projects).",
    )
    p_sweep.add_argument(
        "--codex-sessions", default=None,
        help="Codex rollout root (default: ~/.codex/sessions).",
    )
    p_sweep.add_argument(
        "--cursor-path", action="append", default=None, dest="cursor_paths",
        help=(
            "Cursor state.vscdb to sweep (repeatable). Default: the "
            "per-platform Cursor stores that exist on this machine."
        ),
    )
    p_sweep.add_argument(
        "--lookback-days", type=int, default=None,
        help="Only sweep transcripts modified within N days (default 2).",
    )
    p_sweep.add_argument(
        "--max-ledger-age-hours", type=float, default=None,
        help="Staleness threshold before the sweep reports failure (default 24).",
    )
    p_sweep.add_argument(
        "--no-salience", action="store_true",
        help="Disable the salience gate and capture every turn verbatim.",
    )
    p_sweep.add_argument("--json", action="store_true", help="Emit JSON.")

    # ----- capture-watch --------------------------------------------------------
    p_watch = sub.add_parser(
        "capture-watch",
        help="Watchdog: run capture-sweep through a runtime; OK / STALE / UNKNOWN.",
        description=(
            "Runs `capture-sweep --json` through the runtime a scheduled job "
            "uses and classifies the result. Only schema-versioned output can "
            "say OK or STALE; anything else (a missing verb, a traceback) is "
            "UNKNOWN: the tooling is broken, not the ledger. Alerts once on "
            "entering a bad state, once on recovery, and daily while it "
            "persists. Exit 0 OK, 1 STALE, 2 UNKNOWN."
        ),
    )
    p_watch.add_argument(
        "--axi", default=None,
        help="The console script the job runs (default: this CLI's).",
    )
    p_watch.add_argument(
        "--to", action="append", default=None, dest="recipients",
        help="Send alerts through HERALD to this recipient (repeatable).",
    )
    p_watch.add_argument(
        "--state-file", default=None,
        help="Watch record (default: <state>/memory/capture-watch.json).",
    )
    p_watch.add_argument("--json", action="store_true", help="Emit JSON.")

    # ----- hook (at-turn capture) ---------------------------------------------
    p_hook = sub.add_parser(
        "hook",
        help="Capture the transcript named in a harness hook payload (at-turn).",
        description=(
            "Invoked by the harness on its own events (Claude Code Stop / "
            "SessionEnd), reading the hook payload and folding that "
            "session's new turns into the ledger. Runs inside the user's "
            "conversation, so it ALWAYS exits 0 and never raises: a memory "
            "backstop must not be able to break the session it observes."
        ),
    )
    p_hook.add_argument(
        "--payload-file", default=None,
        help="File holding the hook payload JSON (default: read stdin).",
    )
    p_hook.add_argument(
        "--unlink-payload", action="store_true",
        help="Delete the payload file after reading (temp-file callers).",
    )
    p_hook.add_argument(
        "--principal", default=None,
        help="Ledger owner (defaults to memory.default_principal).",
    )
    p_hook.add_argument("--json", action="store_true", help="Emit JSON.")

    # ----- hook-install / hook-uninstall ---------------------------------------
    p_hook_install = sub.add_parser(
        "hook-install",
        help="Register at-turn capture in the harness settings.",
        description=(
            "Adds Stop and SessionEnd hooks to ~/.claude/settings.json so "
            "capture happens when a turn completes rather than when a timer "
            "fires. Backs the file up first, refuses to rewrite settings it "
            "cannot parse, and preserves hooks installed by anything else."
        ),
    )
    p_hook_install.add_argument(
        "--settings", default=None,
        help="Settings file to edit (default: ~/.claude/settings.json).",
    )
    p_hook_install.add_argument(
        "--axi", default=None,
        help="axi binary the hook should invoke (default: the pinned service venv).",
    )
    p_hook_install.add_argument("--json", action="store_true", help="Emit JSON.")

    p_hook_uninstall = sub.add_parser(
        "hook-uninstall",
        help="Remove at-turn capture hooks from the harness settings.",
    )
    p_hook_uninstall.add_argument(
        "--settings", default=None,
        help="Settings file to edit (default: ~/.claude/settings.json).",
    )
    p_hook_uninstall.add_argument("--json", action="store_true", help="Emit JSON.")

    # ----- backfill-history ---------------------------------------------------
    p_hist = sub.add_parser(
        "backfill-history",
        help="Recover prompts from ~/.claude/history.jsonl (survives transcript deletion).",
        description=(
            "Claude Code deletes session transcripts on a rolling "
            "cleanupPeriodDays window, but history.jsonl keeps every prompt "
            "the user typed. This recovers those prompts as PROMPT-ONLY "
            "turns (marked extra.capture_mode=prompt_only) for the periods "
            "whose transcripts are gone. Assistant responses from those "
            "sessions are unrecoverable. Prompts whose full exchange is "
            "already in the ledger are skipped, not duplicated. This is a "
            "backfill, not part of the recurring sweep."
        ),
    )
    p_hist.add_argument(
        "--principal", default=None,
        help="Ledger owner (defaults to memory.default_principal).",
    )
    p_hist.add_argument(
        "--path", default=None,
        help="History file (default: ~/.claude/history.jsonl).",
    )
    p_hist.add_argument(
        "--reset", action="store_true",
        help=(
            "Clear previously backfilled prompt-only fragments first, so an "
            "improved read of the same history source replaces them instead "
            "of being skipped as already-captured."
        ),
    )
    p_hist.add_argument(
        "--dry-run", action="store_true",
        help="Report what would be recovered without writing.",
    )
    p_hist.add_argument(
        "--no-salience", action="store_true",
        help="Disable the salience gate and recover every prompt.",
    )
    p_hist.add_argument("--json", action="store_true", help="Emit JSON.")

    # ----- repair-hollow ------------------------------------------------------
    p_repair = sub.add_parser(
        "repair-hollow",
        help="Purge content-free chat_turn fragments so they can be recaptured.",
        description=(
            "Removes chat_turn fragments that carry neither user_input nor "
            "assistant_output. These are residue of the pair-wise transcript "
            "parser, and because ingest dedupes on source_uuid each one "
            "permanently blocked its turn from ever being captured. Purging "
            "them frees those uuids; re-run capture-sweep afterwards to "
            "recover the real conversation."
        ),
    )
    p_repair.add_argument(
        "--principal", default=None,
        help="Ledger owner (defaults to memory.default_principal).",
    )
    p_repair.add_argument(
        "--include-partial", action="store_true",
        help=(
            "Also purge turns captured mid-answer (prompt present, "
            "assistant side empty), but only where the session transcript "
            "still exists so a re-sweep can recapture them whole."
        ),
    )
    p_repair.add_argument(
        "--dry-run", action="store_true",
        help="Report what would be purged without changing anything.",
    )
    p_repair.add_argument("--json", action="store_true", help="Emit JSON.")

    # ----- repair-import-account ----------------------------------------------
    p_reacct = sub.add_parser(
        "repair-import-account",
        help="Re-home imported memories stamped with the placeholder account 'local'.",
        description=(
            "Imports that named no account recorded 'local', and recall refuses a "
            "memory from another account, so those memories were never served. This "
            "reverses any merge that folded your own copy into a 'local' copy, then "
            "retires each 'local' copy that now has a live copy under your account. "
            "A 'local' copy with no replacement is left live and reported."
        ),
    )
    p_reacct.add_argument(
        "--principal", default=None,
        help="Ledger owner (defaults to memory.default_principal).",
    )
    p_reacct.add_argument(
        "--dry-run", action="store_true",
        help="Report what would change without changing anything.",
    )
    p_reacct.add_argument("--json", action="store_true", help="Emit JSON.")

    # ----- migrate-legacy-ledger ----------------------------------------------
    p_legacy = sub.add_parser(
        "migrate-legacy-ledger",
        help="Carry memories from a pre-Postgres ledger file into the live ledger.",
        description=(
            "Reads a memory ledger file written before the ledger moved to Postgres "
            "(by default memory/artifacts.db in the state folder) and registers each live memory "
            "unchanged: same id, same provenance. Memories the live ledger already "
            "holds in any state, hollow conversation captures, and imports stamped with "
            "the placeholder account 'local' are left behind and counted. Running it "
            "again changes nothing."
        ),
    )
    p_legacy.add_argument(
        "--source", default=None,
        help="Ledger file to read (default: memory/artifacts.db in the state folder).",
    )
    p_legacy.add_argument(
        "--principal", default=None,
        help="Only this owner's memories (default: every owner in the file).",
    )
    p_legacy.add_argument(
        "--dry-run", action="store_true",
        help="Report what would be migrated without changing anything.",
    )
    p_legacy.add_argument("--json", action="store_true", help="Emit JSON.")

    p_forget = sub.add_parser(
        "forget",
        help="Redact fragments from recall (soft-delete / tombstone).",
        description=(
            "Remove fragments from a principal's recall. Redaction, not "
            "erasure: the row + reason are kept for audit; reads and recall "
            "exclude it. Requires Right.CONTROL over each fragment (the master "
            "always has it). Select by explicit fragment id(s), or by "
            "--principal narrowed with --match; forgetting a principal's "
            "entire history requires --all."
        ),
    )
    p_forget.add_argument(
        "fragment_ids", nargs="*",
        help="Explicit fragment id(s) to forget (optional).",
    )
    p_forget.add_argument(
        "--principal", default=None,
        help=(
            "Principal whose memory you're managing — the caller-asserted "
            "requester for the CONTROL check (as with show/record)."
        ),
    )
    p_forget.add_argument(
        "--match", default=None,
        help="Only forget fragments whose content contains this substring.",
    )
    p_forget.add_argument(
        "--all", action="store_true", default=False, dest="forget_all",
        help="Confirm a full purge of the principal's fragments (no --match).",
    )
    p_forget.add_argument(
        "--reason", default="forget",
        help="Deletion reason recorded on the tombstone + audit entry.",
    )
    p_forget.add_argument(
        "--dry-run", action="store_true", default=False, dest="dry_run",
        help="Report what would be forgotten without changing anything.",
    )
    p_forget.add_argument(
        "--classroom-id", default="", dest="classroom_id",
        help="Scope to a classroom's composition service (default: runtime).",
    )
    p_forget.add_argument("--json", action="store_true", default=False)

    # ----- export -----------------------------------------------------------
    p_export = sub.add_parser(
        "export",
        help="Export a principal's memory as a signed portable bundle.",
        description=(
            "Write a signed tar.gz bundle (fragments + session checkpoints "
            "+ audit slice + manifest) for moving this principal's memory "
            "to another account or node (ADR-087 D9). Vault content is "
            "never exported in plaintext."
        ),
    )
    p_export.add_argument(
        "--principal", default=None,
        help=(
            "Principal whose memory to export. Falls back to the "
            "memory.default_principal setting when omitted."
        ),
    )
    p_export.add_argument(
        "--out", required=True,
        help="Path for the bundle (e.g. ~/alice-memory.tar.gz).",
    )
    p_export.add_argument(
        "--include-vault", action="store_true", default=False,
        dest="include_vault",
        help=(
            "Refused: opt-in re-encrypted vault export is not yet "
            "supported; vault fragments are always excluded."
        ),
    )
    p_export.add_argument(
        "--sessions-dir", default=None, dest="sessions_dir",
        help="Override the session-checkpoint directory (default: state dir).",
    )
    p_export.add_argument(
        "--harness-store", action="append", dest="harness_stores",
        default=None,
        help=(
            "Also carry a harness's native session store (transcripts, "
            "metadata, checkpoints) — repeatable; e.g. claude-code, codex. "
            "Fail-closed secret scan runs on every store file."
        ),
    )
    p_export.add_argument(
        "--store-exclude", action="append", dest="store_excludes",
        default=None,
        help=(
            "Home-relative glob to leave out of harness stores "
            "(repeatable) — the escape hatch when the secret scan refuses."
        ),
    )
    p_export.add_argument(
        "--home", default=None,
        help="Override the harness home directory (default: $HOME).",
    )
    p_export.add_argument(
        "--skip-fragment", action="append", dest="skip_fragments",
        default=None, metavar="ID",
        help=(
            "Leave a credential-flagged fragment out of the bundle "
            "(repeatable). Prefer vaulting or forgetting it; skips are "
            "counted in the manifest."
        ),
    )
    p_export.add_argument("--json", action="store_true", default=False)

    # ----- import -----------------------------------------------------------
    p_import = sub.add_parser(
        "import",
        help="Import a signed bundle, re-homing it to a new principal.",
        description=(
            "Verify a portable bundle (member hashes + manifest signature; "
            "fail-closed) and re-home its fragments to the assumed "
            "principal via the ADR-026 dual-signature ceremony. Re-import "
            "of the same bundle is a no-op."
        ),
    )
    p_import.add_argument(
        "bundle", help=f"Path to a bundle produced by `{_brand_cli()} memory export`.",
    )
    p_import.add_argument(
        "--assume-principal", required=True, dest="assume_principal",
        help=(
            "Destination identity that becomes the new master of every "
            "imported fragment (e.g. your work-account principal)."
        ),
    )
    p_import.add_argument(
        "--dry-run", action="store_true", default=False, dest="dry_run",
        help="Verify + report what would be imported without writing.",
    )
    p_import.add_argument(
        "--sessions-dir", default=None, dest="sessions_dir",
        help=(
            "Override where session checkpoints are restored "
            "(default: state dir)."
        ),
    )
    p_import.add_argument(
        "--home", default=None,
        help=(
            "Where harness session stores are restored (default: $HOME). "
            "Existing files are never overwritten."
        ),
    )
    p_import.add_argument("--json", action="store_true", default=False)

    # ----- absorb -----------------------------------------------------------
    p_absorb = sub.add_parser(
        "absorb",
        help="Absorb a harness's native memory into the ledger (read-only scan).",
        description=(
            "Scan one harness-native memory store with its read-only "
            "adapter and land the memories through the D2 import "
            "primitive, stamped with their SourceOrigin coordinate. "
            "Re-absorb is a no-op; content drift under a stable source "
            "ref is kept-both and queued as a conflict; the source store "
            "is never written."
        ),
    )
    p_absorb.add_argument(
        "--harness", required=True,
        help=(
            "Source memory model: agents-md | claude-code | codex | "
            "cline | continue | cursor | gemini-cli | goose | hermes | letta | roo."
        ),
    )
    p_absorb.add_argument(
        "--account", default="local",
        help=(
            "Opaque provider-scoped account label. Default: the importing person's "
            "account, so recall serves the import to them."
        ),
    )
    p_absorb.add_argument(
        "--principal", default=None,
        help=(
            "Owner of the absorbed memories. Falls back to the "
            "memory.default_principal setting when omitted."
        ),
    )
    p_absorb.add_argument(
        "--home", default=None,
        help="Override the harness home directory (claude-code, gemini-cli, codex, hermes).",
    )
    p_absorb.add_argument(
        "--root", action="append", dest="roots", default=None,
        help="Project root (repeatable; required for agents-md, cursor, cline, continue, roo).",
    )
    p_absorb.add_argument(
        "--path", default=None,
        help="Store path: goose memory dir / letta sqlite db.",
    )
    p_absorb.add_argument(
        "--no-dedup", action="store_true", dest="no_dedup", default=False,
        help="Skip the write-time near-neighbor check; land candidates verbatim.",
    )
    p_absorb.add_argument(
        "--dry-run", action="store_true", dest="dry_run", default=False,
        help="Scan + classify; write nothing.",
    )
    p_absorb.add_argument("--json", action="store_true", default=False)

    # ----- conflicts --------------------------------------------------------
    p_conflicts = sub.add_parser(
        "conflicts",
        help="Inspect the kept-both dedup conflict queue (read-only).",
        description=(
            "Conflicting/ambiguous memories are kept both and queued, "
            "never auto-merged (ADR-087 D3). P2 exposes the queue "
            "read-only; adjudication verbs are a later knob decision."
        ),
    )
    p_conflicts.add_argument(
        "subaction", choices=["list"],
        help="Only 'list' exists in P2 — the queue is read-only.",
    )
    p_conflicts.add_argument(
        "--principal", default=None,
        help="Filter to one principal's conflicts (default: all).",
    )
    p_conflicts.add_argument("--json", action="store_true", default=False)

    # ----- dedup ------------------------------------------------------------
    p_dedup = sub.add_parser(
        "dedup",
        help="Entity-resolution passes over a principal's memory.",
        description=(
            "`recluster` runs the invocable corpus-health pass: exact/"
            "near-duplicate clusters fold reversibly into their earliest "
            "fragment, ambiguous pairs queue as conflicts, vault and "
            "open conflicts are never touched. No scheduler wiring in P2 "
            "— invoke it explicitly."
        ),
    )
    p_dedup.add_argument(
        "subaction", choices=["recluster"],
        help="Only 'recluster' exists in P2.",
    )
    p_dedup.add_argument(
        "--principal", default=None,
        help=(
            "Principal whose memory to recluster. Falls back to the "
            "memory.default_principal setting when omitted."
        ),
    )
    p_dedup.add_argument(
        "--dry-run", action="store_true", dest="dry_run", default=False,
        help="Report what would merge/queue without changing anything.",
    )
    p_dedup.add_argument("--json", action="store_true", default=False)

    # ----- ingest -----------------------------------------------------------
    p_ingest = sub.add_parser(
        "ingest",
        help="Ingest a Claude Code session transcript into the ledger.",
        description=(
            "Walk a Claude Code session JSONL transcript and fold each "
            "user/assistant turn pair into the principal's memory ledger "
            f"via the same common path `{_brand_cli()} memory record` and the MCP "
            "write tool use. Lossless backstop for tools whose session "
            "logs are accessible on disk; complements model-driven MCP "
            "writes by capturing turns the model didn't think to log."
        ),
    )
    p_ingest.add_argument(
        "path", help="Path to a Claude Code session .jsonl file.",
    )
    p_ingest.add_argument(
        "--principal", dest="principal_id", default=None,
        help=(
            "Principal id to attribute the fragments to. Falls back to "
            "memory.default_principal setting when omitted."
        ),
    )
    p_ingest.add_argument(
        "--tool", default="claude-code",
        help=(
            "Originating tool whose transcript format to parse. "
            "Supported: claude-code (canonical). Stubs that raise with "
            "a contributor pointer: opencode, gemini, chatgpt-desktop. "
            "Default: claude-code."
        ),
    )
    p_ingest.add_argument(
        "--limit", type=int, default=None,
        help="Cap on turn pairs ingested (default: no cap).",
    )
    p_ingest.add_argument(
        "--dry-run", action="store_true", default=False,
        help="Report counts only; don't write fragments.",
    )
    p_ingest.add_argument(
        "--watch", action="store_true", default=False,
        help=(
            "Poll the transcript on a fixed interval and ingest new "
            "turn pairs as they appear. Idempotent — re-running across "
            "iterations is safe. Ctrl+C to stop."
        ),
    )
    p_ingest.add_argument(
        "--interval", type=float, default=5.0,
        help="Polling interval in seconds for --watch (default 5).",
    )
    p_ingest.add_argument(
        "--max-iterations", dest="max_iterations", type=int, default=None,
        help=(
            "Cap the number of polling cycles in --watch mode "
            "(default: unbounded). Mostly a testing affordance."
        ),
    )
    p_ingest.add_argument(
        "--json", action="store_true", default=False,
        help="Emit the count report as JSON.",
    )

    # ----- register-mcp -----------------------------------------------------
    p_register = sub.add_parser(
        "register-mcp",
        help="Register the axiom-memory MCP server in user-scope Claude config.",
        description=(
            "Add (or update) the axiom-memory entry in ~/.claude.json so "
            "every Claude Code session on this machine reaches the MCP. "
            "Idempotent — safe to run repeatedly. Uses sys.executable so "
            "the entry follows the venv that ran the command."
        ),
    )
    p_register.add_argument(
        "--check", action="store_true", default=False,
        help=(
            "Detection-only: exit 0 if registered, non-zero if missing. "
            f"Used by {_brand_cli()} dr."
        ),
    )
    p_register.add_argument(
        "--all", action="store_true", dest="all_tools", default=False,
        help=(
            "Register the axiom-memory MCP in every detected LLM tool's "
            "user-scope config (Claude Code, Codex, Gemini, OpenCode). "
            "Tools that aren't detected are skipped; not-yet-implemented "
            "tools surface a contributor pointer."
        ),
    )
    p_register.add_argument(
        "--tool", default=None,
        help=(
            "Limit the operation to a single tool by name. Default: "
            "claude-code (back-compat for the existing one-tool flow)."
        ),
    )
    p_register.add_argument(
        "--json", action="store_true", default=False,
        help="Emit the result as JSON.",
    )

    # ----- heartbeat --------------------------------------------------------
    p_heartbeat = sub.add_parser(
        "heartbeat",
        help="Write a single heartbeat fragment (used by cron / launchd).",
        description=(
            "Write one heartbeat fragment to the ledger. Designed to be "
            "invoked on a fixed cadence (default: hourly via launchd). "
            f"{_brand_cli()} dr's heartbeat-freshness check uses the most-recent "
            "heartbeat to detect a broken write path."
        ),
    )
    p_heartbeat.add_argument(
        "--principal", dest="principal_id", default=None,
        help="Principal id; falls back to memory.default_principal pin.",
    )
    p_heartbeat.add_argument(
        "--source", default="axi-monitor",
        help="Provenance source label; default 'axi-monitor'.",
    )
    p_heartbeat.add_argument(
        "--json", action="store_true", default=False,
        help="Emit the resulting fragment id as JSON.",
    )

    # ----- heartbeat-install / heartbeat-uninstall (macOS launchd) ----------
    p_hb_install = sub.add_parser(
        "heartbeat-install",
        help=f"Install the macOS launchd plist that runs `{_brand_cli()} memory heartbeat` hourly.",
        description=(
            "Write ~/Library/LaunchAgents/com.axiom.memory.heartbeat.plist "
            "and load it via launchctl so the heartbeat fires on a fixed "
            "cadence (default: hourly). Idempotent — re-running rewrites "
            "the plist with current values."
        ),
    )
    p_hb_install.add_argument(
        "--interval", type=int, default=3600,
        help="Polling interval in seconds (default 3600 = hourly).",
    )
    p_hb_install.add_argument(
        "--no-load", dest="no_load", action="store_true", default=False,
        help="Write the plist but skip `launchctl load` (debugging).",
    )
    p_hb_install.add_argument(
        "--json", action="store_true", default=False,
        help="Emit the install report as JSON.",
    )

    p_hb_uninstall = sub.add_parser(
        "heartbeat-uninstall",
        help="Unload + remove the launchd plist installed by heartbeat-install.",
    )
    p_hb_uninstall.add_argument(
        "--no-unload", dest="no_unload", action="store_true", default=False,
        help="Remove the plist file but skip `launchctl unload` (debugging).",
    )
    p_hb_uninstall.add_argument(
        "--json", action="store_true", default=False,
        help="Emit the uninstall report as JSON.",
    )

    # ----- migrate ----------------------------------------------------------
    p_migrate = sub.add_parser(
        "migrate",
        help="Migrate fragments to a newer schema version (ADR-035).",
    )
    p_migrate.add_argument(
        "--backfill-accountable-human",
        dest="backfill_scope",
        metavar="SCOPE_ID",
        help=(
            "Walk v1 fragments in SCOPE_ID and assign accountable humans. "
            "Per ADR-035 §D7 + memory-persistence-plan §5: original is "
            "tombstoned (reason=migrated_to_v2); a new v2 fragment "
            "supersedes."
        ),
    )
    p_migrate.add_argument(
        "--default-human",
        dest="default_human",
        default=None,
        help=(
            "Fallback human principal for fragments whose actor is an "
            "agent and cannot be unambiguously linked back to a human. "
            "When omitted, ambiguous fragments are flagged in the audit "
            "projection and skipped."
        ),
    )
    p_migrate.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Report counts only; don't write or tombstone.",
    )
    p_migrate.add_argument(
        "--classroom-id", default="", dest="classroom_id",
        help=(
            "Optional classroom id to scope the migration to a classroom's "
            "composition service (default: runtime composition service)."
        ),
    )
    p_migrate.add_argument("--json", action="store_true", default=False)

    # ----- reindex ----------------------------------------------------------
    p_reindex = sub.add_parser(
        "reindex",
        help="Rebuild the semantic recall corpus from the ledger (backfill).",
        description=(
            "Re-project the ledger into the recall corpus (recall.db). The "
            "corpus is a disposable read-side projection (ADR-088 §5); "
            "fragments recorded before the append→recall index was wired sit "
            f"in the ledger but were never projected, so `{_brand_cli()} memory recall` / "
            "the MCP recall tool serve nothing for them. This backfills them. "
            "Idempotent — safe to re-run. Vault is never projected."
        ),
    )
    p_reindex.add_argument(
        "--principal", default=None,
        help=(
            "Principal whose corpus to rebuild. Falls back to "
            "memory.default_principal when omitted. Ignored with --all."
        ),
    )
    p_reindex.add_argument(
        "--all", action="store_true", dest="all_principals", default=False,
        help="Reindex every principal found in the ledger.",
    )
    p_reindex.add_argument("--json", action="store_true", default=False)

    # ----- port -------------------------------------------------------------
    p_port = sub.add_parser(
        "port",
        help="One-command onboarding: register MCP + absorb harness memory (+ optional bundle).",
        description=(
            "Compose the porting primitives into the single verb a new "
            "(or moved) node runs once: register the MCP server into every "
            "detected client, absorb each detected harness's native memory, "
            "and optionally import a signed export bundle. Every step is "
            "idempotent — safe to re-run. --refresh additionally rebuilds "
            "the recall corpus to repair index drift."
        ),
    )
    p_port.add_argument(
        "--principal", default=None,
        help=(
            "Owner of the ported memories. Falls back to the "
            "memory.default_principal setting when omitted."
        ),
    )
    p_port.add_argument(
        "--account", default="local",
        help=(
            "Opaque provider-scoped account label. Default: the importing person's "
            "account, so recall serves the import to them."
        ),
    )
    p_port.add_argument(
        "--harness", action="append", dest="harnesses", default=None,
        help=(
            "Explicit harness(es) to absorb (repeatable). Default: detect "
            "by store presence (claude-code, codex, gemini-cli, hermes)."
        ),
    )
    p_port.add_argument(
        "--home", default=None,
        help="Override the harness home directory used for detection + absorb.",
    )
    p_port.add_argument(
        "--root", action="append", dest="roots", default=None,
        help="Project root for hierarchy walks (repeatable).",
    )
    p_port.add_argument(
        "--bundle", default=None,
        help="Signed export bundle to import, assumed as --principal.",
    )
    p_port.add_argument(
        "--sessions-dir", dest="sessions_dir", default=None,
        help="Where bundle session checkpoints are restored (default: user state dir).",
    )
    p_port.add_argument(
        "--refresh", action="store_true", default=False,
        help="Force a recall-corpus reindex after absorb/import (drift repair).",
    )
    p_port.add_argument(
        "--dry-run", action="store_true", dest="dry_run", default=False,
        help="Report what every step would do; write nothing.",
    )
    p_port.add_argument("--json", action="store_true", default=False)

    parser.add_argument("--json", action="store_true", help="Output as JSON")
    return parser


def _build_composition_for_classroom(classroom_id: str):
    from axiom.extensions.builtins.classroom.composition_boot import (
        build_classroom_composition,
    )

    return build_classroom_composition(classroom_id)


def _build_default_composition():
    """Default runtime composition service (fallback when no classroom).

    Uses the user state dir so instructor / non-classroom principals can
    inspect their own memory without a classroom context.
    """
    from axiom.infra.paths import get_user_state_dir
    from axiom.memory.access import AccessGraphs
    from axiom.memory.attest import AuditLog
    from axiom.memory.composition import CompositionService
    from axiom.memory.keyfile import load_or_create_scope_key
    from axiom.memory.policy import PolicyCoord
    from axiom.memory.recall import RecallIndex
    from axiom.memory.stores import open_ledger, open_recall_store
    from axiom.memory.trust import TrustGraph

    base = get_user_state_dir() / "memory"
    kp = load_or_create_scope_key(base)

    reg = open_ledger("user", base)
    audit = AuditLog(base / "audit.jsonl", signing_keypair=kp)
    # Index writes into the recall corpus so recorded memory is retrievable —
    # the same recall.db build_default_serving_service() reads from. Without
    # this, records land in the ledger but recall() serves nothing.
    store = open_recall_store(base)
    store.connect()
    return CompositionService(
        artifact_registry=reg,
        audit_log=audit,
        signing_keypair=kp,
        policy_coord=PolicyCoord(global_policy={"write": "private"}),
        access_graphs=AccessGraphs(),
        trust_graph=TrustGraph(),
        recall_index=RecallIndex(store=store),
    )


def _cmd_show(args: argparse.Namespace) -> int:
    from axiom.memory.session_capture import resolve_principal_id
    from axiom.memory.session_summary import (
        build_session_memory_summary,
        list_fragments_by_principal,
    )

    try:
        principal = resolve_principal_id(args.principal)
    except ValueError as exc:
        print(f"{_brand_cli()} memory show: {exc}", file=sys.stderr)
        return 1

    if args.classroom_id:
        composition = _build_composition_for_classroom(args.classroom_id)
    else:
        composition = _build_default_composition()

    fragments = list_fragments_by_principal(
        composition, principal, limit=args.limit,
    )
    summary = build_session_memory_summary(
        composition, principal, max_fragments=args.limit,
    )

    from axiom.memory.references import listed_summary

    payload = {
        "principal": principal,
        "fragment_count": len(fragments),
        "summary": summary,
        "fragments": [
            {
                "id": f.id,
                "cognitive_type": f.cognitive_type.value,
                "timestamp": f.provenance.timestamp,
                "fact_kind": f.content.get("fact_kind", ""),
                "summary": listed_summary(f.content),
            }
            for f in fragments
        ],
    }

    if args.json:
        print(json.dumps(payload, indent=2))
        return 0

    print(_h1(f"Memory for {principal}"))
    print()
    if not fragments:
        print(
            _dim_italic(
                "No prior fragments. Once this principal starts chatting, "
                "session events will accumulate here."
            )
        )
        return 0

    n = len(fragments)
    plural = "fragment" if n == 1 else "fragments"
    print(f"{_bold(f'{n} {plural}')} — most recent first:")
    print()
    for f in fragments:
        when = f.provenance.timestamp[:19]
        kind = f.content.get("fact_kind") or "(untyped)"
        summary_line = listed_summary(f.content).strip()
        bullet = _c(_Colors.CYAN, "-") if _use_color() else "-"
        if summary_line:
            print(f"  {bullet} {_code_inline(when)} {_bold(kind)} — {summary_line}")
        else:
            print(f"  {bullet} {_code_inline(when)} {_bold(kind)} — {_dim_italic('(no summary)')}")
    print()
    if summary:
        print(_h2("Composed session-memory summary"))
        print(_dim_italic("This is what would be injected into the next turn's prompt."))
        print()
        for line in summary.splitlines():
            print(f"  {_c(_Colors.DIM, line) if _use_color() else line}")
    return 0


# ---------------------------------------------------------------------------
# Forget — redaction path (thin wrapper over the memory.forget skill)
# ---------------------------------------------------------------------------


def _cmd_capture_sweep(args: argparse.Namespace) -> int:
    """Thin ADR-056 wrapper: build the composition, invoke the sweep skill."""
    from axiom.memory.session_capture import resolve_principal_id

    from .skills.capture_sweep import capture_sweep

    try:
        principal = resolve_principal_id(args.principal)
    except ValueError as exc:
        print(f"{_brand_cli()} memory capture-sweep: {exc}", file=sys.stderr)
        return 1

    result = capture_sweep({
        "composition": _build_default_composition(),
        "principal": principal,
        "claude_projects": args.claude_projects,
        "codex_sessions": args.codex_sessions,
        "cursor_paths": args.cursor_paths,
        "lookback_days": args.lookback_days,
        "max_ledger_age_hours": args.max_ledger_age_hours,
        "salience_gate": not args.no_salience,
    }, None)

    if args.json:
        payload = result.value if result.value is not None else {}
        payload = dict(payload)
        payload["ok"] = result.ok
        payload["errors"] = result.errors
        print(json.dumps(payload, indent=2))
        return result.exit_code

    v = result.value or {}
    print(_h1("Memory capture sweep"))
    print(f"- Principal: {v.get('principal', '')}")
    print(f"- Sources scanned: {v.get('files_scanned', 0)}")
    print(f"- Fragments written: {v.get('written', 0)}")
    for tool, count in sorted((v.get("written_by_tool") or {}).items()):
        filtered = (v.get("filtered_by_tool") or {}).get(tool, 0)
        print(f"    {tool}: {count} written, {filtered} filtered as noise")
    age = v.get("ledger_age_hours")
    if age is None:
        print("- Ledger age: no captured turns")
    else:
        print(f"- Ledger age: {age:.1f}h (threshold {v.get('max_ledger_age_hours')}h)")
    for err in result.errors:
        print(f"{_brand_cli()} memory capture-sweep: {err}", file=sys.stderr)
    return result.exit_code


def _herald_alert(recipients: list[str]):
    """Send one watchdog alert through HERALD to each recipient; never raises."""

    def send_alert(text: str) -> None:
        try:
            from axiom.extensions.builtins.notifications.send import (
                NotificationPayload,
                Priority,
                send,
            )
            from axiom.extensions.builtins.notifications.skills.send import _ctx
            from axiom.governance import Classification
        except Exception:  # noqa: BLE001 - no HERALD: the printed line stands
            return
        for recipient in recipients:
            try:
                send(
                    _ctx(),
                    actor="axi-memory",
                    recipient=recipient,
                    payload=NotificationPayload(summary=text, body=text),
                    classification=Classification.INTERNAL,
                    priority=Priority(
                        "normal" if text.startswith("Memory capture recovered") else "high"
                    ),
                    intent="memory.capture_watch",
                    dedup_key=f"memory.capture_watch:{text}",
                )
            except Exception:  # noqa: BLE001
                continue

    return send_alert


def _cmd_capture_watch(args: argparse.Namespace) -> int:
    """Thin ADR-056 wrapper over the ``memory.capture-watch`` skill."""
    import shutil
    from pathlib import Path

    from axiom.infra.paths import get_user_state_dir

    from .skills.capture_watch import OK, STALE, capture_watch

    axi = args.axi or shutil.which(_brand_cli()) or str(Path(sys.executable).parent / "axi")
    state_file = args.state_file or (get_user_state_dir() / "memory" / "capture-watch.json")
    alerts: list[str] = []
    herald = _herald_alert(args.recipients or [])

    def alert(text: str) -> None:
        alerts.append(text)
        herald(text)

    result = capture_watch({"axi": axi, "state_path": state_file, "alert": alert}, None)
    v = result.value or {}
    if args.json:
        print(json.dumps({**v, "ok": result.ok}, indent=2))
    else:
        line = v.get("state", "UNKNOWN")
        if v.get("detail"):
            line += f": {v['detail']}"
        print(line)
        for text in alerts:
            print(f"ALERT: {text}")
    return {OK: 0, STALE: 1}.get(v.get("state", ""), 2)


def _cmd_hook(args: argparse.Namespace) -> int:
    """At-turn capture. ALWAYS returns 0 — see the skill docstring.

    A non-zero Stop hook is interpreted by the harness, so any failure
    here has to stay inside this function. Errors go to the capture log,
    never to the user's terminal.
    """
    payload: dict = {}
    try:
        if args.payload_file:
            with open(args.payload_file) as fh:
                payload = json.load(fh)
        else:
            raw = sys.stdin.read()
            payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        payload = {}
    finally:
        if args.payload_file and args.unlink_payload:
            try:
                os.unlink(args.payload_file)
            except OSError:
                pass

    result = None
    try:
        from axiom.memory.session_capture import resolve_principal_id

        from .skills.capture_hook import capture_hook

        result = capture_hook({
            "composition": _build_default_composition(),
            "principal": resolve_principal_id(args.principal),
            "payload": payload,
        }, None)
    except Exception as exc:
        _log_hook_failure(f"{type(exc).__name__}: {exc}")
        return 0

    for err in result.errors:
        _log_hook_failure(err)
    if args.json:
        print(json.dumps(result.value or {}, indent=2))
    return 0


def _log_hook_failure(message: str) -> None:
    """Append a hook failure to the capture log, swallowing any error.

    The hook is silent by design; without this line a broken hook would
    be invisible, which is the failure mode this whole effort exists to
    stop.
    """
    try:
        from datetime import UTC, datetime

        log = get_user_state_dir() / "logs" / "memory-capture.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(log, "a") as fh:
            fh.write(f"{stamp} HOOK-FAIL: {message}\n")
    except Exception:
        pass


def _cmd_hook_install(args: argparse.Namespace) -> int:
    from .hook_install import install_capture_hook

    try:
        result = install_capture_hook(
            settings_path=args.settings, axi_path=args.axi,
        )
    except ValueError as exc:
        print(f"{_brand_cli()} memory hook-install: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(_h1("At-turn capture installed"))
    print(f"- Settings: {result['settings_path']}")
    print(f"- Backup: {result['backup']}")
    print(f"- Events: {', '.join(result['events'])}")
    print(f"- Command: {result['axi']} memory hook")
    print(_dim_italic("Restart Claude Code for the hooks to take effect."))
    return 0


def _cmd_hook_uninstall(args: argparse.Namespace) -> int:
    from .hook_install import uninstall_capture_hook

    try:
        result = uninstall_capture_hook(settings_path=args.settings)
    except ValueError as exc:
        print(f"{_brand_cli()} memory hook-uninstall: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(_h1(f"Removed {result['removed']} capture hook entry(ies)"))
    print(f"- Settings: {result['settings_path']}")
    return 0


def _cmd_backfill_history(args: argparse.Namespace) -> int:
    """Thin ADR-056 wrapper: recover prompts that outlived the transcripts."""
    from axiom.memory.session_capture import (
        default_history_path,
        ingest_claude_code_history,
        resolve_principal_id,
    )

    try:
        principal = resolve_principal_id(args.principal)
    except ValueError as exc:
        print(f"{_brand_cli()} memory backfill-history: {exc}", file=sys.stderr)
        return 1

    path = args.path or str(default_history_path())
    if not os.path.exists(path):
        print(f"{_brand_cli()} memory backfill-history: no history file at {path}",
              file=sys.stderr)
        return 1

    report = ingest_claude_code_history(
        composition=_build_default_composition(),
        path=path,
        principal_id=principal,
        dry_run=args.dry_run,
        salience_gate=not args.no_salience,
        reset=args.reset,
    )

    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    print(_h1("Prompt-history backfill"))
    print(f"- Prompts scanned: {report['scanned']}")
    print(f"- Recovered: {report['written']}")
    print(f"- Already captured in full: {report.get('already_captured', 0)}")
    print(f"- Filtered as noise: {report.get('filtered', 0)}")
    print(f"- Already backfilled: {report['skipped']}")
    if args.dry_run:
        print(_dim_italic("Dry run — nothing written."))
    return 0


def _cmd_repair_hollow(args: argparse.Namespace) -> int:
    """Thin ADR-056 wrapper: build the composition, invoke the repair skill."""
    from axiom.memory.session_capture import resolve_principal_id

    from .skills.repair_hollow import repair_hollow

    try:
        principal = resolve_principal_id(args.principal)
    except ValueError as exc:
        print(f"{_brand_cli()} memory repair-hollow: {exc}", file=sys.stderr)
        return 1

    result = repair_hollow({
        "composition": _build_default_composition(),
        "principal": principal,
        "dry_run": args.dry_run,
        "include_partial": args.include_partial,
    }, None)

    if args.json:
        print(json.dumps(result.value or {"errors": result.errors}, indent=2))
        return result.exit_code

    v = result.value or {}
    if v.get("dry_run"):
        print(_h1(f"Would purge {v.get('would_purge', 0)} fragment(s)"))
        print(f"- Hollow: {v.get('would_purge_hollow', 0)}")
        print(f"- Partial (recapturable): {v.get('would_purge_partial', 0)}")
    else:
        print(_h1(f"Purged {v.get('purged', 0)} fragment(s)"))
        print(f"- Hollow: {v.get('purged_hollow', 0)}")
        print(f"- Partial (recapturable): {v.get('purged_partial', 0)}")
    if v.get("partial_unrecoverable"):
        print(f"- Partial kept (transcript gone): {v['partial_unrecoverable']}")
    print(f"- Fragments kept: {v.get('kept', 0)}")
    print(f"- Source uuids freed for re-capture: "
          f"{v.get('released_source_uuids', 0)}")
    for err in result.errors:
        print(f"{_brand_cli()} memory repair-hollow: {err}", file=sys.stderr)
    return result.exit_code


def _cmd_repair_import_account(args: argparse.Namespace) -> int:
    """Thin ADR-056 wrapper: build the composition, invoke the repair skill."""
    from axiom.memory.session_capture import resolve_principal_id

    from .skills.repair_import_account import repair_import_account

    try:
        principal = resolve_principal_id(args.principal)
    except ValueError as exc:
        print(f"{_brand_cli()} memory repair-import-account: {exc}", file=sys.stderr)
        return 1
    result = repair_import_account(
        {"composition": _build_default_composition(), "principal": principal, "dry_run": args.dry_run},
        None,
    )
    if args.json:
        print(json.dumps(result.value or {"errors": result.errors}, indent=2))
        return result.exit_code
    v = result.value or {}
    if v.get("dry_run"):
        print(_h1(f"Would re-home {v.get('would_retire', 0)} memory(ies)"))
        print(f"- Merges to reverse: {v.get('would_unmerge', 0)}")
    else:
        print(_h1(f"Re-homed {v.get('retired', 0)} memory(ies)"))
        print(f"- Merges reversed: {v.get('unmerged', 0)}")
    print(f"- Copies stamped 'local': {v.get('local_copies', 0)}")
    print(f"- Left live, no copy under your account: {v.get('no_owner_copy', 0)}")
    for err in result.errors:
        print(f"{_brand_cli()} memory repair-import-account: {err}", file=sys.stderr)
    return result.exit_code


def _cmd_migrate_legacy_ledger(args: argparse.Namespace) -> int:
    """Thin ADR-056 wrapper: build the composition, invoke the migration skill."""
    from axiom.infra.paths import get_user_state_dir

    from .skills.migrate_legacy_ledger import migrate_legacy_ledger

    source = args.source or str(get_user_state_dir() / "memory" / "artifacts.db")
    result = migrate_legacy_ledger(
        {"composition": _build_default_composition(), "source": source,
         "principal": args.principal, "dry_run": args.dry_run},
        None,
    )
    if args.json:
        print(json.dumps(result.value or {"errors": result.errors}, indent=2))
        return result.exit_code
    v = result.value or {}
    if v:
        if v.get("dry_run"):
            print(_h1(f"Would migrate {v.get('would_migrate', 0)} memory(ies)"))
        else:
            print(_h1(f"Migrated {v.get('migrated', 0)} memory(ies)"))
        print(f"- Live in the file: {v.get('source_live', 0)}")
        print(f"- Already in the live ledger: {v.get('already_present', 0)}")
        print(f"- Hollow conversation captures left behind: {v.get('skipped_hollow', 0)}")
        print(f"- Imports stamped 'local' left behind: {v.get('skipped_placeholder_import', 0)}")
        if v.get("skipped_other_principal"):
            print(f"- Other owners: {v['skipped_other_principal']}")
        if v.get("unreadable"):
            print(f"- Unreadable rows: {v['unreadable']}")
        if v.get("recall_index_failures"):
            print(f"- Not yet searchable (run memory reindex): {v['recall_index_failures']}")
    for err in result.errors:
        print(f"{_brand_cli()} memory migrate-legacy-ledger: {err}", file=sys.stderr)
    return result.exit_code


def _cmd_forget(args: argparse.Namespace) -> int:
    """Thin ADR-056 wrapper: build the composition, invoke the forget skill."""
    from .skills.forget import forget as forget_skill

    if args.classroom_id:
        composition = _build_composition_for_classroom(args.classroom_id)
    else:
        composition = _build_default_composition()

    params = {
        "composition": composition,
        "fragment_ids": args.fragment_ids,
        "principal": args.principal,
        "match": args.match,
        "all": args.forget_all,
        "reason": args.reason,
        "dry_run": args.dry_run,
        "requester": args.principal,
    }
    result = forget_skill(params, None)

    if args.json:
        payload = result.value if result.value is not None else {
            "errors": result.errors
        }
        print(json.dumps(payload, indent=2))
        return result.exit_code

    if result.value is None:
        for err in result.errors:
            print(f"{_brand_cli()} memory forget: {err}", file=sys.stderr)
        return result.exit_code

    v = result.value
    if v.get("dry_run"):
        ids = v.get("would_forget", [])
        print(_h1(f"Would forget {len(ids)} fragment(s)"))
        for fid in ids:
            print(f"  - {_code_inline(fid)}")
        if not ids:
            print(_dim_italic("Nothing matches."))
        return 0

    if v.get("note"):
        print(_dim_italic(v["note"]))
        return result.exit_code

    n = v.get("count", 0)
    plural = "fragment" if n == 1 else "fragments"
    print(f"{_bold(f'Forgot {n} {plural}')} (reason: {v.get('reason', 'forget')}).")
    denied = v.get("denied") or []
    not_found = v.get("not_found") or []
    if denied:
        print(_dim_italic(f"  {len(denied)} denied (no CONTROL): {', '.join(denied)}"))
    if not_found:
        print(_dim_italic(f"  {len(not_found)} not found: {', '.join(not_found)}"))
    return result.exit_code


# ---------------------------------------------------------------------------
# Export / import — portable bundles (thin wrappers over the skills)
# ---------------------------------------------------------------------------


def _cmd_export(args: argparse.Namespace) -> int:
    """Thin ADR-056 wrapper: build the composition, invoke memory.export."""
    from axiom.memory.session_capture import resolve_principal_id

    from .skills.export_bundle import export_bundle

    try:
        principal = resolve_principal_id(args.principal)
    except ValueError as exc:
        print(f"{_brand_cli()} memory export: {exc}", file=sys.stderr)
        return 1

    result = export_bundle({
        "composition": _build_default_composition(),
        "principal": principal,
        "out": args.out,
        "include_vault": args.include_vault,
        "sessions_dir": args.sessions_dir,
        "harness_stores": args.harness_stores,
        "store_excludes": args.store_excludes,
        "home": args.home,
        "skip_fragments": args.skip_fragments,
    }, None)

    if args.json and result.value is not None:
        print(json.dumps(result.value, indent=2))
        return result.exit_code
    if not result.ok:
        for err in result.errors:
            print(f"{_brand_cli()} memory export: {err}", file=sys.stderr)
        return result.exit_code

    v = result.value
    counts = v["counts"]
    print(_h1(f"Exported memory for {v['principal']}"))
    print()
    print(f"- Bundle: {_code_inline(v['bundle'])}")
    print(f"- Fragments: {counts['fragments']}")
    print(f"- Session checkpoints: {counts['sessions']}")
    print(f"- Audit entries: {counts['audit_entries']}")
    if counts["vault_excluded"]:
        print(_dim_italic(
            f"  {counts['vault_excluded']} vault fragment(s) excluded — "
            "vault never rides a bundle."
        ))
    return result.exit_code


def _cmd_import(args: argparse.Namespace) -> int:
    """Thin ADR-056 wrapper: build the composition, invoke memory.import."""
    from .skills.import_bundle import import_bundle

    result = import_bundle({
        "composition": _build_default_composition(),
        "bundle": args.bundle,
        "assume_principal": args.assume_principal,
        "dry_run": args.dry_run,
        "sessions_dir": args.sessions_dir,
        "home": args.home,
    }, None)

    if args.json and result.value is not None:
        print(json.dumps(result.value, indent=2))
        return result.exit_code
    if not result.ok:
        for err in result.errors:
            print(f"{_brand_cli()} memory import: {err}", file=sys.stderr)
        return result.exit_code

    v = result.value
    if v.get("dry_run"):
        print(_h1("Import dry run"))
        print()
        print(f"- Would import: {v['would_import']}")
        print(f"- Already present (skipped): {v['skipped_duplicate']}")
        print(f"- Conflicts: {len(v['conflicts'])}")
        print(f"- Session checkpoints: {v['sessions']}")
        return 0

    print(_h1(f"Imported memory as {v['assume_principal']}"))
    print()
    print(f"- From: {v['from_principal']}")
    print(f"- Imported: {v['imported']}")
    print(f"- Already present (skipped): {v['skipped_duplicate']}")
    print(f"- Session checkpoints restored: {v['sessions_imported']}")
    if v["conflicts"]:
        print(_dim_italic(
            f"  {len(v['conflicts'])} conflict(s) kept-existing: "
            f"{', '.join(v['conflicts'])}"
        ))
    return result.exit_code


# ---------------------------------------------------------------------------
# Absorb / conflicts / dedup — thin ADR-056 wrappers over the P2 skills
# ---------------------------------------------------------------------------


def _cmd_absorb(args: argparse.Namespace) -> int:
    """Thin ADR-056 wrapper: build the composition, invoke memory.absorb."""
    from axiom.memory.session_capture import resolve_principal_id

    from .skills.absorb import absorb

    try:
        principal = resolve_principal_id(args.principal)
    except ValueError as exc:
        print(f"{_brand_cli()} memory absorb: {exc}", file=sys.stderr)
        return 1

    result = absorb({
        "composition": _build_default_composition(),
        "harness": args.harness,
        "account": args.account,
        "principal": principal,
        "home": args.home,
        "roots": args.roots,
        "path": args.path,
        "no_dedup": args.no_dedup,
        "dry_run": args.dry_run,
    }, None)

    if args.json and result.value is not None:
        print(json.dumps(result.value, indent=2))
        return result.exit_code
    if not result.ok:
        for err in result.errors:
            print(f"{_brand_cli()} memory absorb: {err}", file=sys.stderr)
        return result.exit_code

    v = result.value
    title = "Absorb dry run" if v["dry_run"] else "Absorbed"
    print(_h1(f"{title} — {v['harness']} → {v['principal']}"))
    print()
    print(f"- Candidates scanned: {v['candidates']}")
    print(f"- Imported: {v['imported']}")
    print(f"- Already present (echo-suppressed): {v['skipped_echo']}")
    if v["collapsed_exact"]:
        print(f"- Collapsed exact duplicates: {v['collapsed_exact']}")
    if v["merged_near_dup"]:
        print(f"- Near-duplicates merged (reversible): {v['merged_near_dup']}")
    if v["conflicts_queued"]:
        print(f"- Conflicts queued (kept both): {v['conflicts_queued']}")
        print(_dim_italic(f"  review with: {_brand_cli()} memory conflicts list"))
    if v["skipped"]:
        print(_dim_italic(f"  {len(v['skipped'])} source(s) skipped:"))
        for s in v["skipped"]:
            print(_dim_italic(f"    - {s['source']}: {s['reason']}"))
    return result.exit_code


def _cmd_conflicts(args: argparse.Namespace) -> int:
    """Thin ADR-056 wrapper: invoke memory.conflicts_list (read-only)."""
    from .skills.conflicts_list import conflicts_list

    result = conflicts_list({
        "composition": _build_default_composition(),
        "principal": args.principal,
    }, None)

    if args.json and result.value is not None:
        print(json.dumps(result.value, indent=2))
        return result.exit_code
    if not result.ok:
        for err in result.errors:
            print(f"{_brand_cli()} memory conflicts: {err}", file=sys.stderr)
        return result.exit_code

    v = result.value
    n = v["count"]
    scope = f" for {v['principal']}" if v["principal"] else ""
    print(_h1(f"Memory conflicts{scope}: {n} open"))
    print()
    if not n:
        print(_dim_italic("Queue is empty — nothing awaiting review."))
        return 0
    for entry in v["conflicts"]:
        ids = ", ".join(entry.get("fragment_ids", []))
        when = (entry.get("detected_at") or "")[:19]
        print(f"  - {_code_inline(when)} {entry.get('reason', '')}: {ids}")
    print()
    print(_dim_italic(
        "Kept-both, never auto-merged. Adjudication verbs land in a "
        "later phase; the queue is read-only for now."
    ))
    return 0


def _cmd_dedup(args: argparse.Namespace) -> int:
    """Thin ADR-056 wrapper: invoke memory.dedup_recluster."""
    from axiom.memory.session_capture import resolve_principal_id

    from .skills.dedup_recluster import dedup_recluster

    try:
        principal = resolve_principal_id(args.principal)
    except ValueError as exc:
        print(f"{_brand_cli()} memory dedup: {exc}", file=sys.stderr)
        return 1

    result = dedup_recluster({
        "composition": _build_default_composition(),
        "principal": principal,
        "dry_run": args.dry_run,
    }, None)

    if args.json and result.value is not None:
        print(json.dumps(result.value, indent=2))
        return result.exit_code
    if not result.ok:
        for err in result.errors:
            print(f"{_brand_cli()} memory dedup: {err}", file=sys.stderr)
        return result.exit_code

    v = result.value
    title = "Recluster dry run" if v["dry_run"] else "Recluster"
    print(_h1(f"{title} — {v['principal']}"))
    print()
    print(f"- Fragments examined: {v['fragments']}")
    print(f"- Pairs matched: {v['examined_pairs']}")
    print(f"- Clusters folded: {v['clusters']}")
    print(f"- Merged (reversible): {v['merged']}")
    print(f"- Conflicts queued (kept both): {v['conflicts_queued']}")
    return 0


# ---------------------------------------------------------------------------
# Record — write path through axiom.memory.session_capture
# ---------------------------------------------------------------------------


def _cmd_record(args: argparse.Namespace) -> int:
    """Append a conversation turn through the cross-tool common path."""
    from axiom.memory.session_capture import record_session_turn, resolve_principal_id

    if args.json_stdin:
        try:
            event = json.load(sys.stdin)
        except json.JSONDecodeError as exc:
            print(
                f"{_brand_cli()} memory record: invalid JSON on stdin: {exc}",
                file=sys.stderr,
            )
            return 1
        explicit_principal = event.get("principal_id") or event.get("principal")
        tool = event.get("tool")
        if not tool:
            print(
                f"{_brand_cli()} memory record: stdin event missing tool",
                file=sys.stderr,
            )
            return 1
        try:
            principal_id = resolve_principal_id(explicit_principal)
        except ValueError as exc:
            print(f"{_brand_cli()} memory record: {exc}", file=sys.stderr)
            return 1
        kwargs = dict(
            principal_id=principal_id,
            tool=tool,
            user_input=event.get("user_input", ""),
            assistant_output=event.get("assistant_output", ""),
            model=event.get("model"),
            summary=event.get("summary"),
            scope=event.get("scope", "user"),
            event_time=event.get("event_time"),
            extra=event.get("extra"),
        )
        emit_json = bool(args.json) or True  # stdin path defaults to JSON output
    else:
        if not args.tool:
            print(
                f"{_brand_cli()} memory record: --tool is required (or use --json-stdin).",
                file=sys.stderr,
            )
            return 1
        try:
            principal_id = resolve_principal_id(args.principal_id)
        except ValueError as exc:
            print(f"{_brand_cli()} memory record: {exc}", file=sys.stderr)
            return 1
        kwargs = dict(
            principal_id=principal_id,
            tool=args.tool,
            user_input=args.user_input,
            assistant_output=args.assistant_output,
            model=args.model,
            summary=args.summary,
            scope=args.scope,
        )
        emit_json = bool(args.json)

    composition = _build_default_composition()
    frag = record_session_turn(composition=composition, **kwargs)

    payload = {
        "fragment_id": frag.id,
        "principal_id": kwargs["principal_id"],
        "tool": kwargs["tool"],
        "model": kwargs.get("model") or "",
        "event_time": frag.content.get("event_time", ""),
    }

    if emit_json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"recorded fragment {frag.id} "
            f"(principal={kwargs['principal_id']}, tool={kwargs['tool']})"
        )
    return 0


# ---------------------------------------------------------------------------
# Ingest — backstop for cross-tool capture (Claude Code transcripts today)
# ---------------------------------------------------------------------------


def _cmd_ingest(args: argparse.Namespace) -> int:
    """Fold a Claude Code session transcript into the ledger.

    Single-pass mode (default) ingests once and exits. ``--watch``
    flips into polling mode that keeps ingesting as the transcript
    grows.
    """
    import os as _os

    from axiom.memory.session_capture import (
        watch_ingest_claude_code_jsonl,
    )

    composition = _build_default_composition()

    from axiom.memory.session_capture import resolve_principal_id
    try:
        principal_id = resolve_principal_id(args.principal_id)
    except ValueError as exc:
        print(f"{_brand_cli()} memory ingest: {exc}", file=sys.stderr)
        return 1

    if args.watch:
        # In watch mode, a missing path is acceptable at start — the
        # transcript may show up later. Single-pass mode keeps the strict
        # check below.
        report = watch_ingest_claude_code_jsonl(
            composition=composition,
            path=args.path,
            principal_id=principal_id,
            interval_s=args.interval,
            max_iterations=args.max_iterations,
        )
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(f"# Memory ingest --watch — {args.path}")
            print()
            print(f"- Iterations: {report['iterations']}")
            print(f"- Total scanned (turn pairs): {report['total_scanned']}")
            print(f"- Total written: {report['total_written']}")
            print(f"- Total skipped: {report['total_skipped']}")
        return 0

    if not _os.path.exists(args.path):
        print(
            f"{_brand_cli()} memory ingest: file not found: {args.path}",
            file=sys.stderr,
        )
        return 1

    from axiom.memory.session_capture import ingest_session_log

    try:
        report = ingest_session_log(
            composition=composition,
            path=args.path,
            principal_id=principal_id,
            tool=args.tool,
            dry_run=args.dry_run,
            limit=args.limit,
        )
    except (NotImplementedError, ValueError) as exc:
        print(f"{_brand_cli()} memory ingest: {exc}", file=sys.stderr)
        return 1
    report["path"] = args.path
    report["principal_id"] = principal_id
    report["dry_run"] = args.dry_run
    report["tool"] = args.tool

    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    print(f"# Memory ingest — {args.path}")
    print()
    if args.dry_run:
        print("**Dry run** — no fragments written.")
        print()
    print(f"- Scanned (turn pairs): {report['scanned']}")
    print(f"- Written: {report['written']}")
    print(f"- Skipped (already ingested): {report['skipped']}")
    return 0


# ---------------------------------------------------------------------------
# Heartbeat — periodic write that proves the memory write path is alive
# ---------------------------------------------------------------------------


def _cmd_heartbeat(args: argparse.Namespace) -> int:
    from axiom.memory.session_capture import (
        record_heartbeat,
        resolve_principal_id,
    )

    try:
        principal_id = resolve_principal_id(args.principal_id)
    except ValueError as exc:
        print(f"{_brand_cli()} memory heartbeat: {exc}", file=sys.stderr)
        return 1

    composition = _build_default_composition()
    frag = record_heartbeat(
        composition=composition,
        principal_id=principal_id,
        source=args.source,
    )

    payload = {
        "fragment_id": frag.id,
        "principal_id": principal_id,
        "source": args.source,
        "event_time": frag.content.get("event_time", ""),
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"heartbeat recorded: fragment={frag.id} "
            f"(principal={principal_id}, source={args.source})"
        )
    return 0


def _cmd_heartbeat_install(args: argparse.Namespace) -> int:
    from axiom.extensions.builtins.memory.heartbeat_install import (
        install_heartbeat_plist,
    )

    try:
        result = install_heartbeat_plist(
            interval_seconds=args.interval,
            load=not args.no_load,
        )
    except ValueError as exc:
        print(f"{_brand_cli()} memory heartbeat-install: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"{_brand_cli()} memory heartbeat-install: wrote {result['plist_path']}")
        print(f"  axi binary: {result['axi_binary']}")
        print(f"  interval:   {result['interval_seconds']}s")
        print(f"  log dir:    {result['log_dir']}")
        if not args.no_load:
            print(f"  launchctl:  {result['load_message']}")
    return 0 if (args.no_load or result.get("loaded")) else 1


def _cmd_heartbeat_uninstall(args: argparse.Namespace) -> int:
    from axiom.extensions.builtins.memory.heartbeat_install import (
        uninstall_heartbeat_plist,
    )

    result = uninstall_heartbeat_plist(unload=not args.no_unload)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        if result.get("removed"):
            print(f"{_brand_cli()} memory heartbeat-uninstall: removed {result['plist_path']}")
        else:
            print(
                f"{_brand_cli()} memory heartbeat-uninstall: nothing to remove "
                f"({result['plist_path']})"
            )
        if not args.no_unload:
            print(f"  launchctl:  {result.get('unload_message', '')}")
    return 0


# ---------------------------------------------------------------------------
# Register-MCP — write user-scope axiom-memory registration
# ---------------------------------------------------------------------------


def _cmd_register_mcp(args: argparse.Namespace) -> int:
    """Register (or check) the axiom-memory MCP user-scope entry.

    Modes:
      default            register Claude Code only (back-compat)
      --tool <name>      register a single tool by name
      --all              walk every detected tool in TOOL_REGISTRARS
      --check            detection-only exit code; respects --tool / --all
    """
    from axiom.extensions.builtins.memory.register_mcp import (
        TOOL_REGISTRARS,
        is_axiom_memory_mcp_registered,
        register_all_detected,
        register_axiom_memory_mcp,
        resolve_memory_server,
    )

    # One interpreter for writing and for judging staleness: the registrar's
    # own resolution (pinned service venv when present, else sys.executable).
    expected = resolve_memory_server()[1]

    if not args.check:
        print(
            f"note: `{_brand_cli()} memory register-mcp` is superseded by `{_brand_cli()} mcp install`, "
            "which registers the full MCP surface (memory included) across all "
            "detected IDEs. This memory-only path still works.",
            file=sys.stderr,
        )

    # ---- --all path -----
    if args.all_tools:
        if args.check:
            statuses: dict[str, dict] = {}
            any_failed = False
            for name, reg in TOOL_REGISTRARS.items():
                if not reg.detect():
                    statuses[name] = {
                        "registered": None, "reason": "not_detected", "tool": name,
                    }
                    continue
                statuses[name] = reg.is_registered(expected_command=expected)
                if not statuses[name].get("registered"):
                    any_failed = True
            if args.json:
                print(json.dumps(statuses, indent=2))
            else:
                for name, s in statuses.items():
                    if s.get("registered") is None:
                        print(f"  [skip] {name}: not detected")
                    elif s.get("registered"):
                        flag = " (stale)" if s.get("stale") else ""
                        print(f"  [ok]   {name}{flag}: command={s.get('command', '')}")
                    else:
                        print(f"  [fail] {name}: {s.get('reason', 'missing')}")
                        print(f"         fix: {_brand_cli()} memory register-mcp --tool {name}")
            return 1 if any_failed else 0

        results = register_all_detected()
        if args.json:
            print(json.dumps(results, indent=2))
        else:
            for name, r in results.items():
                action = r.get("action")
                if action == "skipped":
                    print(f"  [skip] {name}: {r.get('reason', '')}")
                elif action == "stub":
                    print(f"  [stub] {name}: not implemented")
                elif action == "failed":
                    print(f"  [fail] {name}: {r.get('reason', '')}")
                else:
                    cmd = r.get("command", "")
                    print(f"  [{action}] {name}: command={cmd}")
        return 0

    # ---- --tool <name> path -----
    if args.tool is not None:
        reg = TOOL_REGISTRARS.get(args.tool)
        if reg is None:
            known = ", ".join(sorted(TOOL_REGISTRARS))
            print(
                f"{_brand_cli()} memory register-mcp: unknown tool '{args.tool}'. "
                f"Known: {known}",
                file=sys.stderr,
            )
            return 1

        if args.check:
            status = reg.is_registered(expected_command=expected)
            if args.json:
                print(json.dumps(status, indent=2))
            else:
                if not status.get("registered"):
                    print(
                        f"{_brand_cli()} memory register-mcp ({args.tool}): not registered "
                        f"({status.get('reason', 'unknown')})",
                        file=sys.stderr,
                    )
                    print(
                        f"  fix: {_brand_cli()} memory register-mcp --tool {args.tool}",
                        file=sys.stderr,
                    )
                elif status.get("stale"):
                    print(
                        f"{_brand_cli()} memory register-mcp ({args.tool}): registered "
                        f"with stale python path ({status.get('command')})",
                        file=sys.stderr,
                    )
                    print(
                        f"  fix: {_brand_cli()} memory register-mcp --tool {args.tool}",
                        file=sys.stderr,
                    )
                else:
                    print(
                        f"{_brand_cli()} memory register-mcp ({args.tool}): ok "
                        f"(command={status.get('command')})"
                    )
            registered_ok = status.get("registered") and not status.get("stale")
            return 0 if registered_ok else 1

        try:
            result = reg.register(python_path=expected)
        except NotImplementedError as exc:
            print(f"{_brand_cli()} memory register-mcp ({args.tool}): {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            action = result["action"]
            if action == "unchanged":
                print(
                    f"{_brand_cli()} memory register-mcp ({args.tool}): already registered "
                    f"({result['command']})"
                )
            else:
                print(
                    f"{_brand_cli()} memory register-mcp ({args.tool}): {action} entry in "
                    f"{result['config_path']} (command={result['command']})"
                )
        return 0

    # ---- default path: Claude Code only (back-compat) -----
    if args.check:
        status = is_axiom_memory_mcp_registered(expected_command=expected)
        if args.json:
            print(json.dumps(status, indent=2))
        else:
            if not status.get("registered"):
                print(
                    f"{_brand_cli()} memory register-mcp: not registered "
                    f"({status.get('reason', 'unknown')})",
                    file=sys.stderr,
                )
                print(f"  fix: {_brand_cli()} memory register-mcp", file=sys.stderr)
            elif status.get("stale"):
                print(
                    f"{_brand_cli()} memory register-mcp: registered with stale python "
                    f"path ({status.get('command')})",
                    file=sys.stderr,
                )
                print(f"  fix: {_brand_cli()} memory register-mcp", file=sys.stderr)
            else:
                print(
                    f"{_brand_cli()} memory register-mcp: ok "
                    f"(command={status.get('command')})"
                )
        registered_ok = status.get("registered") and not status.get("stale")
        return 0 if registered_ok else 1

    result = register_axiom_memory_mcp()
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        action = result["action"]
        if action == "unchanged":
            print(
                f"{_brand_cli()} memory register-mcp: already registered "
                f"({result['command']})"
            )
        else:
            print(
                f"{_brand_cli()} memory register-mcp: {action} entry in "
                f"{result['config_path']} (command={result['command']})"
            )
    return 0


# ---------------------------------------------------------------------------
# Migration helpers (ADR-035 §D7 — backfill accountable_human_id on v1)
# ---------------------------------------------------------------------------


def _looks_like_human_principal(principal_id: str) -> bool:
    """Heuristic: is this principal_id a human or an agent?

    Per CLAUDE.md the project convention is ``@name:context`` Matrix-style
    for humans. Agents use names like ``agent:axi`` or the AXI
    ALL-CAPS-HYPHEN convention. We treat anything beginning with
    ``agent:`` or matching the well-known agent ALL-CAPS pattern as an
    agent; everything else (including ``@name:context`` and email-like
    addresses) is treated as human-shaped.
    """
    if not principal_id:
        return False
    lowered = principal_id.lower()
    if lowered.startswith("agent:"):
        return False
    # Well-known platform agents from CLAUDE.md naming convention.
    KNOWN_AGENTS = {
        "axi", "scan", "tidy", "press", "triage", "curio", "chalke",
        "warden", "vega",
    }
    if lowered in KNOWN_AGENTS:
        return False
    return True


def _scope_matches(fragment_data: dict, scope_id: str) -> bool:
    """Return True iff this fragment data dict belongs to scope_id.

    Stage-3-era fragments carry scope under ``content.scope`` (preferred)
    or ``content.classroom_id`` (canary alias). See spec-memory §3 + the
    interaction-writer adapter.
    """
    content = fragment_data.get("content") or {}
    if content.get("scope") == scope_id:
        return True
    if content.get("classroom_id") == scope_id:
        return True
    return False


def backfill_accountable_human(
    composition: Any,
    *,
    scope_id: str,
    dry_run: bool = False,
    default_human: str | None = None,
) -> dict:
    """Walk v1 fragments in ``scope_id`` and migrate them to v2.

    Per ``working/memory-persistence-plan.md`` §5, migration tombstones
    the original and writes a *new* v2 fragment carrying the inferred
    accountable_human_id. The audit trail is preserved on disk: original
    fragment + tombstone + new fragment all coexist.

    Inference rules (ADR-035 §D7):

    - Human-shaped ``principal_id`` → use as ``accountable_human_id``.
      ``delegation_chain = ()`` (the human acted directly).
    - Agent-shaped ``principal_id`` and ``default_human`` provided →
      ``accountable_human_id = default_human``;
      ``delegation_chain = (default_human, principal_id)``.
    - Agent-shaped ``principal_id`` and no ``default_human`` →
      ambiguous; emit ``ProvenanceAmbiguous`` audit event; do NOT
      tombstone. Reviewer reruns with ``--default-human`` once decided.

    Returns a report dict with counts: ``scanned``, ``would_migrate``,
    ``written``, ``ambiguous``, ``skipped`` (already-v2 fragments).
    """

    report = {
        "scope": scope_id,
        "dry_run": dry_run,
        "scanned": 0,
        "would_migrate": 0,
        "written": 0,
        "ambiguous": 0,
        "skipped": 0,
    }

    artifacts = composition.artifact_registry.list(kind="fragment")

    for artifact in artifacts:
        data = artifact.data or {}
        if not _scope_matches(data, scope_id):
            continue
        report["scanned"] += 1

        version = int(data.get("schema_version", 1))
        prov = data.get("provenance") or {}
        existing_human = prov.get("accountable_human_id")

        # Already migrated — skip.
        if (
            version >= 2
            and existing_human
            and not str(existing_human).startswith("legacy:")
        ):
            report["skipped"] += 1
            continue

        principal = prov.get("principal_id", "")
        is_human = _looks_like_human_principal(principal)

        if is_human:
            new_human = principal
            new_chain: tuple[str, ...] = ()
        elif default_human is not None:
            new_human = default_human
            new_chain = (default_human, principal)
        else:
            # Ambiguous: agent-principal, no default_human.
            report["ambiguous"] += 1
            composition.audit_log.record(
                entry_type="ProvenanceAmbiguous",
                principal_id=principal,
                agent_id=principal,
                fragment_id=artifact.name,
                outcome="ambiguous_no_default_human",
                scope=scope_id,
            )
            continue

        report["would_migrate"] += 1

        if dry_run:
            continue

        # Build the v2 successor. Preserve every field; replace the
        # provenance + bump schema_version.
        v2_data = dict(data)
        v2_prov = dict(prov)
        v2_prov["accountable_human_id"] = new_human
        v2_prov["delegation_chain"] = list(new_chain)
        v2_data["provenance"] = v2_prov
        v2_data["schema_version"] = 2

        # New fragment id — the migrated fragment is a *new* event per
        # memory-persistence-plan §5 (immutable history; supersede,
        # don't overwrite). Stamp ``superseded_by`` on the audit
        # entry's content so reverse-lookup works.
        import uuid as _uuid

        new_id = _uuid.uuid4().hex
        v2_data["id"] = new_id
        # Carry forward the originating-id for audit traceability.
        v2_content = dict(v2_data.get("content") or {})
        v2_content["migrated_from"] = artifact.name
        v2_data["content"] = v2_content

        composition.artifact_registry.register(
            kind="fragment", name=new_id, data=v2_data,
        )

        # Tombstone the original.
        composition.artifact_registry.delete(
            artifact.id, reason="migrated_to_v2",
        )

        composition.audit_log.record(
            entry_type="ProvenanceMigrated",
            principal_id=principal,
            agent_id=principal,
            fragment_id=artifact.name,
            outcome="migrated_to_v2",
            scope=scope_id,
            new_fragment_id=new_id,
            accountable_human=new_human,
        )
        report["written"] += 1

    return report


def _cmd_migrate(args: argparse.Namespace) -> int:
    if not args.backfill_scope:
        print(
            f"{_brand_cli()} memory migrate: nothing to do. Pass "
            "--backfill-accountable-human <scope_id>.",
            file=sys.stderr,
        )
        return 1

    if args.classroom_id:
        composition = _build_composition_for_classroom(args.classroom_id)
    else:
        composition = _build_default_composition()

    report = backfill_accountable_human(
        composition=composition,
        scope_id=args.backfill_scope,
        dry_run=args.dry_run,
        default_human=args.default_human,
    )

    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    print(_h1(f"Memory migration — scope={report['scope']}"))
    print()
    if report["dry_run"]:
        print(_bold("Dry run") + " — no changes written.")
        print()
    print(f"- Scanned: {report['scanned']}")
    print(f"- Already-migrated (skipped): {report['skipped']}")
    print(f"- Would migrate: {report['would_migrate']}")
    print(f"- Written: {report['written']}")
    print(f"- Ambiguous (need --default-human): {report['ambiguous']}")
    if report["ambiguous"] and not args.default_human:
        print()
        print(
            "_Re-run with `--default-human <principal_id>` to backfill "
            "ambiguous fragments, or review the audit projection for "
            "ProvenanceAmbiguous events to assign per fragment._"
        )
    return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _cmd_reindex(args: argparse.Namespace) -> int:
    """Thin ADR-056 wrapper: invoke memory.reindex_recall (corpus backfill)."""
    from .skills.reindex_recall import reindex_recall

    params: dict = {
        "composition": _build_default_composition(),
        "all": args.all_principals,
    }
    if not args.all_principals:
        from axiom.memory.session_capture import resolve_principal_id

        try:
            params["principal"] = resolve_principal_id(args.principal)
        except ValueError as exc:
            print(f"{_brand_cli()} memory reindex: {exc}", file=sys.stderr)
            return 1

    result = reindex_recall(params, None)

    if args.json and result.value is not None:
        print(json.dumps(result.value, indent=2))
        return result.exit_code
    if not result.ok:
        for err in result.errors:
            print(f"{_brand_cli()} memory reindex: {err}", file=sys.stderr)
        return result.exit_code

    v = result.value
    print(_h1("Recall corpus reindex"))
    print()
    print(f"- Principals reindexed: {len(v['principals'])}")
    print(f"- Fragments projected: {v['reindexed']}")
    for principal, count in v["per_principal"].items():
        print(f"    {principal}: {count}")
    return 0


def _cmd_port(args: argparse.Namespace) -> int:
    """Thin ADR-056 wrapper: invoke memory.port (composed onboarding)."""
    from axiom.memory.session_capture import resolve_principal_id

    from .skills.port import port

    try:
        principal = resolve_principal_id(args.principal)
    except ValueError as exc:
        print(f"{_brand_cli()} memory port: {exc}", file=sys.stderr)
        return 1

    result = port({
        "composition": _build_default_composition(),
        "principal": principal,
        "account": args.account,
        "harnesses": args.harnesses,
        "home": args.home,
        "roots": args.roots,
        "bundle": args.bundle,
        "sessions_dir": args.sessions_dir,
        "refresh": args.refresh,
        "dry_run": args.dry_run,
    }, None)

    if args.json and result.value is not None:
        print(json.dumps(result.value, indent=2))
        return result.exit_code

    v = result.value
    if v is not None:
        title = "Port dry run" if v["dry_run"] else "Ported"
        print(_h1(f"{title} — {v['principal']}"))
        print()
        mcp = v["mcp"] or {}
        if "error" in mcp:
            print(f"- MCP registration: FAILED ({mcp['error']})")
        else:
            for tool, r in (mcp.get("results") or {}).items():
                print(f"- MCP {tool}: {r.get('action', '?')}")
        for harness, hv in v["harnesses"].items():
            if "errors" in hv:
                print(f"- Absorb {harness}: FAILED ({'; '.join(hv['errors'])})")
            else:
                print(
                    f"- Absorb {harness}: {hv['imported']} imported, "
                    f"{hv['skipped_echo']} already present"
                )
        if not v["harnesses"]:
            print(_dim_italic("  no harness stores detected; nothing absorbed"))
        if v["bundle"] is not None:
            bv = v["bundle"]
            if "errors" in bv:
                print(f"- Bundle import: FAILED ({'; '.join(bv['errors'])})")
            else:
                n = bv.get("imported", bv.get("would_import", 0))
                print(f"- Bundle import: {n} fragment(s)")
        if v["reindex"] is not None:
            rv = v["reindex"]
            if "errors" in rv:
                print(f"- Recall reindex: FAILED ({'; '.join(rv['errors'])})")
            elif rv.get("action") == "skipped-dry-run":
                print("- Recall reindex: skipped (dry run)")
            else:
                print(f"- Recall reindex: {len(rv.get('principals', []))} principal(s)")
    if not result.ok:
        for err in result.errors:
            print(f"{_brand_cli()} memory port: {err}", file=sys.stderr)
    return result.exit_code


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.action:
        parser.print_help()
        return 1

    if args.action == "show":
        return _cmd_show(args)
    if args.action == "record":
        return _cmd_record(args)
    if args.action == "forget":
        return _cmd_forget(args)
    if args.action == "capture-sweep":
        return _cmd_capture_sweep(args)
    if args.action == "capture-watch":
        return _cmd_capture_watch(args)
    if args.action == "repair-hollow":
        return _cmd_repair_hollow(args)
    if args.action == "repair-import-account":
        return _cmd_repair_import_account(args)
    if args.action == "migrate-legacy-ledger":
        return _cmd_migrate_legacy_ledger(args)
    if args.action == "backfill-history":
        return _cmd_backfill_history(args)
    if args.action == "hook":
        return _cmd_hook(args)
    if args.action == "hook-install":
        return _cmd_hook_install(args)
    if args.action == "hook-uninstall":
        return _cmd_hook_uninstall(args)
    if args.action == "export":
        return _cmd_export(args)
    if args.action == "import":
        return _cmd_import(args)
    if args.action == "absorb":
        return _cmd_absorb(args)
    if args.action == "conflicts":
        return _cmd_conflicts(args)
    if args.action == "dedup":
        return _cmd_dedup(args)
    if args.action == "ingest":
        return _cmd_ingest(args)
    if args.action == "register-mcp":
        return _cmd_register_mcp(args)
    if args.action == "heartbeat":
        return _cmd_heartbeat(args)
    if args.action == "heartbeat-install":
        return _cmd_heartbeat_install(args)
    if args.action == "heartbeat-uninstall":
        return _cmd_heartbeat_uninstall(args)
    if args.action == "migrate":
        return _cmd_migrate(args)
    if args.action == "reindex":
        return _cmd_reindex(args)
    if args.action == "port":
        return _cmd_port(args)

    print(f"Unknown action: {args.action}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
