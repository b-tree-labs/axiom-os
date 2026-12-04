# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The vault container `vault setup` starts."""

from __future__ import annotations


def test_the_vault_image_is_pinned_to_a_version_and_digest():
    """The container holds every credential; `latest` would run whatever was published last."""
    from axiom.extensions.builtins.secrets import vault_setup

    name, _, digest = vault_setup.IMAGE.partition("@")
    assert not name.endswith(":latest") and ":" in name
    assert digest.startswith("sha256:") and len(digest) == len("sha256:") + 64


def test_the_pin_never_moves_back_past_what_installs_already_run():
    """Installs before the pin ran `latest` (2.7.3 then): an older image could not read their data."""
    from axiom.extensions.builtins.secrets import vault_setup

    version = vault_setup.IMAGE.partition("@")[0].rpartition(":")[2]
    assert tuple(int(p) for p in version.split(".")) >= (2, 7, 3)
