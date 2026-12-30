# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The core kinds this build ships. Importing this module registers them with :mod:`.sources`.

Slice order (owner, 2026-12-01; vocabulary locked): the LLM endpoint kind, then the execution
target kind workloads place onto (ADR-297 D4), then trained model, estimator, input model and
physics model. :data:`kinds.CORE_KIND` covers a record with only its record type's core fields.
"""

from __future__ import annotations

# Importing registers: axiom:llm-endpoint and its legacy:llm-config source; the site registry's store.
from . import llm_endpoint, store  # noqa: F401
