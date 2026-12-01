# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""What the video extension keeps on disk, under ``<state>/video/``, and nothing else.

* ``claims/<name>.claim``: who holds a source (``axiom.infra.pending_claim``). Two
  copies of the capture service never both hold one (VID-007).
* ``started/<name>``: a source is to be captured. ``instrument video start`` sets it and
  ``instrument video stop`` clears it, so a copy brought up during a switch knows what to
  take over, and a copy waiting for a claim knows when to give up.
* ``verify/<name>.json``: the last verify, which decides whether a source is
  active (VID-003).
* ``live/<name>.json``: the holder's session and counters, which ``status`` reads
  from another process; ``standby/<name>.<copy>.json``: a copy waiting its turn.
* ``logs/<name>.log``: what a capture process printed, already scrubbed.
* ``reload/<name>``: ``connector reload`` asking the holder to apply the source's
  trigger attachments; the holder answers in its live snapshot.
* ``episodes/<name>.json``: the episodes a trigger has open on the source, so the
  next holder can close what a crashed one left open.
* ``journal/<name>/``: the event ledger, the source's DAQ journal (``segments/``,
  ``cursors/``, ``writer.lock``; ``ledger.py``). It outlives ``revoke``.
* ``events.jsonl``: the ledger of releases before the journal, read and never written.

No credential is ever written here; the tests read every file to prove it. The files
are every kind's (``instrument/shared/state``, ADR-275 D8), bound here to ``video``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from axiom.extensions.builtins.instrument.shared.state import InstrumentState, VerifyRecord

#: A claim not touched for this long is stale even if its owner is alive (wedged).
CLAIM_STALE_S = 30.0

_STATE = InstrumentState("video")

video_dir = _STATE.root
claim_item = _STATE.claim_item
claim_path = _STATE.claim_path


def claim_holder(name: str, state_dir: Path) -> dict[str, Any] | None:
    """``{pid, started_at, token, alive}`` for whoever holds the claim, or ``None``."""
    return _STATE.claim_holder(name, state_dir, stale_after_s=CLAIM_STALE_S)


def release_claim(name: str, state_dir: Path) -> bool:
    """Remove a claim whose owner has gone. A live owner's claim is left alone."""
    return _STATE.release_claim(name, state_dir, stale_after_s=CLAIM_STALE_S)


started_marker = _STATE.started_marker
mark_started = _STATE.mark_started
clear_started = _STATE.clear_started
is_started = _STATE.is_started
started_names = _STATE.started_names
started_sources = _STATE.started_names
verify_record_path = _STATE.verify_record_path
write_verify_record = _STATE.write_verify_record
read_verify_record = _STATE.read_verify_record
clear_verify_record = _STATE.clear_verify_record
live_path = _STATE.live_path
write_live = _STATE.write_live
read_live = _STATE.read_live
clear_live = _STATE.clear_live
write_standby = _STATE.write_standby
clear_standby = _STATE.clear_standby
read_standby = _STATE.read_standby
reload_request_path = _STATE.reload_request_path
request_reload = _STATE.request_reload
read_reload_request = _STATE.read_reload_request
clear_reload_request = _STATE.clear_reload_request
episodes_path = _STATE.episodes_path
read_open_episodes = _STATE.read_open_episodes
write_open_episodes = _STATE.write_open_episodes
log_path = _STATE.log_path
clear_log = _STATE.clear_log


__all__ = [
    "CLAIM_STALE_S",
    "VerifyRecord",
    "claim_holder",
    "claim_item",
    "claim_path",
    "episodes_path",
    "clear_live",
    "clear_log",
    "clear_reload_request",
    "clear_standby",
    "clear_started",
    "clear_verify_record",
    "is_started",
    "live_path",
    "log_path",
    "mark_started",
    "read_live",
    "read_open_episodes",
    "read_reload_request",
    "read_standby",
    "read_verify_record",
    "release_claim",
    "reload_request_path",
    "request_reload",
    "started_marker",
    "started_names",
    "started_sources",
    "verify_record_path",
    "video_dir",
    "write_live",
    "write_open_episodes",
    "write_standby",
    "write_verify_record",
]
