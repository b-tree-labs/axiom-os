# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The node-local enclave config: whether this node is an enclave, and which directories are (ADR-304 §5).

The file is ``enclave.toml`` in the node's state directory, or the file ``AXIOM_ENCLAVE_CONFIG`` names.
It lives on the node only and is never committed: the paths can themselves be sensitive. The repository
holds the schema and an example with fake paths (``src/axiom/llm/enclave.example.toml``)::

    [node]
    enclave = false          # true: the whole node is an enclave (ADR-304 rule 1)

    [[paths]]
    path = "/srv/example-enclave/project-a"   # everything under it is an enclave
    note = "example only"                      # free text; never printed

    [[urls]]
    prefix = "https://enclave.example.org/project-a/"   # everything fetched from under it is an enclave
    note = "example only"

A ``[[urls]]`` entry is how an enclave is named once it is reached over the network instead of mounted. A
``file://`` URL is the same as its path, so a source named either way is judged the same.
Rules:

- no file: nothing is declared;
- a file that exists but cannot be read, parsed or understood: the node is an enclave (damage never
  loosens the posture);
- paths are compared after resolving symbolic links, so a link from outside into an enclave counts;
- nothing here prints a path; :func:`path_ref` names one by a keyed hash for audit and reports.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import posixpath
import re
import secrets
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

_log = logging.getLogger(__name__)

ENV = "AXIOM_ENCLAVE_CONFIG"
FILE_NAME = "enclave.toml"


#: The tiers a node rule may name: every access tier but public (a rule only tightens).
RULE_TIERS = ("course", "institutional", "classified", "export_controlled")
_RULE_KEYS = ("connector", "corpus", "repo", "path")


@dataclass(frozen=True)
class LabelRule:
    """A node-local labelling rule (ADR-20261202-2240): sources matching every key it names get ``tier``."""

    id: str
    tier: str
    connector: str = ""
    corpus: str = ""
    repo: str = ""
    path: str = ""  # a glob; ``**`` crosses directories

    def matches(self, *, connector: str = "", corpus: str = "", repo: str = "", path: str = "") -> bool:
        import fnmatch

        if self.connector and self.connector != connector:
            return False
        if self.corpus and self.corpus != corpus:
            return False
        if self.repo and self.repo != repo:
            return False
        if self.path and not (path and fnmatch.fnmatch(path, self.path)):
            return False
        return True


@dataclass(frozen=True)
class EnclaveConfig:
    present: bool = False
    damaged: bool = False
    node_enclave: bool = False
    paths: tuple[Path, ...] = ()
    urls: tuple[str, ...] = ()  # normalised prefixes, see :func:`normalise_url`
    label_rules: tuple[LabelRule, ...] = ()

    @property
    def declares_node(self) -> bool:
        """Whether the whole node is an enclave: declared so, or the config is damaged."""
        return self.present and (self.damaged or self.node_enclave)


_cache: tuple[str, float, EnclaveConfig] | None = None


def reset_for_tests() -> None:
    global _cache
    _cache = None


def config_path() -> Path:
    named = os.environ.get(ENV)
    if named:
        return Path(named).expanduser()
    from axiom.infra.paths import get_platform_state_dir

    return get_platform_state_dir() / FILE_NAME


_DEFAULT_PORTS = {"http": 80, "https": 443}
_URL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")


def is_url(source: object) -> bool:
    """Whether ``source`` is written as a URL (``scheme://``) and not as a path."""
    return isinstance(source, str) and _URL_RE.match(source.strip()) is not None


def normalise_url(url: str) -> str:
    """The form two spellings of one location share, or ValueError.

    Scheme and host in lower case, ``http`` and ``https`` alike, default port and any user info dropped,
    percent-escapes decoded, ``.`` and ``..`` segments resolved, query and fragment ignored (they pick
    nothing out of a directory), and no trailing slash. A ``file://`` URL is not handled here: it names a path.
    """
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if not scheme or not host:
        raise ValueError("a URL needs a scheme and a host")
    scheme = "https" if scheme == "http" else scheme
    port = parts.port
    if port is not None and port != _DEFAULT_PORTS.get(parts.scheme.lower()):
        host = f"{host}:{port}"
    path = (
        posixpath.normpath("/" + unquote(parts.path).lstrip("/")) if parts.path.strip("/") else ""
    )
    return f"{scheme}://{host}{path.rstrip('/')}"


def _file_url_path(url: str) -> Path:
    return Path(unquote(urlsplit(url).path)).expanduser().resolve()


