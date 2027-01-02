# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A readings instrument is a connector of kind ``readings`` (ADR-275 D2, RDG-001, spec-readings §Connector).

One file per instrument, in the directory every connector lives in and in the shape the
platform's loader reads::

    # <state>/plinth/connectors/console-1.toml
    [connector]
    name = "console-1"
    kind = "readings"

    [connector.params]
    channel_map = "/srv/site/channel-maps/console-v1.toml"   # what each channel is
    sensitivity = "internal"                                 # the class of every record
    max_journal_mb = 1024                                    # the journal's size bound

    [connector.params.source]                                # what the source kind reads
    kind = "tcp_struct"
    host = "console.example.org"
    port = 5556
    format = "<d11f"
    fields = ["ts", "a", "b", ...]
    time = "ts"

``[[connector.params.triggers]]`` tables attach triggers (``runner.py``), and ``connector
reload`` applies a change (``reload.py``).

The lifecycle is ADR-238 D5's: :func:`detect` (delegated to the kind), :func:`connect`
(write the file), :func:`verify` (read the sensor for a few seconds; the instrument is
not active until it passes), :func:`health` and the ``status`` view, and :func:`revoke`.
"""

from __future__ import annotations

import os
import re
import statistics
import time
import tomllib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from axiom.extensions.builtins.instrument.shared.state import checked_name

from . import state as _state
from .channels import check_coverage, read_channel_map
from .naming import command as _command
from .sources import (
    InvalidSourceConfig,
    ReadingsSourceError,
    StallTimeout,
    UnknownSourceKind,
    source_kind,
)
from .state import VerifyRecord

if TYPE_CHECKING:
    from axiom.extensions.builtins.connector.detect import DetectResult

    from .sources import ReadingsSource

#: The connector kind every readings instrument is declared as.
KIND = "readings"
DEFAULT_SENSITIVITY = "internal"
DEFAULT_MAX_JOURNAL_MB = 1024
MAX_JOURNAL_MB = 1024 * 1024
#: How long a verify reads the sensor once its first record has arrived.
VERIFY_S = 3.0
#: How long a verify waits for the first record, for a kind that does not say.
FIRST_RECORD_S = 10.0

#: ADR-220 §3 health, as ``connector`` reports it for every connector.
HEALTH = ("ready", "degraded", "failed", "unmounted")

_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def _state_dir(state_dir: Path | None) -> Path:
    if state_dir is not None:
        return Path(state_dir)
    from axiom.infra.paths import get_user_state_dir

    return get_user_state_dir()


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def add_hint(name: str) -> str:
    """The command that declares ``name``, as a fix writes it."""
    return (
        f"`{_command()} add {name} --kind tcp_struct --host <host> --port <port> "
        "--format <struct format> --fields <a,b,c> --time <field> --channel-map <file>`"
    )


class ConnectorNotFound(LookupError):
    """No connector file by that name."""


class NotAReadingsConnector(ValueError):
    """A connector by that name exists, of another kind."""


@dataclass(frozen=True)
class ReadingsConnector:
    """One declared readings instrument."""

    name: str
    source: Mapping[str, Any]
    channel_map: str = ""
    credential_ref: str | None = None
    sensitivity: str = DEFAULT_SENSITIVITY
    max_journal_mb: int = DEFAULT_MAX_JOURNAL_MB
    triggers: tuple[Mapping[str, Any], ...] = field(default_factory=tuple)

    @property
    def source_kind(self) -> str:
        return str(self.source.get("kind") or "")

    def source_params(self) -> dict[str, Any]:
        """``[params.source]`` without its ``kind``: what the kind's factory is given."""
        return {k: v for k, v in self.source.items() if k != "kind"}

    def as_toml(self) -> str:
        import tomlkit

        doc = tomlkit.document()
        doc.add(
            tomlkit.comment(
                "A readings instrument (ADR-275). What each channel is, is in its channel map."
            )
        )
        connector = tomlkit.table()
        connector["name"] = self.name
        connector["kind"] = KIND
        if self.credential_ref:
            connector["credential_ref"] = self.credential_ref
        params = tomlkit.table()
        params["channel_map"] = self.channel_map
        params["sensitivity"] = self.sensitivity
        params["max_journal_mb"] = self.max_journal_mb
        source = tomlkit.table()
        source["kind"] = self.source_kind
        for key, value in self.source_params().items():
            source[key] = value
        params["source"] = source
        if self.triggers:
            triggers = tomlkit.aot()
            for trigger in self.triggers:
                table = tomlkit.table()
                for key, value in trigger.items():
                    table[key] = value
                triggers.append(table)
            params["triggers"] = triggers
        connector["params"] = params
        doc["connector"] = connector
        return tomlkit.dumps(doc)

    @classmethod
    def from_toml(cls, text: str) -> ReadingsConnector:
        connector = tomllib.loads(text).get("connector") or {}
        kind = connector.get("kind")
        if kind != KIND:
            raise NotAReadingsConnector(
                f"connector {connector.get('name')!r} is of kind {kind!r}, not {KIND}"
            )
        params = connector.get("params") or {}
        return cls(
            name=str(connector.get("name") or ""),
            source=dict(params.get("source") or {}),
            channel_map=str(params.get("channel_map") or ""),
            credential_ref=connector.get("credential_ref") or None,
            sensitivity=params.get("sensitivity", DEFAULT_SENSITIVITY),
            max_journal_mb=params.get("max_journal_mb", DEFAULT_MAX_JOURNAL_MB),
            triggers=tuple(dict(t) for t in params.get("triggers") or ()),
        )


