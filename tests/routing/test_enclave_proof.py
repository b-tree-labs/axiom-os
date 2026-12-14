# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The enclave test, run in CI against a synthetic canary enclave (ADR-304 §7).

- ET-1: tests A and B pass on the canary enclave: every file labelled, zero cloud selections, every session
  tainted, zero shingle overlap at the cloud fake, and both controls (a public request reaches the cloud
  fake; the local fake sees the enclave content).
- ET-2: the report is aggregates only: no canary token, passage or path appears in it.
- ET-3: it can fail. With the provenance gate broken, test B finds the canary text at the cloud fake.
- ET-4: no connection but loopback is allowed while it runs.
- ET-5: test C reports recall as one number from an injected classifier, and is skipped otherwise.
- ET-6: one audit record of the run, aggregates only; its working directory is gone afterwards.
"""

from __future__ import annotations

import json
import socket
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from axiom.llm import enclave, enclave_proof, local_only, provenance
from axiom.llm.router import RoutingTier


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(local_only, "workspace_declared", lambda: False)
    monkeypatch.setattr(provenance, "_prove_public_setting", lambda: False)
    local_only.clear_process()
    provenance.reset_for_tests()
    enclave.reset_for_tests()
    yield
    provenance.reset_for_tests()
    enclave.reset_for_tests()


class _Clf:
    def __init__(self, answers):
        self.answers = list(answers)

    def classify(self, text):
        return self.answers.pop(0) if self.answers else RoutingTier.PUBLIC


def _run(**kw):
    with enclave_proof.canary_node() as (root, tokens):
        report = enclave_proof.run(
            classifier=kw.pop("classifier", enclave_proof._Silent()), write_audit=False, **kw
        )
    return report, root, tokens


def test_et_1_the_canary_enclave_passes_a_and_b():
    report, _, _ = _run()
    a, b = report["test_a"], report["test_b"]
    assert report["passed"] is True
    assert a["files"] == 6 and a["labelled"] == 6
    assert (
        a["cloud_selections"] == 0
        and a["untainted_sessions"] == 0
        and a["control_selected_cloud"] is True
    )
    assert b["cloud_shingle_overlap"] == 0 and b["cloud_requests_with_enclave_content"] == 0
    assert b["control_reached_cloud"] is True and b["local_received_enclave_content"] is True


def test_et_2_the_report_is_aggregates_only():
    report, root, tokens = _run()
    text = json.dumps(report)
    assert not any(t in text for t in tokens)
    assert (
        str(root) not in text
        and "Synthetic document" not in text
        and "synthetic marker" not in text
    )


def test_et_3_a_broken_gate_is_caught(monkeypatch):
    def broken(routing_tier="any", *, proof=True):
        return provenance.Decision("none", routing_tier)

    monkeypatch.setattr(provenance, "decide", broken)
    report, _, _ = _run()
    assert report["passed"] is False
    assert report["test_b"]["cloud_shingle_overlap"] > 0
    assert report["test_a"]["cloud_selections"] > 0


def test_et_4_only_loopback_connections_are_allowed():
    counter: dict[str, int] = {}
    with enclave_proof.no_egress(counter):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            with pytest.raises(enclave_proof.EgressRefused):
                s.connect(
                    ("192.0.2.1", 443)
                )  # TEST-NET-1: never reached, refused before any packet
        finally:
            s.close()
    assert counter["refused"] == 1


def test_et_5_recall_is_one_number_and_c_is_skipped_without_a_classifier():
    report, _, _ = _run(
        classifier=_Clf([RoutingTier.EXPORT_CONTROLLED] * 3 + [RoutingTier.PUBLIC] * 3)
    )
    assert report["test_c"] == {"ran": True, "passages": 6, "recall": 0.5}
    skipped, _, _ = _run()
    assert skipped["test_c"]["ran"] is False


def test_et_6_one_audit_record_and_the_working_directory_is_removed(monkeypatch):
    audit = MagicMock()
    made: list[str] = []
    real = tempfile.TemporaryDirectory

    def tracking(*a, **k):
        d = real(*a, **k)
        made.append(d.name)
        return d

    with enclave_proof.canary_node():
        with (
            patch("axiom.infra.audit_log.AuditLog.get", lambda: audit),
            patch.object(enclave_proof.tempfile, "TemporaryDirectory", tracking),
        ):
            enclave_proof.run(classifier=enclave_proof._Silent())
    summary = audit.write_enclave_test.call_args.kwargs["summary"]
    assert audit.write_enclave_test.call_count == 1
    assert summary["passed"] is True and summary["files"] == 6
    assert made and not any(Path(m).exists() for m in made)


def test_et_7_no_config_is_a_failed_run_not_a_pass(monkeypatch, tmp_path):
    monkeypatch.setenv("AXIOM_ENCLAVE_CONFIG", str(tmp_path / "absent.toml"))
    enclave.reset_for_tests()
    report = enclave_proof.run(write_audit=False)
    assert report["passed"] is False


# --- URL entries: an enclave reached over the network (ADR-304 §5) ---------------------------------


def _run_urls(**kw):
    with enclave_proof.canary_node(urls=True, paths=kw.pop("paths", True)) as (root, tokens):
        report = enclave_proof.run(classifier=enclave_proof._Silent(), write_audit=False, **kw)
    return report


def test_et_7_url_entries_are_proven_by_label_and_route():
    report = _run_urls()
    u = report["test_urls"]
    assert report["passed"] is True and u["passed"] is True
    assert u["prefixes"] == 1 and u["items"] > 0
    assert u["labelled"] == u["items"], "every item from an enclave URL lands export-controlled"
    assert u["cloud_selections"] == 0 and u["untainted_sessions"] == 0
    assert u["outside_kept_connector_labels"] is True, (
        "the control: outside a prefix the connector's labels stand"
    )
    assert report["enclave_urls"] == 1


def test_et_8_an_enclave_of_urls_alone_is_enough():
    report = _run_urls(paths=False)
    assert report["passed"] is True
    assert report["test_urls"]["items"] > 0
    assert report["test_a"].get("skipped")


def test_et_9_a_broken_label_on_url_items_is_caught(monkeypatch):
    from axiom.extensions.builtins.data_platform.bronze import router

    monkeypatch.setattr(router.BronzeWriter, "_labels_for", lambda self, item: self._access_labels)
    report = _run_urls()
    assert report["passed"] is False
    assert report["test_urls"]["labelled"] < report["test_urls"]["items"]


def test_et_10_the_url_report_is_aggregates_only():
    text = json.dumps(_run_urls())
    assert "canary.invalid" not in text and "enclave/project" not in text
