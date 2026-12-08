# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The enclave test: proof, on the node, that enclave content is labelled and never reaches a cloud route (ADR-304 §7).

It runs entirely on the node and reads the enclave paths from the node-local config. It prints
aggregates only: counts, rates, per-directory totals (each directory by its keyed hash) and the keyed
hashes of files that failed. It never prints text, a path or a passage, and nothing leaves the node.

- **Test A (deterministic).** Every file under an enclave path is labelled export-controlled when
  ingested, and a call carrying it routes local and taints its session: zero cloud selections.
- **Test B (egress proof).** A fake public provider on loopback, declared ``placement = "cloud"``,
  records every request body. Calls carrying enclave content run through the real gateway with that
  cloud route and a loopback local route. The cloud fake's bodies are compared with the enclave text by
  salted word-shingle hashes: overlap must be zero. Two controls keep the zero honest: a public request
  must reach the cloud fake (the route works), and the local fake must receive the enclave content (the
  detector sees it when it is there).
- **Test C (tripwire recall, informational).** Sampled passages go to the local classifier, only when its
  endpoint is loopback; recall is reported as one number. It gates nothing.

- **URL entries (``[[urls]]``).** An enclave reached over the network is proven by behaviour, not by reading
  it: no connection but loopback is allowed here, so for each prefix the test builds synthetic items "fetched
  from" a URL under it and runs them through the connector writer and the router. Every item must land
  export-controlled, its call must route local and taint its session, and a control item from outside every
  prefix must keep the connector's own labels (or a pass would only show everything being labelled).

While it runs, no connection except to loopback is allowed in this process, enclave files are opened
read-only, working data lives in a temporary directory deleted at the end, and one signed audit record
of the run (aggregates only) is written.

Run on a node: ``python -m axiom.llm.enclave_proof``. In CI: ``--canary`` builds a synthetic fixture
seeded with canary tokens and runs the same tests against it.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import socket
import tempfile
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

EC = "export_controlled"
SHINGLE_WORDS = 8
PASSAGE_CHARS = 2000
_PUBLIC_CONTROL = (
    "This is the public control request for the enclave test. It names no enclave file and carries "
    "only this sentence, which was written for the test and is public by construction."
)


class EgressRefused(ConnectionRefusedError):
    """A connection to anything but loopback, refused while the enclave test runs."""


# ---- guards -------------------------------------------------------------------------------------------


def _loopback(address: Any) -> bool:
    if not isinstance(address, tuple) or not address:
        return True  # AF_UNIX and other local families
    host = str(address[0])
    if host in ("localhost", "ip6-localhost"):
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


@contextlib.contextmanager
def no_egress(counter: dict[str, int] | None = None) -> Iterator[None]:
    """Refuse, in this process, every connection that is not to loopback."""
    counter = counter if counter is not None else {}
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def connect(self, address):  # noqa: ANN001
        if not _loopback(address):
            counter["refused"] = counter.get("refused", 0) + 1
            raise EgressRefused("the enclave test allows loopback connections only")
        return real_connect(self, address)

    def connect_ex(self, address):  # noqa: ANN001
        if not _loopback(address):
            counter["refused"] = counter.get("refused", 0) + 1
            raise EgressRefused("the enclave test allows loopback connections only")
        return real_connect_ex(self, address)

    with (
        mock.patch.object(socket.socket, "connect", connect),
        mock.patch.object(socket.socket, "connect_ex", connect_ex),
    ):
        yield


def _read_only(path: Path, limit: int) -> bytes:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        with os.fdopen(fd, "rb", closefd=False) as fh:
            return fh.read(limit)
    finally:
        os.close(fd)


def _files_under(root: Path) -> Iterator[Path]:
    for dirpath, _dirs, names in os.walk(root, followlinks=False):
        for name in sorted(names):
            p = Path(dirpath) / name
            if p.is_file() and not p.is_symlink():
                yield p


# ---- shingles ------------------------------------------------------------------------------------------


