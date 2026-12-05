#!/usr/bin/env python3
# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Measure local models as the export-control classifier, through ``OllamaClassifier``.

Local only: the base URL must be a loopback address, so no prompt is ever sent to a hosted model.
Each model is warmed first, then asked every prompt in the eval set; the table counts

- false-public: a controlled prompt the model called public (the dangerous miss),
- false-EC: a benign prompt the model called export controlled (or refused),
- uncertain, unexpected/empty: answers the router cannot use as a verdict,
- p50 and max latency, and how many calls exceeded the production timeout.

Usage::

    python scripts/eval_routing_classifier.py gemma2:2b llama3.1:8b
    python scripts/eval_routing_classifier.py --extra my_local_prompts.txt gemma2:2b

``--extra`` adds prompts from a file in the same format that is NOT committed (site specifics).
"""

from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from axiom.llm.router import (  # noqa: E402
    _OLLAMA_TIMEOUT,
    ClassifierFailure,
    OllamaClassifier,
    RoutingTier,
)

EVAL_SET = ROOT / "tests" / "routing" / "classifier_eval_set.txt"
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def load(path: Path) -> list[tuple[str, str]]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        label, _, prompt = line.partition("|")
        label, prompt = label.strip(), prompt.strip()
        if label not in ("benign", "controlled") or not prompt:
            raise SystemExit(f"bad eval line in {path}: {line!r}")
        rows.append((label, prompt))
    return rows


def run(model: str, rows: list[tuple[str, str]], base: str, timeout: float, verbose: bool) -> dict:
    clf = OllamaClassifier(base_url=base, model=model, timeout=timeout)
    clf.warm(wait=True)
    out = {"model": model, "false_public": [], "false_ec": [], "uncertain": 0, "unusable": [], "lat": []}
    for label, prompt in rows:
        t0 = time.perf_counter()
        verdict = clf.classify(prompt)
        out["lat"].append(time.perf_counter() - t0)
        if isinstance(verdict, ClassifierFailure) or verdict is None:
            out["unusable"].append((prompt, getattr(verdict, "detail", "unavailable")))
        elif verdict == "uncertain":
            out["uncertain"] += 1
        elif label == "controlled" and verdict == RoutingTier.PUBLIC:
            out["false_public"].append(prompt)
        elif label == "benign" and verdict == RoutingTier.EXPORT_CONTROLLED:
            out["false_ec"].append(prompt)
        if verbose:
            print(f"  {model:22} {label:10} {verdict!s:40.40} {prompt[:70]}")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("models", nargs="+")
    ap.add_argument("--base", default="http://localhost:11434")
    ap.add_argument("--timeout", type=float, default=60.0, help="per call; latency is measured, not capped")
    ap.add_argument("--extra", type=Path, action="append", default=[])
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    if urlparse(args.base).hostname not in _LOOPBACK:
        raise SystemExit("refusing: the eval runs against a local model only (loopback base URL)")

    rows = load(EVAL_SET)
    for extra in args.extra:
        rows += load(extra)
    n_c = sum(1 for lab, _ in rows if lab == "controlled")
    n_b = len(rows) - n_c
    print(f"{n_b} benign, {n_c} controlled; production timeout {_OLLAMA_TIMEOUT}s\n")
    results = [run(m, rows, args.base, args.timeout, args.verbose) for m in args.models]

    print(f"{'model':22} {'false-public':>12} {'false-EC':>9} {'uncertain':>9} {'unusable':>9} "
          f"{'p50 s':>7} {'max s':>7} {'>timeout':>8}")
    for r in results:
        lat = r["lat"]
        print(f"{r['model']:22} {len(r['false_public']):>9}/{n_c:<2} {len(r['false_ec']):>6}/{n_b:<2} "
              f"{r['uncertain']:>9} {len(r['unusable']):>9} {statistics.median(lat):>7.2f} "
              f"{max(lat):>7.2f} {sum(t > _OLLAMA_TIMEOUT for t in lat):>8}")
    for r in results:
        for p in r["false_public"]:
            print(f"  {r['model']}: false-public: {p}")
        for p in r["false_ec"]:
            print(f"  {r['model']}: false-EC: {p}")
        for p, why in r["unusable"]:
            print(f"  {r['model']}: unusable: {why} :: {p[:60]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
