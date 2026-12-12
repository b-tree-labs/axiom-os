# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The derive tests run against the same real TimescaleDB as the conform tests."""

from axiom.extensions.builtins.data_platform.conformance.tests.conftest import (  # noqa: F401
    timescale_dsn,
)

# One environment for every derive test: conform, the change feed and a small detector.
from .test_transforms_derive_from_the_change_feed import env  # noqa: E402, F401