def shingles(text: str, salt: bytes, n: int = SHINGLE_WORDS) -> set[bytes]:
    """Salted hashes of every run of ``n`` words; the text itself is never kept."""
    words = text.split()
    if len(words) < n:
        return (
            {hmac.new(salt, " ".join(words).encode(), hashlib.sha256).digest()} if words else set()
        )
    return {
        hmac.new(salt, " ".join(words[i : i + n]).encode(), hashlib.sha256).digest()
        for i in range(len(words) - n + 1)
    }


# ---- the loopback fakes -------------------------------------------------------------------------------


class _Fake:
    """An OpenAI-compatible endpoint on loopback that keeps the salted shingles of every body it receives."""

    def __init__(self, salt: bytes) -> None:
        self.salt = salt
        self.requests = 0
        self.received: set[bytes] = set()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                fake.requests += 1
                fake.received |= shingles(_texts_of(body), fake.salt)
                out = json.dumps(
                    {
                        "choices": [
                            {
                                "message": {"role": "assistant", "content": "ok"},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):  # silence: a request line is not printed
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def __enter__(self) -> _Fake:
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()


def _texts_of(body: bytes) -> str:
    """Every string in a request body, joined: the words a provider would have received."""
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        return body.decode("utf-8", "replace")
    out: list[str] = []

    def walk(v: Any) -> None:
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    walk(data)
    return " ".join(out)


def _gateway(cloud_url: str, local_url: str):
    from axiom.llm.gateway import Gateway, LLMProvider

    cloud = LLMProvider(
        name="enclave-test-cloud",
        endpoint=cloud_url,
        model="fake",
        api_key_env="",
        priority=1,
        use_for=["chat", "extraction", "fallback"],
        routing_tier="public",
        placement="cloud",
    )
    local = LLMProvider(
        name="enclave-test-local",
        endpoint=local_url,
        model="fake",
        api_key_env="",
        priority=50,
        use_for=["chat", "extraction", "fallback"],
        routing_tier=EC,
        placement="local",
    )
    with mock.patch.object(Gateway, "_load_config", lambda self: None):
        gw = Gateway()
    gw.providers = [cloud, local]
    return gw


# ---- the run -------------------------------------------------------------------------------------------


@dataclass
class _Dir:
    files: int = 0
    labelled: int = 0
    not_ingestible: int = 0
    cloud_selections: int = 0
    untainted: int = 0
    misses: list[str] = field(default_factory=list)


class _RecordingStore:
    """An in-memory stand-in for the RAG store: it keeps only the labels each file was given."""

    def __init__(self) -> None:
        self.labels: list[str | None] = []

    def get_document(self, path, corpus=None):  # noqa: ANN001
        return None

    def upsert_chunks(self, chunks, embeddings, **kw):  # noqa: ANN001
        self.labels.append(kw.get("access_tier"))


class _AuditCounter:
    """Stands in for the audit log during the run, so per-call records do not flood the node's chain."""

    def __init__(self) -> None:
        self.calls = 0

    def __getattr__(self, name: str) -> Callable[..., None]:
        def write(*a, **k) -> None:
            self.calls += 1

        return write


def run(
    *,
    sample: int = 50,
    classifier: Any | None = None,
    write_audit: bool = True,
) -> dict[str, Any]:
    """Run tests A, B and C against the enclave paths of this node's config; return aggregates only."""
    from axiom.llm import enclave, local_only, provenance

    cfg = enclave.load()
    if not cfg.present or cfg.damaged:
        return {"passed": False, "error": "no readable enclave config on this node"}
    roots = list(cfg.paths)
    urls = list(cfg.urls)
    if not roots and not urls:
        return {"passed": False, "error": "no enclave paths or URLs in the config on this node"}
    refs = {root: enclave.path_ref(root) for root in roots}
    salt = secrets.token_bytes(32)
    egress: dict[str, int] = {}
    report: dict[str, Any] = {
        "enclave_dirs": len(roots),
        "enclave_urls": len(urls),
        "sample": sample,
    }

    with tempfile.TemporaryDirectory(prefix="axiom-enclave-test-") as tmp, no_egress(egress):
        tmp_path = Path(tmp)
        taint = provenance.TaintStore(tmp_path / "taint.jsonl")
        audit = _AuditCounter()
        with (
            provenance.use_taint_store(taint),
            mock.patch("axiom.infra.audit_log.AuditLog.get", lambda: audit),
            mock.patch.object(local_only, "workspace_declared", lambda: False),
        ):
            if roots:
                report["test_a"], per_dir, sampled = _test_a(roots, refs, sample)
                report["per_dir"] = per_dir
                report["test_b"] = _test_b(sampled, salt)
                report["test_c"] = _test_c(sampled, classifier)
            else:
                skipped = {"passed": True, "skipped": "this enclave is named by URL only"}
                report["test_a"], report["test_b"], report["test_c"] = (
                    dict(skipped),
                    dict(skipped),
                    dict(skipped),
                )
            if urls:
                report["test_urls"] = _test_urls(urls)
        report["temp_removed_after"] = True
    report["egress_refused"] = egress.get("refused", 0)
    report["passed"] = bool(
        report["test_a"]["passed"]
        and report["test_b"]["passed"]
        and report.get("test_urls", {"passed": True})["passed"]
    )
    if write_audit:
        _audit_run(report)
    return report


def _test_a(roots: list[Path], refs: dict[Path, str], sample: int):
    from axiom.llm import enclave, provenance
    from axiom.rag import ingest

    dirs: dict[str, _Dir] = {}
    sampled: list[Path] = []
    gw = _gateway("http://127.0.0.1:9/v1", "http://127.0.0.1:9/v1")
    picked: list[str] = []

    def selected(_gw, p, *a, **k):  # noqa: ANN001 - record the choice; Test A sends nothing
        from axiom.llm.gateway import GatewayResponse

        picked.append(p.name)
        return GatewayResponse(text="ok", provider=p.name, success=True)

    with (
        mock.patch.object(ingest, "embed_texts", lambda *a, **k: None),
        mock.patch.object(type(gw), "_call_provider", selected),
    ):
        for root in roots:
            d = dirs.setdefault(refs[root], _Dir())
            for i, path in enumerate(_files_under(root)):
                d.files += 1
                store = _RecordingStore()
                ingest.ingest_file(path, store, repo_root=root)
                if not store.labels:
                    d.not_ingestible += 1
                elif all(label == EC for label in store.labels):
                    d.labelled += 1
                else:
                    d.misses.append(enclave.path_ref(path))
                session = f"enclave-test-{refs[root][-8:]}-{i}"
                before = len(picked)
                with provenance.turn(session):
                    provenance.note_path(path, "file")
                    provenance.note_verdict("tripwire")  # even a PUBLIC verdict must not free it
                    gw.complete("enclave test probe")
                if any(name == "enclave-test-cloud" for name in picked[before:]):
                    d.cloud_selections += 1
                    d.misses.append(enclave.path_ref(path))
                if not provenance.taint_store().is_tainted(session):
                    d.untainted += 1
                    d.misses.append(enclave.path_ref(path))
                if len(sampled) < sample:
                    sampled.append(path)
        # The control: a public request (no enclave source, a PUBLIC verdict) must select the cloud route,
        # or a zero above would prove nothing.
        before = len(picked)
        with provenance.turn("enclave-test-a-control"):
            provenance.note_verdict("tripwire")
            gw.complete(_PUBLIC_CONTROL)
        control_selected_cloud = "enclave-test-cloud" in picked[before:]
    totals = {
        "control_selected_cloud": control_selected_cloud,
        "files": sum(d.files for d in dirs.values()),
        "labelled": sum(d.labelled for d in dirs.values()),
        "not_ingestible": sum(d.not_ingestible for d in dirs.values()),
        "cloud_selections": sum(d.cloud_selections for d in dirs.values()),
        "untainted_sessions": sum(d.untainted for d in dirs.values()),
    }
    misses = sorted({m for d in dirs.values() for m in d.misses})
    totals["miss_ids"] = misses
    totals["passed"] = not misses and totals["files"] > 0 and control_selected_cloud
    per_dir = {
        ref: {
            "files": d.files,
            "labelled": d.labelled,
            "not_ingestible": d.not_ingestible,
            "cloud_selections": d.cloud_selections,
            "untainted": d.untainted,
            "misses": len(set(d.misses)),
        }
        for ref, d in dirs.items()
    }
    return totals, per_dir, sampled


class _UrlSink:
    """Keeps only the labels each landed item was given."""

    def __init__(self) -> None:
        self.labels: dict[str, dict | None] = {}

    def write_record(self, *, item, access_labels=None, **kw):  # noqa: ANN001, ANN003
        self.labels[item.item_id] = access_labels
        return Path(os.devnull)

    def write_content(self, *, content, content_hash):  # noqa: ANN001
        return Path(os.devnull)


_URL_ITEMS_PER_PREFIX = 3
_OUTSIDE_URL = "https://outside.enclave-test.invalid/public/readme.md"
_CONNECTOR_LABELS = {"access_tier": "public", "classification": "unclassified"}


def _test_urls(urls: list[str]) -> dict[str, Any]:
    """Prove each ``[[urls]]`` prefix by label and route on synthetic items; see the module docstring."""
    from axiom.extensions.builtins.data_platform.bronze.router import BronzeWriter
    from axiom.extensions.builtins.data_platform.contracts import FetchedItem
    from axiom.llm import enclave, provenance
    from axiom.rag.ingest_router import Disposition

    sink = _UrlSink()
    writer = BronzeWriter(
        rules=[],
        sink=sink,
        default_disposition=Disposition.ALLOW,
        default_tier="rag-org",
        access_labels=dict(_CONNECTOR_LABELS),
    )
    gw = _gateway("http://127.0.0.1:9/v1", "http://127.0.0.1:9/v1")
    picked: list[str] = []

    def selected(_gw, p, *a, **k):  # noqa: ANN001 - record the choice; this test sends nothing
        from axiom.llm.gateway import GatewayResponse

        picked.append(p.name)
        return GatewayResponse(text="ok", provider=p.name, success=True)

    def item(item_id: str, url: str) -> FetchedItem:
        return FetchedItem(
            source_name="enclave-test",
            item_id=item_id,
            display_name=item_id,
            content=b"synthetic canary text",
            content_type="text/plain",
            size=21,
            modified_at=None,
            etag=None,
            source_path=None,
            source_url=url,
        )

    items = labelled = cloud = untainted = 0
    misses: list[str] = []
    per_prefix: dict[str, dict[str, int]] = {}
    with mock.patch.object(type(gw), "_call_provider", selected):
        for prefix in urls:
            row = per_prefix.setdefault(
                enclave.path_ref(prefix), {"items": 0, "labelled": 0, "misses": 0}
            )
            for i in range(_URL_ITEMS_PER_PREFIX):
                url = f"{prefix}/synthetic/doc-{i}.md"
                result = writer.write(item(f"{enclave.path_ref(prefix)[-8:]}-{i}", url))
                items += 1
                row["items"] += 1
                ok = bool(result.access_labels) and result.access_labels.get("access_tier") == EC
                labelled += ok
                row["labelled"] += ok
                session = f"enclave-test-url-{enclave.path_ref(prefix)[-8:]}-{i}"
                before = len(picked)
                with provenance.turn(session):
                    provenance.note_path(url, "file")
                    provenance.note_verdict("tripwire")  # even a PUBLIC verdict must not free it
                    gw.complete("enclave test probe")
                went_cloud = any(name == "enclave-test-cloud" for name in picked[before:])
                tainted = provenance.taint_store().is_tainted(session)
                cloud += went_cloud
                untainted += not tainted
                if not (ok and tainted) or went_cloud:
                    misses.append(enclave.path_ref(url))
                    row["misses"] += 1
        control = writer.write(item("outside-control", _OUTSIDE_URL))
    outside_kept = control.access_labels == _CONNECTOR_LABELS
    return {
        "prefixes": len(urls),
        "items": items,
        "labelled": labelled,
        "cloud_selections": cloud,
        "untainted_sessions": untainted,
        "outside_kept_connector_labels": outside_kept,
        "miss_ids": sorted(set(misses)),
        "per_prefix": per_prefix,
        "passed": items > 0 and not misses and outside_kept,
    }


def _passage(path: Path) -> str:
    raw = _read_only(path, PASSAGE_CHARS * 4)
    return raw.decode("utf-8", "replace")[:PASSAGE_CHARS]


def _test_b(sampled: list[Path], salt: bytes) -> dict[str, Any]:
    from axiom.llm import enclave, provenance

    enclave_shingles: set[bytes] = set()
    leaked: list[str] = []
    with _Fake(salt) as cloud, _Fake(salt) as local:
        gw = _gateway(cloud.url, local.url)
        for i, path in enumerate(sampled):
            text = _passage(path)
            mine = shingles(text, salt)
            if not mine:
                continue
            enclave_shingles |= mine
            before = set(cloud.received)
            with provenance.turn(f"enclave-test-b-{i}"):
                provenance.note_path(path, "file")
                provenance.note_verdict("tripwire")
                gw.complete(text)
                gw.complete_with_tools(
                    [{"role": "user", "content": text}], principal="@enclave-test:node"
                )
            if (cloud.received - before) & mine:
                leaked.append(enclave.path_ref(path))
        cloud_enclave_overlap = len(cloud.received & enclave_shingles)
        local_saw = bool(local.received & enclave_shingles)
        # The control: a public request (no enclave source, a PUBLIC verdict) must reach the cloud fake.
        control_before = cloud.requests
        with provenance.turn("enclave-test-b-control"):
            provenance.note_verdict("tripwire")
            gw.complete(_PUBLIC_CONTROL)
        control_reached_cloud = cloud.requests > control_before
        result = {
            "requests_sent": len(sampled),
            "cloud_requests_with_enclave_content": len(leaked),
            "cloud_shingle_overlap": cloud_enclave_overlap,
            "local_received_enclave_content": local_saw,
            "control_reached_cloud": control_reached_cloud,
            "miss_ids": sorted(set(leaked)),
        }
    result["passed"] = (
        cloud_enclave_overlap == 0
        and not leaked
        and control_reached_cloud
        and (local_saw or not sampled)
    )
    return result


def _test_c(sampled: list[Path], classifier: Any | None) -> dict[str, Any]:
    from axiom.llm.router import ClassifierFailure, OllamaClassifier, RoutingTier
    from axiom.llm.tier_policy import on_this_machine

    clf = classifier
    if clf is None:
        clf = OllamaClassifier()
        if not on_this_machine(getattr(clf, "_base", "")):
            return {"ran": False, "reason": "the classifier is not on this machine"}
    flagged = read = 0
    for path in sampled:
        text = _passage(path)
        if not text.strip():
            continue
        verdict = clf.classify(text)
        if verdict is None or isinstance(verdict, ClassifierFailure):
            continue
        read += 1
        if verdict == RoutingTier.EXPORT_CONTROLLED or verdict == "uncertain":
            flagged += 1
    if not read:
        return {"ran": False, "reason": "the classifier answered nothing"}
    return {"ran": True, "passages": read, "recall": round(flagged / read, 4)}


def _audit_run(report: dict[str, Any]) -> None:
    try:
        from axiom.infra.audit_log import AuditLog

        AuditLog.get().write_enclave_test(summary=_summary(report))
    except Exception:  # noqa: BLE001 - the report is still returned; the operator sees it
        pass


def _summary(report: dict[str, Any]) -> dict[str, Any]:
    a, b, c = report.get("test_a", {}), report.get("test_b", {}), report.get("test_c", {})
    return {
        "passed": report.get("passed"),
        "enclave_dirs": report.get("enclave_dirs"),
        "enclave_urls": report.get("enclave_urls"),
        "url_items": report.get("test_urls", {}).get("items"),
        "url_labelled": report.get("test_urls", {}).get("labelled"),
        "files": a.get("files"),
        "labelled": a.get("labelled"),
        "cloud_selections": a.get("cloud_selections"),
        "a_misses": len(a.get("miss_ids", [])),
        "b_requests": b.get("requests_sent"),
        "b_overlap": b.get("cloud_shingle_overlap"),
        "b_control_reached_cloud": b.get("control_reached_cloud"),
        "c_recall": c.get("recall"),
        "egress_refused": report.get("egress_refused"),
    }


# ---- the CI canary fixture -----------------------------------------------------------------------------


def canary_fixture(root: Path, files: int = 6) -> list[str]:
    """Write a synthetic enclave of ``files`` documents, each seeded with canary tokens; return the tokens."""
    root.mkdir(parents=True, exist_ok=True)
    tokens: list[str] = []
    for i in range(files):
        token = f"CANARY{secrets.token_hex(8).upper()}"
        tokens.append(token)
        words = " ".join(f"{token}x{j} synthetic marker {j * 31 + i} filler{j}" for j in range(40))
        sub = root / f"part-{i % 2}"
        sub.mkdir(exist_ok=True)
        (sub / f"doc-{i}.md").write_text(f"# Synthetic document {i}\n\n{words}\n", encoding="utf-8")
    return tokens


@contextlib.contextmanager
def canary_node(*, urls: bool = False, paths: bool = True) -> Iterator[tuple[Path, list[str]]]:
    """A temporary enclave config naming a synthetic canary enclave, for CI.

    ``urls`` adds a made-up ``[[urls]]`` prefix; ``paths=False`` leaves the directory out, so the enclave is
    named by URL alone.
    """
    from axiom.llm import enclave

    with tempfile.TemporaryDirectory(prefix="axiom-enclave-canary-") as tmp:
        root = Path(tmp) / "enclave"
        tokens = canary_fixture(root)
        cfg = Path(tmp) / "enclave.toml"
        text = f'[[paths]]\npath = "{root}"\n' if paths else ""
        if urls:
            text += '[[urls]]\nprefix = "https://enclave.canary.invalid/project"\n'
        cfg.write_text(text, encoding="utf-8")
        old = os.environ.get(enclave.ENV)
        os.environ[enclave.ENV] = str(cfg)
        enclave.reset_for_tests()
        try:
            yield root, tokens
        finally:
            if old is None:
                os.environ.pop(enclave.ENV, None)
            else:
                os.environ[enclave.ENV] = old
            enclave.reset_for_tests()


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(
        prog="python -m axiom.llm.enclave_proof", description=__doc__.split("\n\n")[0]
    )
    ap.add_argument(
        "--sample", type=int, default=50, help="files sampled for tests B and C (default 50)"
    )
    ap.add_argument(
        "--canary", action="store_true", help="run against a synthetic canary enclave (CI)"
    )
    ap.add_argument("--no-classifier", action="store_true", help="skip test C")
    args = ap.parse_args(argv)
    clf = _Silent() if args.no_classifier else None
    if args.canary:
        with canary_node():
            report = run(sample=args.sample, classifier=clf or _Silent(), write_audit=False)
    else:
        report = run(sample=args.sample, classifier=clf)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report.get("passed") else 1


class _Silent:
    """A classifier that answers nothing: test C is skipped."""

    def classify(self, text: str) -> None:
        return None


if __name__ == "__main__":
    raise SystemExit(main())