def connector_path(name: str, *, state_dir: Path | None = None) -> Path:
    from axiom.extensions.builtins.data_platform.agents.plinth.connectors import connectors_dir

    # The name comes from outside (a command line, an agent), so it is checked before it
    # is a path: `../x` never names a file outside the connectors directory.
    return connectors_dir(state_dir=_state_dir(state_dir)) / f"{checked_name(name)}.toml"


def validate(connector: ReadingsConnector) -> None:
    """Raise if the declaration could never work: name, channel map, sensitivity, size, source
    kind, the kind's params, and the channels against the map. Contacts nothing."""
    from axiom.extensions.builtins.data_platform.daq.envelope import SENSITIVITY_CLASSES

    name = connector.name
    if not isinstance(name, str) or not _NAME.match(name):
        raise InvalidSourceConfig(
            "an instrument's name is 1 to 64 lowercase letters, digits, - and _, starting with a "
            f"letter or digit; got {name!r}",
            fix="choose a name like meter-1",
        )
    path = connector.channel_map
    if not isinstance(path, str) or not path.strip():
        raise InvalidSourceConfig(
            "channel_map is not set: an instrument's channels are declared in the site's channel map",
            fix="set channel_map = <the absolute path of the site's channel map> under [connector.params]",
        )
    if not Path(path).is_absolute():
        raise InvalidSourceConfig(
            f"channel_map {path!r} is not an absolute path, so capture would read another file "
            "from another directory",
            fix=f"set channel_map to an absolute path, e.g. {Path(path).resolve()}",
        )
    cmap = read_channel_map(path)
    if connector.sensitivity not in SENSITIVITY_CLASSES:
        raise InvalidSourceConfig(
            f"sensitivity {connector.sensitivity!r} is not a class ({', '.join(SENSITIVITY_CLASSES)})",
            fix=f'set sensitivity = "{DEFAULT_SENSITIVITY}", or the class the site gives these readings',
        )
    size = connector.max_journal_mb
    if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= MAX_JOURNAL_MB:
        raise InvalidSourceConfig(
            f"max_journal_mb is a whole number of megabytes from 1 to {MAX_JOURNAL_MB}, got {size!r}",
            fix=f"set max_journal_mb = {DEFAULT_MAX_JOURNAL_MB}",
        )
    if not isinstance(connector.source, Mapping) or not connector.source_kind:
        raise InvalidSourceConfig(
            "the instrument names no reader: [connector.params.source] has no kind",
            fix='set kind under [connector.params.source], e.g. kind = "tcp_struct"',
        )
    kind = source_kind(connector.source_kind)  # UnknownSourceKind names the known ones
    built = kind.validate(connector.source_params())
    check_coverage(built.channels, cmap)
    if connector.credential_ref:
        from axiom.extensions.builtins.secrets import SecretRef

        try:
            SecretRef.parse(connector.credential_ref)
        except ValueError:
            raise InvalidSourceConfig(
                f"credential_ref {connector.credential_ref!r} is not a secret reference",
                fix="use the reference `vault set` gave, e.g. foreign://readings-meter-1",
            ) from None


