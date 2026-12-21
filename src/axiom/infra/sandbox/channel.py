# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The node's name for the one channel (ADR-20261207-1637 D4).

The wire is defined once, in ``axiom_guest.channel``, because the guest must be able to
import it with nothing else installed. The node uses the same code through this module.
"""

from axiom_guest.channel import (
    BUDGET_EXCEEDED,
    DEFAULT_MAX_FRAME_BYTES,
    HELLO,
    INTERNAL_ERROR,
    INVALID_REQUEST,
    METHOD_NOT_OFFERED,
    PROTOCOL,
    Channel,
    ChannelClosed,
    ChannelError,
    ChannelTimeout,
    FrameTooLarge,
    Offered,
    Payload,
    ProtocolMismatch,
    Refuse,
    RemoteError,
)

__all__ = [
    "BUDGET_EXCEEDED",
    "DEFAULT_MAX_FRAME_BYTES",
    "HELLO",
    "INTERNAL_ERROR",
    "INVALID_REQUEST",
    "METHOD_NOT_OFFERED",
    "PROTOCOL",
    "Channel",
    "ChannelClosed",
    "ChannelError",
    "ChannelTimeout",
    "FrameTooLarge",
    "Offered",
    "Payload",
    "ProtocolMismatch",
    "Refuse",
    "RemoteError",
]
