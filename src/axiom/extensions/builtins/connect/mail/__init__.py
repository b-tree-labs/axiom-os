# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""One mail connector for every provider (ADR-303).

HERALD's send-only email providers stay on the notification channel.
This package does not register itself as one of them.
"""

from axiom.extensions.builtins.connect.mail.context import (
    CONTEXT_KINDS,
    ContextAssembler,
    ContextClosed,
    ContextFragment,
    ContextProvenance,
    ContextProvider,
    ContextRequest,
)
from axiom.extensions.builtins.connect.mail.exchange import ExchangeMailAdapter
from axiom.extensions.builtins.connect.mail.gmail import GmailMailAdapter
from axiom.extensions.builtins.connect.mail.graph import GraphMailAdapter
from axiom.extensions.builtins.connect.mail.memory import MemoryMailConnector
from axiom.extensions.builtins.connect.mail.model import (
    RECOMMENDED_SPLIT,
    SCOPES,
    Grants,
    MailAccount,
    MailConnector,
    MailItem,
    MailResult,
)
from axiom.extensions.builtins.connect.mail.service import MailService

__all__ = [
    "CONTEXT_KINDS",
    "RECOMMENDED_SPLIT",
    "SCOPES",
    "ContextAssembler",
    "ContextClosed",
    "ContextFragment",
    "ContextProvenance",
    "ContextProvider",
    "ContextRequest",
    "ExchangeMailAdapter",
    "GmailMailAdapter",
    "Grants",
    "GraphMailAdapter",
    "MailAccount",
    "MailConnector",
    "MailItem",
    "MailResult",
    "MailService",
    "MemoryMailConnector",
]
