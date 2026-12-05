# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Schema cutovers that run only when an operator asks for them by name.

A cutover is a contracting change (a rename, a drop) that cannot ride the ordinary
expand-only upgrade (ADR-182): it needs writers stopped, a backup, a rehearsal and a
person's yes. Each lives in its own Alembic environment here, deliberately NOT in a
``migrations/`` directory, so no start-up, ``serve``, ``db migrate`` or store first-use
path ever discovers it (``axiom.infra.db.extensions_with_migrations`` scans only
``extensions/builtins/*/migrations/env.py``).
"""
