# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""OCR fork for the PDF extraction pipeline.

The DP-1 stand-up exposed the gap: scanned PDFs (Shayan's CRISP
Literature folder) yield zero text from ``pdftotext`` + ``pypdf`` and
then drop out of the corpus silently. ``looks_like_scanned_pdf`` +
:func:`extract_pdf_with_ocr_fallback` close that path.

This module owns the *fallback shape* (detection + dispatch). The
actual OCR backend is injectable via an :class:`OcrEngine` callable
— the default :class:`TesseractEngine` lazily imports pytesseract +
pypdfium2 so the rest of the RAG layer doesn't depend on them.

OcrResult carries the provenance fields that survive into bronze and
silver:

- ``engine`` — e.g. ``tesseract``, ``mineru``, ``aws-textract``
- ``page_count`` — rasterized page count
- ``confidence`` — engine-reported per-document confidence (0.0–1.0)

Silver-tier de-quarantine / re-screen will read these to decide
whether to elevate OCR'd content into served tiers.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

log = logging.getLogger(__name__)


# Threshold below which we treat the native-extracted text as
# essentially empty and try OCR. Tunable; lit on tonight's CRISP
# Literature sample — pdftotext on scanned 1970s reactor reports
# typically leaks <50 chars of stray glyphs.
_NEAR_EMPTY_CHARS = 100


@dataclass(frozen=True)
class OcrResult:
    """One pass of OCR over one document.

    ``engine`` is the literal value 'native' when the native extractor
    succeeded; otherwise the OCR engine's name.
    """

    text: str
    engine: str
    page_count: int
    confidence: float


class OcrEngine(Protocol):
    """Callable that runs OCR on a PDF file and returns the result."""

    def __call__(self, pdf_path: Path) -> OcrResult: ...


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


def looks_like_scanned_pdf(native_text: str | None) -> bool:
    """Heuristic: did the native extractor produce real text?

    Returns ``True`` if the text is empty or short enough that OCR is
    likely worthwhile. ``False`` if native extraction already produced
    a substantial body of text.
    """
    if not native_text:
        return True
    return len(native_text.strip()) < _NEAR_EMPTY_CHARS


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def extract_pdf_with_ocr_fallback(
    pdf_path: Path,
    *,
    native_extract: Callable[[Path], str | None],
    ocr_engine: OcrEngine | None,
) -> OcrResult | None:
    """Extract text from a PDF, falling back to OCR when native is empty.

    Order:
    1. Run ``native_extract(pdf_path)``. If it yields substantial text
       (``looks_like_scanned_pdf`` is False), wrap in OcrResult with
       ``engine="native"`` and return.
    2. Otherwise, if ``ocr_engine`` is provided, run it. Return its
       OcrResult.
    3. If OCR returns empty text or no engine is available, return
       ``None``.
    """
    native = native_extract(pdf_path)
    if not looks_like_scanned_pdf(native):
        assert native is not None  # type narrowing
        return OcrResult(
            text=native,
            engine="native",
            page_count=0,  # unknown to native path
            confidence=1.0,
        )

    # A short text layer (a one-line memo, a form) is short, not scanned: when
    # OCR is off or finds nothing, the text the PDF carries is still the answer.
    kept = (
        OcrResult(text=native, engine="native", page_count=0, confidence=1.0)
        if native and native.strip()
        else None
    )
    if ocr_engine is None:
        return kept

    try:
        result = ocr_engine(pdf_path)
    except Exception as exc:  # noqa: BLE001
        log.warning("OCR engine failed on %s: %s", pdf_path, exc)
        return kept

    if not result.text.strip():
        return kept
    return result


# ---------------------------------------------------------------------------
# Default Tesseract engine (lazy-imported)
# ---------------------------------------------------------------------------


