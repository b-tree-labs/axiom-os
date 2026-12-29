# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""An enclave reached over the network is named by URL prefix, and is judged like an enclave path (ADR-304 §5).

The URLs here are made up. The point is that moving an enclave from a mounted directory to a remote
location changes the config file and nothing else.

- EU-1: a URL under a ``[[urls]]`` prefix is an enclave; one outside, or on another host, is not.
- EU-2: spellings of one location agree: case, default port, user info, escapes, dot segments, query.
- EU-3: a prefix matches whole path segments, never a longer name that merely starts the same.
- EU-4: a ``file://`` URL is judged as its path, so either spelling of a mounted enclave counts.
- EU-5: a URL that cannot be read is judged the restrictive way; a bad config entry makes the node an enclave.
- EU-6: an audit reference names a URL by a keyed hash, and two spellings give one reference.
"""

from __future__ import annotations

import pytest

from axiom.llm import enclave


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path / "state"))
    enclave.reset_for_tests()
    yield
    enclave.reset_for_tests()


def _config(tmp_path, monkeypatch, text: str) -> None:
    cfg = tmp_path / "enclave.toml"
    cfg.write_text(text)
    monkeypatch.setenv("AXIOM_ENCLAVE_CONFIG", str(cfg))
    enclave.reset_for_tests()


URLS = '[[urls]]\nprefix = "https://store.example.test/enclave/project-a/"\n'


def test_a_url_under_a_prefix_is_an_enclave_and_others_are_not(tmp_path, monkeypatch):
    _config(tmp_path, monkeypatch, URLS)
    assert enclave.is_enclave_path("https://store.example.test/enclave/project-a/docs/run.inp")
    assert enclave.is_enclave_path("https://store.example.test/enclave/project-a")
    assert not enclave.is_enclave_path("https://store.example.test/enclave/project-b/x")
    assert not enclave.is_enclave_path("https://other.example.test/enclave/project-a/x")
    assert not enclave.is_enclave_path("/srv/some/local/file")


@pytest.mark.parametrize(
    "spelling",
    [
        "HTTPS://Store.Example.TEST/enclave/project-a/x",
        "https://store.example.test:443/enclave/project-a/x",
        "http://store.example.test/enclave/project-a/x",
        "https://user:pw@store.example.test/enclave/project-a/x",
        "https://store.example.test/enclave/project%2Da/x",
        "https://store.example.test/enclave/other/../project-a/x",
        "https://store.example.test/enclave/project-a/x?download=1#top",
        "https://store.example.test//enclave//project-a/x",
    ],
)
def test_spellings_of_one_location_agree(tmp_path, monkeypatch, spelling):
    _config(tmp_path, monkeypatch, URLS)
    assert enclave.is_enclave_path(spelling)


def test_a_prefix_matches_whole_segments(tmp_path, monkeypatch):
    _config(tmp_path, monkeypatch, URLS)
    assert not enclave.is_enclave_path("https://store.example.test/enclave/project-a-copy/x")
    assert not enclave.is_enclave_path("https://store.example.test/enclave/project-ab")


def test_a_file_url_is_judged_as_its_path(tmp_path, monkeypatch):
    root = tmp_path / "enc"
    root.mkdir()
    _config(tmp_path, monkeypatch, f'[[paths]]\npath = "{root}"\n')
    assert enclave.is_enclave_path(f"file://{root}/a/b.txt")
    assert enclave.is_enclave_path(f"file://localhost{root}/a/b.txt".replace("localhost", ""))
    assert not enclave.is_enclave_path(f"file://{tmp_path}/elsewhere/b.txt")


def test_a_url_that_cannot_be_read_is_judged_restrictively(tmp_path, monkeypatch):
    _config(tmp_path, monkeypatch, URLS)
    assert enclave.is_enclave_path("https:///no-host/enclave")
    # with no URL rules at all, a URL names nothing this node declared
    _config(tmp_path, monkeypatch, '[[paths]]\npath = "/srv/example"\n')
    assert not enclave.is_enclave_path("https:///no-host/enclave")


@pytest.mark.parametrize(
    "bad",
    [
        '[[urls]]\nnote = "no prefix"\n',
        '[[urls]]\nprefix = ""\n',
        '[[urls]]\nprefix = "store.example.test/no-scheme"\n',
        '[[urls]]\nprefix = "file:///srv/x"\n',
        'urls = "https://store.example.test/"\n',
    ],
)
def test_a_bad_url_entry_makes_the_node_an_enclave(tmp_path, monkeypatch, bad):
    _config(tmp_path, monkeypatch, bad)
    assert enclave.load().damaged
    assert enclave.node_declared()


def test_a_reference_names_a_url_by_hash_and_spellings_share_it(tmp_path, monkeypatch):
    _config(tmp_path, monkeypatch, URLS)
    a = enclave.path_ref("https://store.example.test/enclave/project-a/x")
    b = enclave.path_ref("HTTPS://STORE.example.test:443/enclave/./project-a/x?y=1")
    assert a == b and a.startswith("hpath:")
    assert "store.example.test" not in a
    assert a != enclave.path_ref("https://store.example.test/enclave/project-a/y")


# --- the connector lane: remote content lands labelled by where it came from ---------------------


def test_a_url_carried_through_a_path_is_still_a_url(tmp_path, monkeypatch):
    from pathlib import Path

    _config(tmp_path, monkeypatch, URLS)
    mangled = Path("https://store.example.test/enclave/project-a/x")  # becomes https:/store.example.test/...
    assert "//" not in str(mangled)
    assert enclave.is_enclave_path(mangled)
    assert not enclave.is_enclave_path(Path("https://store.example.test/enclave/project-b/x"))
    assert enclave.path_ref(mangled) == enclave.path_ref("https://store.example.test/enclave/project-a/x")
    # a drive letter is a drive, not a scheme
    assert not enclave.is_enclave_path("C:/Users/someone/file.txt")


class _Sink:
    def __init__(self):
        self.records: list[dict] = []

    def write_record(self, *, item, decision, tier, content_hash, fetched_at, access_labels=None):
        from pathlib import Path

        self.records.append({"item": item.item_id, "labels": access_labels})
        return Path("/dev/null")

    def write_content(self, *, content, content_hash):
        from pathlib import Path

        return Path("/dev/null")


def _item(item_id: str, *, path: str | None = None, url: str | None = None):
    from axiom.extensions.builtins.data_platform.contracts import FetchedItem

    return FetchedItem(
        source_name="s", item_id=item_id, display_name=item_id, content=b"canary text", content_type="text/plain",
        size=11, modified_at=None, etag=None, source_path=path, source_url=url,
    )


def _writer(labels):
    from axiom.extensions.builtins.data_platform.bronze.router import BronzeWriter
    from axiom.rag.ingest_router import Disposition

    sink = _Sink()
    return BronzeWriter(rules=[], sink=sink, default_disposition=Disposition.ALLOW, default_tier="rag-org",
                        access_labels=labels), sink


PUBLIC = {"access_tier": "public", "classification": "unclassified"}


def test_a_remote_item_from_an_enclave_url_lands_export_controlled(tmp_path, monkeypatch):
    _config(tmp_path, monkeypatch, URLS)
    w, sink = _writer(PUBLIC)
    inside = w.write(_item("in", url="https://store.example.test/enclave/project-a/docs/run.inp"))
    outside = w.write(_item("out", url="https://store.example.test/open/readme.txt"))
    assert inside.access_labels == {"access_tier": "export_controlled", "classification": "export_controlled"}
    assert outside.access_labels == PUBLIC  # a connector's own labels stand outside an enclave
    assert [r["labels"]["access_tier"] for r in sink.records] == ["export_controlled", "public"]


def test_either_origin_field_and_either_spelling_counts(tmp_path, monkeypatch):
    root = tmp_path / "enc"
    root.mkdir()
    _config(tmp_path, monkeypatch, URLS + f'[[paths]]\npath = "{root}"\n')
    w, _ = _writer(None)
    ec = {"access_tier": "export_controlled", "classification": "export_controlled"}
    assert w.write(_item("a", path="https://store.example.test/enclave/project-a/x")).access_labels == ec
    assert w.write(_item("b", path=str(root / "f.txt"))).access_labels == ec
    assert w.write(_item("c", url=f"file://{root}/f.txt")).access_labels == ec
    assert w.write(_item("d", path="plain/relative/path.txt")).access_labels is None
    assert w.write(_item("e")).access_labels is None  # no origin recorded: the connector's labels stand
