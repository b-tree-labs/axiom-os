# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""EC Compliance Audit Log — Layer 2 of the two-layer logging system.

Layer 1 (System Log) is always active in all modes and uses standard Python
logging. This module implements Layer 2: structured, HMAC-chained audit records
that are only written in EC mode.

In standard mode all write_* calls are no-ops. No database connection is
opened. No files are created. Zero overhead for non-EC deployments.

In EC mode, records are written synchronously (blocking) to preserve ordering
and guarantee delivery before the LLM HTTP call completes.

Backend selection (AXIOM_AUDIT_BACKEND env var):
    "auto"    Try PostgreSQL; fall back to JSONL flat-file (default)
    "jsonl"   Always use JSONL flat-file
    "null"    No-op (forced by set_mode("standard"))

HMAC chain: every routing_events record includes an HMAC-SHA256 field that
chains from the previous record's HMAC. The first record uses the sentinel
prev_hmac = "GENESIS". verify_chain() detects any tampered or deleted record.

One chain per node (#2470): the previous signature is read from the file, under
the file's lock, when a record is written. A restarted process and several
units writing at once therefore continue one chain. The log lives in the
node's state directory (``AXIOM_AUDIT_LOG_DIR`` names another place), never in
a directory that follows the working directory. The key comes from
``AXIOM_AUDIT_HMAC_KEY`` or, without it, from the key file that
``<cli> setup audit-key`` writes.

Usage:
    from axiom.infra.audit_log import AuditLog

    audit = AuditLog.get()   # module-level singleton
    audit.set_mode("ec")     # called by Gateway._load_config

    audit.write_routing(session_id=..., ...)
    ok, broken_at = audit.verify_chain(table="routing_events")
"""

from __future__ import annotations

import hashlib
import hmac as hmac_lib
import json
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from axiom.infra.state import locked_append_jsonl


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

_log = logging.getLogger(__name__)

_GENESIS = "GENESIS"

KEY_VARIABLE = "AXIOM_AUDIT_HMAC_KEY"


def default_log_dir() -> Path:
    """Where the audit records live: ``AXIOM_AUDIT_LOG_DIR``, else ``<state>/audit``.

    The state directory is the same for every unit on a node. The old default
    hung off the repository root, which on an installed node is found from the
    working directory, so two units could keep two logs.
    """
    named = os.environ.get("AXIOM_AUDIT_LOG_DIR")
    if named:
        return Path(named).expanduser()
    from axiom.infra.paths import get_platform_state_dir

    return get_platform_state_dir() / "audit"


def key_file() -> Path:
    """The file ``<cli> setup audit-key`` writes: ``AXIOM_AUDIT_HMAC_KEY_FILE``, else the backed-up default."""
    named = os.environ.get("AXIOM_AUDIT_HMAC_KEY_FILE")
    return Path(named).expanduser() if named else Path.home() / ".config" / "axiom" / "audit-hmac-key.env"


def signing_key() -> str | None:
    """The chain's signing key: the environment first, then the key file. ``None`` when neither has one.

    A key file that anyone but its owner can read is not used, and the log says
    how to fix it: a signing key others can read signs nothing.
    """
    key = os.environ.get(KEY_VARIABLE)
    if key:
        return key
    path = key_file()
    try:
        if os.name != "nt" and path.stat().st_mode & 0o077:
            _log.warning(
                "%s can be read by other accounts, so the audit key in it is not used. "
                "Fix: chmod 600 %s",
                path, path,
            )
            return None
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        # A key file is also sourced into a shell, so the line is often ``export NAME=value``.
        name, _, value = line.strip().removeprefix("export ").partition("=")
        if name.strip() == KEY_VARIABLE and value.strip():
            return value.strip().strip("'\"")
    return None


class ECViolationError(Exception):
    """Raised by write_routing when an EC routing violation is detected.

    Callers handling export_controlled requests must catch this and block
    the request — the audit record is already written before the raise.
    """


# ---------------------------------------------------------------------------
# BackendInfo — returned by AuditLog.backend_info()
# ---------------------------------------------------------------------------

@dataclass
class BackendInfo:
    backend: str          # "null" | "jsonl" | "postgres"
    pending_promotion: int = 0
    log_size_bytes: int = 0


# ---------------------------------------------------------------------------
# Storage backends
# ---------------------------------------------------------------------------

class _NullBackend:
    """No-op backend used in standard mode."""

    def write(self, table: str, record: dict) -> None:
        pass

    def write_chained(self, table: str, record: dict, key: str) -> None:
        pass

    def read_ordered(self, table: str) -> list[dict]:
        return []

    def info(self) -> BackendInfo:
        return BackendInfo(backend="null")


class _JsonlBackend:
    """Locked JSONL flat-file backend — always available, no external deps."""

    def __init__(self, log_dir: Path) -> None:
        self._log_dir = Path(log_dir)
        self._log_dir.mkdir(parents=True, exist_ok=True)

    def _path(self, table: str) -> Path:
        return self._log_dir / f"{table}.jsonl"

    def write(self, table: str, record: dict) -> None:
        locked_append_jsonl(self._path(table), record)

    def write_chained(self, table: str, record: dict, key: str) -> None:
        """Append ``record`` signed over the record before it, read inside the file's lock."""

        def _signed(last: dict | None) -> dict:
            prev = (last or {}).get("hmac") or _GENESIS
            return {**record, "hmac": _compute_hmac(key, record, prev)}

        locked_append_jsonl(self._path(table), None, build=_signed)

    def read_ordered(self, table: str) -> list[dict]:
        """Records in write order.

        A line that is not a JSON object (a cut-short write, binary garbage) is
        skipped, never fatal, and never silent: one warning names the file and
        how many lines were lost. The records on either side stay readable.
        """
        from axiom.infra.state_integrity import read_state_bytes

        path = self._path(table)
        raw = read_state_bytes(path)
        if raw is None:
            return []
        records: list[dict] = []
        skipped = 0
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                skipped += 1
                continue
            if isinstance(rec, dict):
                records.append(rec)
            else:
                skipped += 1
        if skipped:
            logging.getLogger(__name__).warning(
                "%s: %d unreadable line(s) were skipped (a cut-short or damaged write); "
                "the other %d records are intact. The file was not modified.",
                path, skipped, len(records),
            )
        return records

    def info(self) -> BackendInfo:
        total = sum(
            p.stat().st_size for p in self._log_dir.glob("*.jsonl") if p.exists()
        )
        return BackendInfo(backend="jsonl", log_size_bytes=total)


# ---------------------------------------------------------------------------
# HMAC chain helpers
# ---------------------------------------------------------------------------

def _canonical(record: dict) -> str:
    """Deterministic JSON serialisation (sorted keys, no whitespace)."""
    return json.dumps(record, sort_keys=True, separators=(",", ":"))


def _compute_hmac(key: str, record_without_hmac: dict, prev_hmac: str) -> str:
    message = (_canonical(record_without_hmac) + prev_hmac).encode()
    return hmac_lib.new(key.encode(), message, hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# AuditLog — public interface
# ---------------------------------------------------------------------------

class AuditLog:
    """EC Compliance Audit Log singleton.

    All write_* methods are no-ops in standard mode. In EC mode they write
    synchronously to the active backend with HMAC chaining (routing_events only).
    """

    def __init__(
        self,
        log_dir: Path | None = None,
        hmac_key: str | None = None,
    ) -> None:
        self._log_dir = Path(log_dir) if log_dir else default_log_dir()
        self._hmac_key: str | None = hmac_key
        self._mode: str = "standard"
        self._backend: _NullBackend | _JsonlBackend = _NullBackend()

    # ------------------------------------------------------------------
    # Singleton
    # ------------------------------------------------------------------

    @classmethod
    def get(cls) -> AuditLog:
        global _instance
        if _instance is None:
            _instance = cls(hmac_key=signing_key())
        return _instance

    # ------------------------------------------------------------------
    # Mode / backend management
    # ------------------------------------------------------------------

    @property
    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        if mode not in ("standard", "ec"):
            raise ValueError(f"Unknown audit mode '{mode}'. Expected 'standard' or 'ec'.")
        if mode == "ec" and not self._hmac_key:
            raise ValueError(
                "EC audit log requires AXIOM_AUDIT_HMAC_KEY. "
                f"Set this environment variable or run '{_brand_cli()} setup audit-key'."
            )
        self._mode = mode
        if mode == "standard":
            self._backend = _NullBackend()
        else:
            self._backend = self._select_backend()

    def _select_backend(self) -> _NullBackend | _JsonlBackend:
        env = os.environ.get("AXIOM_AUDIT_BACKEND", "auto")
        if env == "jsonl":
            return _JsonlBackend(self._log_dir)
        if env == "auto":
            try:
                from axiom.infra.db import get_db_connection  # type: ignore[import]
                get_db_connection(timeout=2)
                # PostgreSQL available — would return PostgresBackend here (Phase 2)
                _log.info("audit_log: PostgreSQL available (Phase 2 backend pending — using jsonl)")
            except Exception:
                pass
        return _JsonlBackend(self._log_dir)

    def _force_jsonl_backend(self) -> None:
        """Test hook: force JSONL backend regardless of mode or env."""
        self._backend = _JsonlBackend(self._log_dir)

    # ------------------------------------------------------------------
    # Write methods
    # ------------------------------------------------------------------

    def write_classification(
        self,
        *,
        routing_event_id: str,
        prompt_hash: str,
        classifier: str,
        keyword_matched: bool,
        keyword_term: str | None,
        ollama_result: str | None,
        sensitivity: str,
        final_tier: str,
        is_ec: bool,
        basis: str = "examined",
        failure_reason: str | None = None,
    ) -> None:
        if self._mode == "standard":
            return
        record = {
            "event_id": str(uuid.uuid4()),
            "ts": _now(),
            "routing_event_id": routing_event_id,
            "prompt_hash": prompt_hash,
            "classifier": classifier,
            "keyword_matched": keyword_matched,
            "keyword_term": keyword_term,
            "ollama_result": ollama_result,
            "sensitivity": sensitivity,
            "final_tier": final_tier,
            "is_ec": is_ec,
            # Whether the tier is a JUDGEMENT or an ASSUMPTION. Without it a
            # reader cannot tell "examined and public" from "could not
            # examine", and those are different claims about the same row.
            "basis": basis,
            "failure_reason": failure_reason,
        }
        self._backend.write("classification_events", record)

    def write_classifier_failure(
        self,
        *,
        reason: str,
        detail: str,
        endpoint: str,
        model: str | None,
    ) -> None:
        """Record a typed SLM classifier failure (Improvement Item 1).

        Distinct from write_classification: this captures the *failure mode*
        (ollama_unreachable, model_not_loaded, timeout, unexpected_response,
        transport_error) so an operator can diagnose why the SLM stage
        produced no signal — instead of mis-reading silent fallbacks as
        benign uncertain results.
        """
        if self._mode == "standard":
            return
        record = {
            "event_id": str(uuid.uuid4()),
            "ts": _now(),
            "reason": reason,
            "detail": detail,
            "endpoint": endpoint,
            "model": model,
        }
        self._backend.write("classifier_failure_events", record)

    def write_routing(
        self,
        *,
        session_id: str,
        tier_requested: str,
        tier_assigned: str,
        provider_name: str,
        provider_tier: str,
        blocked: bool,
        block_reason: str | None,
        prompt_hash: str,
        response_hash: str | None,
        ec_violation: bool,
        is_ec: bool,
        principal: str | None = None,
    ) -> None:
        if self._mode == "standard":
            return
        record: dict[str, Any] = {
            "event_id": str(uuid.uuid4()),
            "ts": _now(),
            "session_id": session_id,
            "tier_requested": tier_requested,
            "tier_assigned": tier_assigned,
            "provider_name": provider_name,
            "provider_tier": provider_tier,
            "blocked": blocked,
            "block_reason": block_reason,
            "prompt_hash": prompt_hash,
            "response_hash": response_hash,
            "ec_violation": ec_violation,
            "is_ec": is_ec,
            # Who the request was for, or None when unattributable. Inside the
            # record rather than appended after, so the HMAC chain covers it —
            # an attribution that could be altered without breaking the chain
            # would be worse than none.
            "principal": principal,
        }
        # HMAC chain: signed over the last record on disk, inside the file's lock, so a
        # restart and a second writer continue one chain (#2470).
        if self._hmac_key:
            self._backend.write_chained("routing_events", record, self._hmac_key)
        else:
            self._backend.write("routing_events", record)

        # EC violation: write first (audit record preserved), then raise
        if ec_violation:
            raise ECViolationError(
                f"EC routing violation: session={session_id} provider={provider_name}"
            )

    def write_mode_change(
        self,
        *,
        session_id: str,
        change: str,
        previous: str,
        actor: str | None,
        source: str,
        basis: str = "",
    ) -> None:
        """Record a local-only mode change, a held turn, or the person's release of one.

        ``change`` is ``local_only_on``, ``local_only_off``, ``hold`` (a confident export-control
        verdict held a turn), ``send_anyway`` (the person sent a held turn to a cloud model as public)
        or ``answer_on_site`` (the person had it answered on the on-site model). ``source`` says what
        asked: ``command``, ``setting`` or ``classifier``. ``actor`` is who. ``basis`` is why the turn
        was held (``keyword``, ``model`` or ``unchecked``), on a hold and on its release; empty
        otherwise. Signed into its own chain.
        """
        if self._mode == "standard":
            return
        record = {
            "event_id": str(uuid.uuid4()),
            "ts": _now(),
            "session_id": session_id,
            "change": change,
            "previous": previous,
            "actor": actor,
            "source": source,
        }
        if basis:
            record["basis"] = basis
        if self._hmac_key:
            self._backend.write_chained("mode_events", record, self._hmac_key)
        else:
            self._backend.write("mode_events", record)

    def write_provenance(
        self,
        *,
        rule: str,
        tier_requested: str,
        tier_assigned: str,
        session_id: str,
        sources: list[dict],
    ) -> None:
        """Record which provenance rule decided a model call (ADR-304 §6).

        ``sources`` name each label source by kind and reference (an id or a hash), never by content or
        path. Signed into the ``provenance_events`` chain, which taint and its clearances share.
        """
        if self._mode == "standard":
            return
        record = {
            "event_id": str(uuid.uuid4()),
            "ts": _now(),
            "kind": "decision",
            "rule": rule,
            "tier_requested": tier_requested,
            "tier_assigned": tier_assigned,
            "session_id": session_id,
            "sources": [
                {"kind": str(s.get("kind", "")), "ref": str(s.get("ref", "")), "label": str(s.get("label", "")),
                 "by": str(s.get("by", ""))}
                for s in sources
            ],
        }
        self._write_provenance_chain(record)

    def write_taint(
        self,
        *,
        session_id: str,
        change: str,
        actor: str | None,
        reason: str,
        sources: list[dict],
    ) -> None:
        """Record a session's taint (``change="taint"``) or its clearance by a reviewer (``"clear"``)."""
        if self._mode == "standard":
            return
        record = {
            "event_id": str(uuid.uuid4()),
            "ts": _now(),
            "kind": "taint" if change == "taint" else "clear",
            "session_id": session_id,
            "change": change,
            "actor": actor,
            "reason": reason,
            "sources": [
                {"kind": str(s.get("kind", "")), "ref": str(s.get("ref", "")), "label": str(s.get("label", ""))}
                for s in sources
            ],
        }
        self._write_provenance_chain(record)

    def write_enclave_test(self, *, summary: dict) -> None:
        """Record one enclave test run (ADR-304 §7): aggregates only, never a path or a passage."""
        if self._mode == "standard":
            return
        record = {"event_id": str(uuid.uuid4()), "ts": _now(), "kind": "enclave_test", "summary": summary}
        self._write_provenance_chain(record)

    def _write_provenance_chain(self, record: dict) -> None:
        if self._hmac_key:
            self._backend.write_chained("provenance_events", record, self._hmac_key)
        else:
            self._backend.write("provenance_events", record)

    def write_vpn(
        self,
        *,
        routing_event_id: str,
        provider_name: str,
        vpn_reachable: bool,
        check_duration_ms: int,
    ) -> None:
        if self._mode == "standard":
            return
        record = {
            "event_id": str(uuid.uuid4()),
            "ts": _now(),
            "routing_event_id": routing_event_id,
            "provider_name": provider_name,
            "vpn_reachable": vpn_reachable,
            "check_duration_ms": check_duration_ms,
        }
        self._backend.write("vpn_events", record)

    def write_config_load(
        self,
        *,
        config_file: str,
        providers: list[dict],
        ec_providers_count: int,
    ) -> None:
        if self._mode == "standard":
            return
        record = {
            "event_id": str(uuid.uuid4()),
            "ts": _now(),
            "config_file": config_file,
            "providers_json": providers,
            "ec_providers_count": ec_providers_count,
        }
        self._backend.write("config_load_events", record)

    # ------------------------------------------------------------------
    # Chain verification
    # ------------------------------------------------------------------

    def verify_chain(
        self, *, table: str = "routing_events", since: datetime | None = None
    ) -> tuple[bool, int | None]:
        """Verify the HMAC chain for routing_events.

        Returns (True, None) if intact, or (False, index) of first broken link.
        index is 0-based position in the file.
        """
        if not self._hmac_key:
            return True, None

        records = self._backend.read_ordered(table)
        if not records:
            return True, None

        prev_hmac = _GENESIS
        for i, record in enumerate(records):
            stored_hmac = record.get("hmac", "")
            body = {k: v for k, v in record.items() if k != "hmac"}
            expected = _compute_hmac(self._hmac_key, body, prev_hmac)
            if stored_hmac != expected:
                _log.error(
                    "HMAC chain broken at record %d in %s — possible tampering detected.",
                    i, table,
                )
                return False, i
            prev_hmac = stored_hmac

        return True, None

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------

    def backend_info(self) -> BackendInfo:
        return self._backend.info()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now() -> str:
    return datetime.now(UTC).isoformat()


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_instance: AuditLog | None = None