class TesseractEngine:
    """Default OCR backend — tesseract via pytesseract, pages rendered
    by pypdfium2.

    Lazy-imports both libraries so importing :mod:`axiom.rag.ocr` is
    cheap and doesn't require tesseract on the system. Construction is
    free; the imports happen on first call.

    Suitable for the laptop tier. For batch-tier OCR (cluster, large
    corpora), wrap a different engine into the same Protocol — the
    extractor doesn't care.
    """

    def __init__(self, *, dpi: int = 200) -> None:
        self.dpi = dpi

    def __call__(self, pdf_path: Path) -> OcrResult:
        try:
            import pypdfium2 as pdfium
            import pytesseract
        except ImportError as exc:  # pragma: no cover — env guard
            raise RuntimeError(
                "OCR fallback requires `pypdfium2` and `pytesseract`. "
                "Install with: pip install pypdfium2 pytesseract"
            ) from exc

        pdf = pdfium.PdfDocument(str(pdf_path))
        try:
            pages: list[str] = []
            confidences: list[float] = []
            for page in pdf:
                # Render at DPI and OCR
                pil = page.render(scale=self.dpi / 72).to_pil()
                # image_to_data yields per-word confidences;
                # average them for a per-page number.
                data = pytesseract.image_to_data(
                    pil, output_type=pytesseract.Output.DICT,
                )
                words = [
                    w for w, c in zip(data.get("text", []), data.get("conf", []))
                    if w.strip() and _safe_float(c) > 0
                ]
                pages.append(" ".join(words))
                conf_vals = [_safe_float(c) for c in data.get("conf", [])
                             if _safe_float(c) > 0]
                if conf_vals:
                    confidences.append(sum(conf_vals) / len(conf_vals) / 100.0)
            text = "\n\n".join(pages)
            overall = sum(confidences) / len(confidences) if confidences else 0.0
            return OcrResult(
                text=text,
                engine="tesseract",
                page_count=len(pdf),
                confidence=overall,
            )
        finally:
            pdf.close()


def _safe_float(x: object) -> float:
    try:
        return float(x)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def ocr_provenance_extra(result: OcrResult | None) -> dict[str, str]:
    """Map an :class:`OcrResult` into the ``FetchedItem.extra`` shape.

    The bronze writer preserves ``FetchedItem.extra`` verbatim in the
    sidecar manifest, so any source-specific provenance carries to
    silver without a schema change. This helper formats OCR
    provenance into that dict:

    - ``extracted_by`` — ``native`` / ``<engine>`` / ``failed``
    - ``ocr_engine`` — only present when OCR was used
    - ``ocr_page_count`` — string, only when OCR was used
    - ``ocr_confidence`` — string, three decimals, only when OCR was used

    Silver-tier de-quarantine reads these fields to decide whether to
    elevate an OCR'd document into served tiers (a low-confidence
    scan may need human review before promotion).
    """
    if result is None:
        return {"extracted_by": "failed"}
    if result.engine == "native":
        return {"extracted_by": "native"}
    return {
        "extracted_by": result.engine,
        "ocr_engine": result.engine,
        "ocr_page_count": str(result.page_count),
        "ocr_confidence": f"{result.confidence:.3f}",
    }


# ---------------------------------------------------------------------------
# The words in a picture (a figure, a scan, a photo of a whiteboard)
# ---------------------------------------------------------------------------
#
# No model is involved: this is the reading that always runs. The engine is
# whatever the machine has, chosen by ``AXIOM_OCR_ENGINE``:
#
#   auto          tesseract on PATH, else the macOS text recogniser (Vision), else none
#   tesseract     tesseract only
#   macos-vision  the macOS recogniser only
#   off           never read
#
# Nothing here installs anything. With no engine the reading is empty and its
# ``reason`` says what to install, which the caller shows the person.


@dataclass(frozen=True)
class ImageWords:
    """The words read from one picture, line by line, and how they were read."""

    text: str
    engine: str
    confidence: float = 0.0
    #: Why ``text`` is empty, in words a person can act on ("no OCR engine on this node: ...").
    reason: str = ""


_IMAGE_OCR: Callable[[Path], ImageWords] | None = None

_INSTALL_HINT = "install tesseract (brew install tesseract, apt install tesseract-ocr) to read the words in images"


def set_image_ocr(engine: Callable[[Path], ImageWords] | None) -> None:
    """Replace the engine choice with ``engine`` (a host's own, a test's stand-in); ``None`` restores it."""
    global _IMAGE_OCR
    _IMAGE_OCR = engine


def _tesseract_words(exe: str, path: Path) -> ImageWords:
    # psm 11: sparse text, the layout of a chart (titles, ticks, legends) rather than a page of prose.
    done = subprocess.run(  # noqa: S603 - a fixed argv, the engine found on PATH
        [exe, str(path), "stdout", "--psm", "11", "tsv"], capture_output=True, text=True, timeout=120, check=False,
    )
    if done.returncode != 0:
        return ImageWords("", "tesseract", reason=f"tesseract could not read it: {(done.stderr or '').strip()[:300]}")
    lines: dict[tuple[str, str, str, str], list[str]] = {}
    confs: list[float] = []
    for row in done.stdout.splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) < 12 or cols[0] != "5" or not cols[11].strip():
            continue
        conf = _safe_float(cols[10])
        if conf < 0:
            continue
        lines.setdefault((cols[1], cols[2], cols[3], cols[4]), []).append(cols[11].strip())
        confs.append(conf)
    text = "\n".join(" ".join(words) for words in lines.values())
    return ImageWords(text, "tesseract", sum(confs) / len(confs) / 100.0 if confs else 0.0,
                      reason="" if text else "tesseract found no words in it")