def _parse(raw: bytes) -> EnclaveConfig:
    data = tomllib.loads(raw.decode("utf-8"))
    node = data.get("node", {})
    if not isinstance(node, dict):
        raise ValueError("[node] must be a table")
    flag = node.get("enclave", False)
    if not isinstance(flag, bool):
        raise ValueError("node.enclave must be true or false")
    entries = data.get("paths", [])
    if not isinstance(entries, list):
        raise ValueError("[[paths]] must be an array of tables")
    paths: list[Path] = []
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("path"), str)
            or not entry["path"].strip()
        ):
            raise ValueError("every [[paths]] entry needs a non-empty path")
        paths.append(Path(entry["path"]).expanduser().resolve())
    url_entries = data.get("urls", [])
    if not isinstance(url_entries, list):
        raise ValueError("[[urls]] must be an array of tables")
    urls: list[str] = []
    for entry in url_entries:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("prefix"), str)
            or not entry["prefix"].strip()
        ):
            raise ValueError("every [[urls]] entry needs a non-empty prefix")
        if entry["prefix"].strip().lower().startswith("file:"):
            raise ValueError("name a file location with [[paths]], not a file: URL")
        urls.append(normalise_url(entry["prefix"]))
    rules: list[LabelRule] = []
    for entry in data.get("label", []) or []:
        if not isinstance(entry, dict) or not str(entry.get("id") or "").strip():
            raise ValueError("every [[label]] rule needs an id")
        if entry.get("tier") not in RULE_TIERS:
            raise ValueError("a [[label]] rule's tier must be a non-public access tier")
        keys = {k: str(entry.get(k) or "") for k in _RULE_KEYS}
        if not any(keys.values()):
            raise ValueError("a [[label]] rule must match on connector, corpus, repo or path")
        rules.append(LabelRule(id=str(entry["id"]).strip(), tier=entry["tier"], **keys))
    return EnclaveConfig(present=True, node_enclave=flag, paths=tuple(paths),
        urls=tuple(urls), label_rules=tuple(rules))


def load() -> EnclaveConfig:
    """The config as it is on disk now (re-read when the file changes)."""
    global _cache
    path = config_path()
    try:
        mtime = path.stat().st_mtime
    except FileNotFoundError:
        return EnclaveConfig()
    except OSError:
        return EnclaveConfig(present=True, damaged=True)
    key = str(path)
    if _cache is not None and _cache[0] == key and _cache[1] == mtime:
        return _cache[2]
    try:
        cfg = _parse(path.read_bytes())
    except Exception as exc:  # noqa: BLE001 - any damage is the restrictive reading
        # The reason only: the file's text may name a path.
        _log.warning(
            "The enclave config cannot be read (%s); this node routes as an enclave.",
            type(exc).__name__,
        )
        cfg = EnclaveConfig(present=True, damaged=True)
    _cache = (key, mtime, cfg)
    return cfg


def node_declared() -> bool:
    """Whether this node is a declared enclave (ADR-304 rule 1)."""
    return load().declares_node


def tier_declared() -> bool:
    """Whether the node declares the export-control tier by having an enclave config at all."""
    return load().present


def enclave_root_of(path: str | os.PathLike[str]) -> Path | None:
    """The enclave directory ``path`` lies under (after resolving links), or None."""
    cfg = load()
    if not cfg.paths:
        return None
    try:
        resolved = Path(path).expanduser().resolve()
    except (OSError, RuntimeError):
        return None
    for root in cfg.paths:
        if resolved == root or root in resolved.parents:
            return root
    return None


def _url_is_enclave(source: str, cfg: EnclaveConfig) -> bool:
    if source.strip().lower().startswith("file:"):
        return is_enclave_path(_file_url_path(source))
    if not cfg.urls:
        return False
    try:
        norm = normalise_url(source)
    except ValueError:
        return True  # a URL that cannot be read is judged the restrictive way
    return any(norm == root or norm.startswith(root + "/") for root in cfg.urls)


_MANGLED_URL_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]+):/(?!/)")


def _as_url(source: str | os.PathLike[str]) -> str | None:
    """The URL a source is, or None when it is a path.

    A URL that has been through ``Path`` comes back as ``https:/host/x`` (the ``//`` collapses); it is
    still the URL, so it is restored and judged as one. A one-letter scheme is a drive (``C:/dir``).
    """
    if isinstance(source, str) and is_url(source):
        return source
    text = os.fspath(source).replace("\\", "/")
    m = _MANGLED_URL_RE.match(text)
    if m:
        return f"{m.group(1)}://{text[m.end():]}"
    return None


def is_enclave_path(path: str | os.PathLike[str]) -> bool:
    """Whether a path, or a URL (written as text or carried through a ``Path``), lies in an enclave."""
    url = _as_url(path)
    if url is not None:
        return _url_is_enclave(url, load())
    return enclave_root_of(path) is not None


def _key() -> bytes:
    """A node-local key for naming paths by hash: an id means something on the node and nothing off it."""
    from axiom.infra.paths import get_platform_state_dir

    key_file = get_platform_state_dir() / "routing" / "enclave_ref.key"
    try:
        return key_file.read_bytes()
    except FileNotFoundError:
        key_file.parent.mkdir(parents=True, exist_ok=True)
        key = secrets.token_bytes(32)
        fd = os.open(str(key_file), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(key)
        return key
    except OSError:
        return b""


def path_ref(path: str | os.PathLike[str]) -> str:
    """A keyed hash of the resolved path or normalised URL, for audit records and reports. Never the text."""
    try:
        url = _as_url(path)
        if url is not None:
            resolved = (
                str(_file_url_path(url))
                if url.strip().lower().startswith("file:")
                else normalise_url(url)
            )
        else:
            resolved = str(Path(path).expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        resolved = str(path)
    try:
        key = _key()
    except FileExistsError:
        key = _key()
    if key:
        return "hpath:" + hmac.new(key, resolved.encode(), hashlib.sha256).hexdigest()[:32]
    return "sha256:" + hashlib.sha256(resolved.encode()).hexdigest()[:32]


__all__ = [
    "ENV",
    "EnclaveConfig",
    "LabelRule",
    "config_path",
    "enclave_root_of",
    "is_enclave_path",
    "is_url",
    "normalise_url",
    "load",
    "node_declared",
    "path_ref",
    "tier_declared",
]
