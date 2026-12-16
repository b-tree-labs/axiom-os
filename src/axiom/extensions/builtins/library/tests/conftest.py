# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The library's test fixtures, shared: a SQLite catalog and store, a bronze directory, a client."""

import pytest

from axiom.extensions.builtins.library.tests.test_library_upload import (  # noqa: F401
    client,
    library,
)


@pytest.fixture(autouse=True)
def _images_are_read_only_where_a_test_says(monkeypatch):
    """No test reads a picture with this machine's OCR engine or asks a configured model about it.

    A test that is about reading images stands in for both (``test_image_reading``).
    """
    from axiom.extensions.builtins.library.extract import image_reading

    monkeypatch.setenv("AXIOM_OCR_ENGINE", "off")
    image_reading.set_gateway_factory(lambda: None)
    yield
    image_reading.set_gateway_factory(None)
