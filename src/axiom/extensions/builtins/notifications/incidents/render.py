# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The incident stage's writer (ADR-249 D4; the HERALD quality PRD §7.6, D8).

The stage looks here for ``render_incident``. The writer was built in
``alerts/render.py`` against the earlier alert model, whose incident has the same
fields, so the stage's import failed and every message came from the fallback
template with no link. This module is the one place the stage imports from; the
writer stays where it is until the alert model is folded into ``Cause``.
"""

from __future__ import annotations

from axiom.extensions.builtins.notifications.alerts.render import (
    action_links,
    incident_url,
    render_incident,
)

__all__ = ["action_links", "incident_url", "render_incident"]
