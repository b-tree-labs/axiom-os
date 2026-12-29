# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Two requests that bind the sources at the same moment register each one once.

The check for "already registered" and the registration were separate steps, so
the first two requests after a start could both pass the check, and the second
was refused with "source ... is already registered".
"""

from __future__ import annotations

import logging
import threading
import time

from axiom.extensions.builtins.receipts import sources


def test_concurrent_binds_register_each_source_once(monkeypatch, caplog):
    from axiom.extensions.builtins.attest import oversight

    sources.reset_registry()
    gate = threading.Barrier(4)

    def slow_register(register, names):
        # Every caller sees the same "not yet registered" answer before any registers.
        missing = "example_log" not in names
        time.sleep(0.05)
        if missing:
            register("example_log", "an example log", lambda *, sites=None, now=None: [])

    monkeypatch.setattr(oversight, "register_sources", slow_register)

    def bind():
        gate.wait()
        sources.bind_extension_sources()

    try:
        with caplog.at_level(logging.WARNING):
            threads = [threading.Thread(target=bind) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        assert sources.registry().names().count("example_log") == 1
        assert not [r for r in caplog.records if "were not registered" in r.getMessage()]
    finally:
        sources.reset_registry()
