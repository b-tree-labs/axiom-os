# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""What the instrument kinds share (ADR-275 D8, spec-instrument §What the kinds share).

A library a kind uses, not part of the ``InstrumentKind`` contract. It holds code, not
data: each kind binds it to its own names and runs it under ``<state>/<kind>/``.

* ``events``: ``TriggerEvent``, the one shape every kind's triggers emit;
* ``triggers``: attachment, ``BaseTrigger`` and gated discovery for a ``TriggerFamily``;
* ``ledger``: an event journal per instrument;
* ``state``: an instrument's claim, started mark, verify record, snapshots, reload
  requests, open episodes and log;
* ``control``: starting and stopping a kind's capture process;
* ``boot``: a kind's boot unit;
* ``ladder``: the diagnose ladder;
* ``backoff``: the reconnect back-off.

Importing this package imports none of them.
"""