_VISION_SWIFT = r"""
import Foundation
import Vision
let url = URL(fileURLWithPath: CommandLine.arguments[1])
let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.usesLanguageCorrection = false
try VNImageRequestHandler(url: url, options: [:]).perform([request])
for o in (request.results ?? []) {
    if let c = o.topCandidates(1).first {
        print(String(format: "%.3f\t%.4f\t%.4f\t", c.confidence, o.boundingBox.minX, o.boundingBox.maxY) + c.string)
    }
}
"""


def _vision_helper() -> Path | None:
    """The macOS recogniser, compiled once from the source above into the state directory."""
    import hashlib

    swiftc = shutil.which("swiftc")
    if swiftc is None:
        return None
    from axiom.infra.paths import get_user_state_dir

    digest = hashlib.sha256(_VISION_SWIFT.encode()).hexdigest()[:12]
    folder = get_user_state_dir() / "ocr"
    exe = folder / f"vision-ocr-{digest}"
    if exe.exists():
        return exe
    folder.mkdir(parents=True, exist_ok=True)
    src = folder / f"vision-ocr-{digest}.swift"
    src.write_text(_VISION_SWIFT, encoding="utf-8")
    done = subprocess.run([swiftc, "-O", str(src), "-o", str(exe)],  # noqa: S603 - fixed argv
                          capture_output=True, text=True, timeout=300, check=False)
    if done.returncode != 0 or not exe.exists():
        log.warning("ocr: compiling the macOS text recogniser failed: %s", (done.stderr or "")[:300])
        return None
    return exe


def _vision_words(path: Path) -> ImageWords:
    exe = _vision_helper()
    if exe is None:
        return ImageWords("", "macos-vision", reason="the macOS text recogniser needs the Swift compiler (xcode-select --install)")
    done = subprocess.run([str(exe), str(path)], capture_output=True, text=True, timeout=120, check=False)  # noqa: S603
    if done.returncode != 0:
        return ImageWords("", "macos-vision", reason=f"the macOS text recogniser could not read it: {(done.stderr or '').strip()[:300]}")
    rows = []
    for line in done.stdout.splitlines():
        cols = line.split("\t", 3)
        if len(cols) == 4 and cols[3].strip():
            rows.append((_safe_float(cols[0]), _safe_float(cols[1]), _safe_float(cols[2]), cols[3].strip()))
    # Reading order: top to bottom (Vision's y grows upward), then left to right.
    rows.sort(key=lambda r: (-round(r[2], 2), r[1]))
    text = "\n".join(r[3] for r in rows)
    conf = sum(r[0] for r in rows) / len(rows) if rows else 0.0
    return ImageWords(text, "macos-vision", conf, reason="" if text else "the macOS text recogniser found no words in it")


def read_image_words(path: Path) -> ImageWords:
    """The words in the picture at ``path``. Never raises: a failure is an empty reading with its reason."""
    path = Path(path)
    try:
        if _IMAGE_OCR is not None:
            return _IMAGE_OCR(path)
        choice = (os.environ.get("AXIOM_OCR_ENGINE") or "auto").strip().lower()
        if choice == "off":
            return ImageWords("", "", reason="reading the words in images is turned off on this node (AXIOM_OCR_ENGINE=off)")
        if choice in ("auto", "tesseract"):
            exe = shutil.which("tesseract")
            if exe:
                return _tesseract_words(exe, path)
            if choice == "tesseract":
                return ImageWords("", "tesseract", reason=f"tesseract is not installed on this node; {_INSTALL_HINT}")
        if choice in ("auto", "macos-vision") and sys.platform == "darwin":
            return _vision_words(path)
        if choice == "macos-vision":
            return ImageWords("", "macos-vision", reason="the macOS text recogniser runs only on macOS")
        return ImageWords("", "", reason=f"no OCR engine on this node; {_INSTALL_HINT}")
    except Exception as exc:  # noqa: BLE001 - a picture that cannot be read is still filed
        log.warning("ocr: reading %s failed: %s", path.name, exc)
        return ImageWords("", "", reason=f"reading the words failed: {type(exc).__name__}: {exc}"[:300])


__all__ = [
    "ImageWords",
    "OcrResult",
    "OcrEngine",
    "TesseractEngine",
    "looks_like_scanned_pdf",
    "extract_pdf_with_ocr_fallback",
    "ocr_provenance_extra",
    "read_image_words",
    "set_image_ocr",
]
