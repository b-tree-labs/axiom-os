# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Give one probe a clean start: empty databases, and the packages its commit asks for.

``axi release probe-main`` runs this before the tests of each commit (``main_restore.probe_prepare``)
with ``RIVET_PROBE_TREE`` set to the scratch checkout. It only runs in the throwaway job of
``loop-auto-revert.yml`` and refuses to run anywhere else: it drops databases, and it installs from
a scratch checkout that is deleted afterwards, which breaks an environment somebody works in.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

DATABASES = ("axiom_db", "axiom_test")


def fresh_databases(server: str) -> None:
    if urlsplit(server).hostname not in ("localhost", "127.0.0.1"):
        raise SystemExit("RIVET_PROBE_PG must be on this machine: its databases are dropped")
    import psycopg2

    connection = psycopg2.connect(server)
    connection.autocommit = True
    with connection.cursor() as cursor:
        for name in DATABASES:
            cursor.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            cursor.execute(f'CREATE DATABASE "{name}"')
    connection.close()


def packages(tree: Path, root: Path) -> None:
    """Install again only when the commit's own project file asks for something else."""
    wanted = hashlib.sha256((tree / "pyproject.toml").read_bytes()).hexdigest()
    mark = Path(sys.prefix) / "rivet-probe-installed"
    have = (
        mark.read_text()
        if mark.is_file()
        else hashlib.sha256((root / "pyproject.toml").read_bytes()).hexdigest()
    )
    if wanted == have:
        return
    subprocess.run(
        [sys.executable, "-m", "pip", "install", "--quiet", "-e", f"{tree}[all]"], check=True
    )
    mark.write_text(wanted)


def main() -> int:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("this changes the Python environment it runs in: only for a CI job")
    tree = Path(os.environ["RIVET_PROBE_TREE"])
    if os.environ.get("RIVET_PROBE_PG"):
        fresh_databases(os.environ["RIVET_PROBE_PG"])
    packages(tree, Path.cwd())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
