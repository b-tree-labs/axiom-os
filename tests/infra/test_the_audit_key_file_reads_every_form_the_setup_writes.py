# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The audit key file is read in every form an operator's file can take.

A node's key file is also something a person ``source``s into a shell, so it is often written
``export AXIOM_AUDIT_HMAC_KEY=...``. The reader accepted only a bare ``NAME=value`` line, found no
key in such a file, and a node that has its key looked as if it had none. With a controlled request
refused when no key resolves, that is a node that cannot serve.

- F-A1: a bare ``NAME=value`` line is read (as before).
- F-A2: an ``export NAME=value`` line is read.
- F-A3: quotes around the value are removed, with either form.
- F-A4: comments, blank lines and other variables are skipped; no ``NAME`` line is no key.
- F-A5: a file that other accounts can read is still not used.
"""

from __future__ import annotations

import os

import pytest

from axiom.infra import audit_log

_KEY = "k" * 40


@pytest.fixture
def key_file(tmp_path, monkeypatch):
    monkeypatch.delenv(audit_log.KEY_VARIABLE, raising=False)
    path = tmp_path / "audit-hmac-key.env"
    monkeypatch.setenv("AXIOM_AUDIT_HMAC_KEY_FILE", str(path))

    def write(text: str, mode: int = 0o600):
        path.write_text(text, encoding="utf-8")
        os.chmod(path, mode)

    return write


@pytest.mark.parametrize(
    "line",
    [
        f"AXIOM_AUDIT_HMAC_KEY={_KEY}",
        f"export AXIOM_AUDIT_HMAC_KEY={_KEY}",
        f"export   AXIOM_AUDIT_HMAC_KEY = {_KEY}",
        f'AXIOM_AUDIT_HMAC_KEY="{_KEY}"',
        f"export AXIOM_AUDIT_HMAC_KEY='{_KEY}'",
    ],
)
def test_f_a1_to_a3_every_form_of_the_line_is_read(key_file, line):
    key_file(f"# a comment\n\nOTHER=1\n{line}\n")
    assert audit_log.signing_key() == _KEY


def test_f_a4_no_key_line_is_no_key(key_file):
    key_file("# only a comment\nOTHER=1\nexport OTHER_KEY=abc\nAXIOM_AUDIT_HMAC_KEY_FILE_NOT=1\n")
    assert audit_log.signing_key() is None


def test_f_a5_a_file_other_accounts_can_read_is_still_not_used(key_file):
    key_file(f"export AXIOM_AUDIT_HMAC_KEY={_KEY}\n", mode=0o644)
    assert audit_log.signing_key() is None