def save(
    connector: ReadingsConnector, *, state_dir: Path | None = None, overwrite: bool = False
) -> Path:
    validate(connector)
    path = connector_path(connector.name, state_dir=state_dir)
    if path.exists() and not overwrite:
        raise FileExistsError(f"a connector named {connector.name!r} is already declared at {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(connector.as_toml(), encoding="utf-8")
    os.replace(tmp, path)
    return path


def load(name: str, *, state_dir: Path | None = None) -> ReadingsConnector:
    path = connector_path(name, state_dir=state_dir)
    if not path.exists():
        raise ConnectorNotFound(
            f"no readings instrument named {name!r} is declared (looked in {path.parent})"
        )
    try:
        connector = ReadingsConnector.from_toml(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise InvalidSourceConfig(
            f"{path} is not valid TOML: {exc}", fix=f"fix or remove {path}"
        ) from None
    if connector.name != path.stem:
        # Every path of an instrument is built from its name; the file's own name is the
        # one that was checked, so the name inside must be the same one.
        raise InvalidSourceConfig(
            f"{path} declares an instrument named {connector.name!r}, not {path.stem!r}",
            fix=f'set name = "{path.stem}" in {path}, or rename the file after the instrument',
        )
    return connector


def list_connectors(*, state_dir: Path | None = None) -> list[ReadingsConnector]:
    """Every declared readings instrument, by name. A file that does not parse, or is not
    named for the instrument it declares, is skipped."""
    folder = connector_path("x", state_dir=state_dir).parent
    if not folder.exists():
        return []
    out = []
    for path in sorted(folder.glob("*.toml")):
        try:
            connector = ReadingsConnector.from_toml(path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError, NotAReadingsConnector, TypeError, ValueError):
            continue
        if connector.name == path.stem:  # as load() requires
            out.append(connector)
    return sorted(out, key=lambda c: c.name)


def delete(name: str, *, state_dir: Path | None = None) -> bool:
    try:
        connector_path(name, state_dir=state_dir).unlink()
        return True
    except FileNotFoundError:
        return False


def resolve_credential(ref: str | None) -> Any:
    """The vault secret behind ``ref`` (``None`` for none). Raises ``ReadingsSourceError`` with the fix."""
    if not ref:
        return None
    from axiom.extensions.builtins.secrets import SecretRef, resolve

    from .naming import cli_name

    fix = (
        f"store the login with `{cli_name()} vault set <credential name>` and set "
        'credential_ref = "foreign://<credential name>", or correct the reference'
    )
    try:
        parsed = SecretRef.parse(ref)
    except ValueError:
        raise ReadingsSourceError(
            f"credential_ref {ref!r} is not a secret reference",
            code="credential-unresolved",
            fix=fix,
        ) from None
    try:
        return resolve(parsed)
    except Exception as exc:  # noqa: BLE001 - every store fails its own way; the fix is the same
        raise ReadingsSourceError(
            f"credential_ref {ref!r} did not resolve ({type(exc).__name__})",
            code="credential-unresolved",
            fix=fix,
        ) from None


def build_source(connector: ReadingsConnector) -> ReadingsSource:
    """Resolve the credential and build the source its kind describes."""
    kind = source_kind(connector.source_kind)
    return kind.build(connector.source_params(), resolve_credential(connector.credential_ref))


# ---- lifecycle (ADR-238 D5) -------------------------------------------------------


def connect(connector: ReadingsConnector, *, state_dir: Path | None = None) -> Path:
    """Declare an instrument: write its file. An existing name is refused, never replaced."""
    return save(connector, state_dir=state_dir, overwrite=False)


def detect(name: str, *, state_dir: Path | None = None) -> DetectResult:
    return build_source(load(name, state_dir=state_dir)).detect()


def measure(connector: ReadingsConnector, *, seconds: float | None = None) -> dict[str, Any]:
    """Read the sensor for ``seconds`` after its first record: what ``verify`` reports.

    Raises ``ReadingsSourceError`` (or ``InvalidSourceConfig``) with the fix.
    """
    seconds = VERIFY_S if seconds is None else seconds
    cmap = read_channel_map(connector.channel_map)
    source = build_source(connector)
    check_coverage(source.channels, cmap)
    first_wait = float(getattr(source, "connect_timeout_s", FIRST_RECORD_S))
    opened = time.monotonic()
    session = source.open()
    arrivals: list[float] = []
    offsets: list[float] = []
    first_ms: float | None = None
    try:
        deadline = opened + first_wait
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                instant = session.read(left)
            except StallTimeout:
                break
            if instant is None:
                break
            now = time.monotonic()
            arrivals.append(now)
            offsets.append(time.time() - instant.ts)
            if first_ms is None:
                first_ms = (now - opened) * 1000.0
                deadline = now + seconds
    finally:
        session.close()
    address = source.redacted()
    where = f"{address.get('host')}:{address.get('port')}" if "host" in address else source.kind
    if not arrivals:
        raise ReadingsSourceError(
            f"{where} accepted the connection and sent no whole record in {first_wait:g} s",
            code="no-record",
            fix=f"check that the sensor is sending; `{_command()} diagnose {connector.name}` "
            "names the first thing that is wrong",
        )
    span = arrivals[-1] - arrivals[0]
    rate = round((len(arrivals) - 1) / span, 3) if len(arrivals) > 1 and span > 0 else None
    return {
        "records": len(arrivals),
        "rate_hz": rate,
        "channels": {name: cmap.units[name] for name in source.channels},
        "schema_ref": cmap.schema_ref,
        "clock_offset_s": round(statistics.median(offsets), 3),
        "latency_ms": round(first_ms or 0.0, 1),
    }


def verify(name: str, *, state_dir: Path | None = None) -> VerifyRecord:
    """Read the sensor for a few seconds and record the result, pass or fail."""
    sd = _state_dir(state_dir)
    at = utc_now_iso()
    try:
        connector = load(name, state_dir=sd)
    except (ConnectorNotFound, NotAReadingsConnector, InvalidSourceConfig) as exc:
        return VerifyRecord(
            ok=False,
            at=at,
            error=str(exc),
            code="not-declared",
            fix=f"declare it with {add_hint(name)}",
        )
    try:
        record = VerifyRecord(ok=True, at=at, report=measure(connector))
    except ReadingsSourceError as exc:
        record = VerifyRecord(ok=False, at=at, error=str(exc), code=exc.code, fix=exc.fix)
    except UnknownSourceKind as exc:
        record = VerifyRecord(
            ok=False,
            at=at,
            error=str(exc),
            code="invalid-config",
            fix="set a registered kind under [connector.params.source]",
        )
    _state.write_verify_record(name, record, sd)
    return record


def is_active(name: str, *, state_dir: Path | None = None) -> bool:
    record = _state.read_verify_record(name, _state_dir(state_dir))
    return bool(record and record.ok)


def health(name: str, *, state_dir: Path | None = None) -> tuple[str, str]:
    """``(health, reason)`` from the declaration and the last verify alone (status adds the session)."""
    sd = _state_dir(state_dir)
    if not connector_path(name, state_dir=sd).exists():
        return "unmounted", "not declared"
    record = _state.read_verify_record(name, sd)
    if record is None:
        return "unmounted", f"not verified yet: run `{_command()} verify {name}`"
    if not record.ok:
        return "failed", f"{record.error}. Fix: {record.fix}" if record.fix else str(record.error)
    report = record.report or {}
    rate = f" at {report['rate_hz']:g} Hz" if report.get("rate_hz") else ""
    return "ready", f"verified {record.at}: {report.get('records')} records{rate}"


def revoke(
    name: str, *, state_dir: Path | None = None, wait_s: float | None = None
) -> dict[str, Any]:
    """Stop capture, release the claim, remove the file and its records; keep both journals.

    An episode a crashed capture left open is closed first (``runner.REASON_REVOKED``).
    """
    from .control import DRAIN_S, stop
    from .runner import REASON_REVOKED, close_open_episodes

    sd = _state_dir(state_dir)
    declared = connector_path(name, state_dir=sd).exists()
    stopped = stop(name, state_dir=sd, wait_s=DRAIN_S if wait_s is None else wait_s)
    released = _state.release_claim(name, sd)
    removed = delete(name, state_dir=sd)
    _state.clear_verify_record(name, sd)
    _state.clear_live(name, sd)
    _state.clear_log(name, sd)
    close_open_episodes(name, sd, reason=REASON_REVOKED)
    _state.clear_reload_request(name, sd)
    return {
        "name": name,
        "revoked": declared and removed,
        "was_running": stopped["was_running"],
        "claim_released": released or stopped["stopped"],
    }


__all__ = [
    "ConnectorNotFound",
    "DEFAULT_MAX_JOURNAL_MB",
    "DEFAULT_SENSITIVITY",
    "HEALTH",
    "KIND",
    "MAX_JOURNAL_MB",
    "NotAReadingsConnector",
    "ReadingsConnector",
    "VERIFY_S",
    "add_hint",
    "build_source",
    "connect",
    "connector_path",
    "delete",
    "detect",
    "health",
    "is_active",
    "list_connectors",
    "load",
    "measure",
    "resolve_credential",
    "revoke",
    "save",
    "validate",
    "verify",
]
