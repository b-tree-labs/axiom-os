# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""IMG-A1 (the OCR half): reading the words in a picture needs no model, picks what the machine has, and
says plainly when nothing can read them.

Tesseract is looked up on ``PATH`` and never installed; on macOS the system's own text recogniser is the
fallback. Neither runs here: the engines are stood in for, so the suite never depends on what this
machine happens to have.
"""

from __future__ import annotations

import subprocess

import pytest

from axiom.rag import ocr

TSV = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
    "5\t1\t1\t1\t1\t1\t0\t0\t10\t10\t96\tFlow\n"
    "5\t1\t1\t1\t1\t2\t0\t0\t10\t10\t90\tvs\n"
    "5\t1\t1\t1\t1\t3\t0\t0\t10\t10\t93\ttime\n"
    "5\t1\t1\t1\t2\t1\t0\t0\t10\t10\t80\t42.5\n"
    "5\t1\t1\t1\t2\t2\t0\t0\t10\t10\t81\tkW\n"
    "5\t1\t1\t1\t2\t3\t0\t0\t10\t10\t-1\t\n"
)


@pytest.fixture(autouse=True)
def _no_seam():
    ocr.set_image_ocr(None)
    yield
    ocr.set_image_ocr(None)


def _png(tmp_path):
    from PIL import Image

    p = tmp_path / "chart.png"
    Image.new("RGB", (40, 20), "white").save(p)
    return p


def test_off_reads_nothing_and_says_so(tmp_path, monkeypatch):
    monkeypatch.setenv("AXIOM_OCR_ENGINE", "off")
    words = ocr.read_image_words(_png(tmp_path))
    assert words.text == "" and words.engine == ""
    assert "turned off" in words.reason


def test_with_no_engine_on_the_machine_it_names_what_to_install(tmp_path, monkeypatch):
    monkeypatch.setenv("AXIOM_OCR_ENGINE", "auto")
    monkeypatch.setattr(ocr.shutil, "which", lambda name: None)
    monkeypatch.setattr(ocr.sys, "platform", "linux")
    words = ocr.read_image_words(_png(tmp_path))
    assert words.text == ""
    assert "no OCR engine" in words.reason and "tesseract" in words.reason


def test_tesseract_on_the_path_reads_lines_with_a_confidence(tmp_path, monkeypatch):
    monkeypatch.setenv("AXIOM_OCR_ENGINE", "auto")
    monkeypatch.setattr(ocr.shutil, "which", lambda name: "/usr/bin/tesseract" if name == "tesseract" else None)
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout=TSV, stderr="")

    monkeypatch.setattr(ocr.subprocess, "run", run)
    words = ocr.read_image_words(_png(tmp_path))
    assert seen["cmd"][0] == "/usr/bin/tesseract"
    assert words.engine == "tesseract"
    assert words.text == "Flow vs time\n42.5 kW"
    assert words.confidence == pytest.approx((96 + 90 + 93 + 80 + 81) / 5 / 100)


def test_an_engine_that_fails_is_a_reason_not_an_exception(tmp_path, monkeypatch):
    monkeypatch.setenv("AXIOM_OCR_ENGINE", "tesseract")
    monkeypatch.setattr(ocr.shutil, "which", lambda name: "/usr/bin/tesseract")
    monkeypatch.setattr(ocr.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="cannot read"))
    words = ocr.read_image_words(_png(tmp_path))
    assert words.text == "" and words.engine == "tesseract"
    assert "cannot read" in words.reason


def test_a_named_engine_that_is_not_installed_is_not_swapped_for_another(tmp_path, monkeypatch):
    monkeypatch.setenv("AXIOM_OCR_ENGINE", "tesseract")
    monkeypatch.setattr(ocr.shutil, "which", lambda name: None)
    words = ocr.read_image_words(_png(tmp_path))
    assert words.text == "" and "tesseract" in words.reason


def test_a_host_supplies_its_own_engine(tmp_path):
    ocr.set_image_ocr(lambda path: ocr.ImageWords(text="hello", engine="stub", confidence=1.0))
    assert ocr.read_image_words(_png(tmp_path)).text == "hello"
