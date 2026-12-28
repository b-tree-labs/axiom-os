#!/usr/bin/env python3
"""Read the lander record and say whether this pass landed anything.

Deploy listeners that wake on every lander completion used to start a runner
even when the pass merged nothing. The action writes ``landed`` and
``landed-count`` and a small ``rivet-landed.json`` artifact so a listener can
stop immediately.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def landed_from_record(payload: object) -> list[int]:
    if isinstance(payload, (str, bytes)):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError, json.JSONDecodeError):
            return []
    if not isinstance(payload, dict):
        return []
    found: list[int] = []
    for item in payload.get("outcomes") or []:
        if isinstance(item, dict) and item.get("status") == "landed":
            try:
                found.append(int(item.get("number")))
            except (TypeError, ValueError):
                continue
    return found


def write_outputs(record: Path, output: Path, artifact: Path | None = None) -> list[int]:
    try:
        payload = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        payload = None
    numbers = landed_from_record(payload)
    landed = "true" if numbers else "false"
    lines = f"landed={landed}\nlanded-count={len(numbers)}\n"
    output.write_text(output.read_text(encoding="utf-8") + lines if output.exists() else lines, encoding="utf-8")
    dest = artifact or record.with_name("rivet-landed.json")
    dest.write_text(json.dumps({"landed": bool(numbers), "count": len(numbers), "numbers": numbers}), encoding="utf-8")
    print(f"landed={landed} landed-count={len(numbers)}")
    return numbers


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    record = Path(argv[0] if argv else os.environ.get("LANDER_OUTPUT_FILE") or "")
    output = Path(os.environ.get("GITHUB_OUTPUT") or os.devnull)
    artifact_dir = Path(os.environ.get("RUNNER_TEMP") or record.parent)
    write_outputs(record, output, artifact_dir / "rivet-landed.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
