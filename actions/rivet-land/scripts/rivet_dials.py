"""Three dials instead of a page of settings: velocity, quality and cost.

A repository says how much it cares about each, ``low``, ``normal`` or ``high``, in its config:

    [dials]
    velocity = "normal"   # how soon a ready pull request lands
    quality = "high"      # how much is tested again before and after it lands
    cost = "high"         # how hard RIVET works to spend less CI

RIVET turns them into the queue's settings. They pull against each other and that is the
point: a batch that waits for company is cheaper and lands later. Any setting named in
``[queue]`` wins over what the dials say, and without ``[dials]`` nothing changes.

A workflow reads ``full_suite_hours`` the same way (``python3 rivet_dials.py <config>``), so
how often the whole suite runs follows the same three words.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path

NAMES = ("velocity", "quality", "cost")
LEVELS = ("low", "normal", "high")


@dataclass(frozen=True)
class Settings:
    #: While others finish their checks, a batch waits for this many, at most so long.
    batch_fill: int = 1
    batch_fill_minutes: float = 0
    #: From this share of the month's CI budget on, landing slows down.
    budget_warn_pct: float = 80
    #: Main may have moved in unrelated files since a result: "parts" asks for every batch
    #: check to have run, "files" only for those the changed files need.
    land_unrelated: str = "parts"
    #: The whole suite runs on main at most this often. Between, the tests a change can reach.
    full_suite_hours: float = 3


def levels(data: object) -> dict[str, str] | None:
    """The three levels, or None when the repository has not set any."""
    table = data.get("dials") if isinstance(data, Mapping) else None
    if not isinstance(table, Mapping) or not table:
        return None
    found = dict.fromkeys(NAMES, "normal")
    for name, value in table.items():
        level = str(value).strip().lower()
        if name in found and level in LEVELS:
            found[name] = level
        else:
            print(f"::warning::[dials] {name} = {value!r} is not one of {', '.join(NAMES)} at {', '.join(LEVELS)}; ignored")
    return found


def settings(data: object) -> Settings | None:
    found = levels(data)
    if found is None:
        return None
    velocity, quality, cost = (found[name] for name in NAMES)
    wait = {"low": 30, "normal": 20, "high": 0}[velocity] + {"low": -20, "normal": 0, "high": 10}[cost]
    return Settings(
        batch_fill={"low": 2, "normal": 4, "high": 6}[cost] if wait > 0 else 1,
        batch_fill_minutes=max(wait, 0),
        budget_warn_pct={"low": 90, "normal": 80, "high": 60}[cost],
        land_unrelated="files" if quality == "low" else "parts",
        full_suite_hours={"low": 6, "normal": 3, "high": 1}[quality],
    )


def line(data: object) -> str:
    """What the dials say, in words, for the job summary."""
    found, chosen = levels(data), settings(data)
    if found is None or chosen is None:
        return ""
    wait = (f"a batch of fewer than {chosen.batch_fill} waits up to {chosen.batch_fill_minutes:g} minutes for others that are almost ready"
            if chosen.batch_fill_minutes else "a batch starts as soon as one is ready")
    return (f"Dials: velocity {found['velocity']}, quality {found['quality']}, cost {found['cost']} "
            f"({wait}; landing slows from {chosen.budget_warn_pct:g}% of the month's CI budget).")


def main(argv: list[str]) -> int:
    import tomllib

    data = tomllib.loads(Path(argv[1]).read_text(encoding="utf-8"))
    print(json.dumps({"levels": levels(data), "settings": asdict(settings(data) or Settings())}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
