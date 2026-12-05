# Copyright (c) 2026 The University of Texas at Austin
# SPDX-License-Identifier: Apache-2.0

"""connect extension skills — connector.* operations over the Registry Fabric."""

from __future__ import annotations


def bind(registry) -> None:
    """Register connect skills, including the mail connector."""
    from axiom.extensions.builtins.connect.mail.skills import bind as bind_mail

    bind_mail(registry)
