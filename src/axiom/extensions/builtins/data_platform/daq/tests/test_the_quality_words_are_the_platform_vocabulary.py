# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The timeline's quality words are ADR-132's closed vocabulary, defined once by the platform.

The timeline carries a local copy because it may import nothing else; this test is
what stops the copy drifting from the canonical definitions.
"""

from __future__ import annotations

import axiom.extensions.builtins.data_platform.daq.timeline as timeline


def test_the_quality_words_are_the_platform_vocabulary():
    from axiom.extensions.builtins.data_platform import company
    from axiom.observation import QUALITIES

    assert timeline.QUALITY == tuple(QUALITIES) == tuple(company.QUALITY)
