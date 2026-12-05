"""Read any supported document (digital PDF, scanned PDF, image, multi-page TIFF) into positioned lines."""
from __future__ import annotations

from hashlib import sha256
from io import BytesIO
from math import sqrt
from threading import RLock
from time import perf_counter

from PIL import Image, UnidentifiedImageError

from . import imaging
from .config import LIMITS, Limits
from .layout import rows_from_words
from .ocr import OcrBackend, get_backend
from .security import sniff
from .types import IngestionError, PageResult, RawDocument, Word

try:  # PyMuPDF >= 1.24 exposes `pymupdf`; older builds only `fitz`.
    import pymupdf
except ImportError:  # pragma: no cover
    import fitz as pymupdf  # type: ignore

Image.MAX_IMAGE_PIXELS = LIMITS.SI_MAX_PIXELS
WHITE = 0xF5F5F5
PDF_LOCK = RLock()  # PyMuPDF is not thread safe. OCR runs outside this lock.


def _quality(words: list[Word]) -> float:
    chars = sum(len(w.text) for w in words)
    return sum(w.conf * len(w.text) for w in words) / chars if chars else 0.0


def _score(words: list[Word]) -> float:
    return _quality(words) * sqrt(len(words))


def ocr_image(image: Image.Image, number: int, backend: OcrBackend, limits: Limits) -> PageResult:
    """Try preprocessing variants, then orientations, and keep the reading with the best evidence."""
    best = None  # (score, words, size, variant, rotation)

    def attempt(img: Image.Image, variant: str, rotation: int, psm: int = 6):
        nonlocal best
        try:
            words = backend.words(img, psm)
        except Exception:  # one failed attempt (timeout, engine fault) must not lose the other variants
            words = []
        if words and (best is None or _score(words) > best[0]):
            best = (_score(words), words, img.size, variant if psm == 6 else f"{variant}/psm{psm}", rotation)
        return _quality(words)

    first = None
    for name, img in imaging.variants(image):
        first = first or img
        if attempt(img, name, 0) >= limits.SI_OCR_ACCEPT_CONF:
            break
    if best is None or _quality(best[1]) < limits.SI_OCR_ACCEPT_CONF:
        # Mixed layouts read better as automatic columns; sideways or inverted scans need rotation.
        attempt(first, "contrast", 0, psm=4)
        for angle in (90, 180, 270):
            attempt(first.rotate(angle, expand=True, fillcolor=255), "contrast", angle)
    if best is None:
        return PageResult(number, "ocr", [], 0.0, warnings=["blank_or_unreadable_page"])
    _, words, (width, height), variant, rotation = best
    lines = rows_from_words(words, number, width, height)
    confidence = round(_quality(words), 3)
    page = PageResult(number, "ocr", lines, confidence, float(width), float(height), rotation, variant)
    if confidence < limits.SI_MIN_PAGE_CONF:
        page.warnings.append("low_ocr_confidence")
    if rotation:
        page.warnings.append(f"page_rotated_{rotation}")
    return page


def _on_light_background(page, box) -> bool:
    """White text is invisible only on a light background. Table headers print white on a dark band."""
    try:
        clip = box & page.rect
        if clip.is_empty:
            return True
        pix = page.get_pixmap(clip=clip, dpi=72, alpha=False)
        return min(pix.samples) >= 200
    except Exception:
        return True  # cannot prove it is visible, so treat it as hidden


def _hidden_rects(page) -> tuple[list, list[str]]:
    """Spans a person cannot see (white, microscopic, transparent or off-page). They are removed from the
    text and reported, because they are the usual carrier for document-borne instructions."""
    rects, findings = [], []
    bounds = page.rect
    for block in page.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT).get("blocks", []):
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                text = span.get("text", "").strip()
                if not text:
                    continue
                color = span.get("color", 0)
                r, g, b = (color >> 16) & 255, (color >> 8) & 255, color & 255
                box = pymupdf.Rect(span["bbox"])
                reasons = []
                if min(r, g, b) >= (WHITE & 255) and _on_light_background(page, box):
                    reasons.append("white text")
                if span.get("size", 12) < 2.0:
                    reasons.append("microscopic text")
                if span.get("alpha", 255) == 0:
                    reasons.append("transparent text")
                if not box.intersects(bounds + (-2, -2, 2, 2)):
                    reasons.append("text outside the page")
                if reasons:
                    rects.append(box)
                    findings.append(f"{', '.join(reasons)}: {text[:80]}")
    return rects, findings


def _image_coverage(page) -> float:
    area = page.rect.width * page.rect.height
    if not area:
        return 0.0
    covered = 0.0
    for info in page.get_image_info():
        box = pymupdf.Rect(info["bbox"]) & page.rect
        covered += max(box.width, 0) * max(box.height, 0)
    return min(covered / area, 1.0)


def _text_is_sound(words: list[tuple], limits: Limits) -> bool:
    text = "".join(w[4] for w in words)
    if len(text) < limits.SI_MIN_TEXT_CHARS:
        return False
    good = sum(c.isalnum() or c in "$.,:-/#%&()|'\"" for c in text)
    return good / len(text) >= 0.85 and "�" not in text


def _read_pdf(data: bytes, backend, limits: Limits, doc: RawDocument) -> None:
    with PDF_LOCK:
        try:
            pdf = pymupdf.open(stream=data, filetype="pdf")
        except Exception as exc:
            raise IngestionError("CORRUPT", "The PDF could not be opened.") from exc
        try:
            if pdf.needs_pass or pdf.is_encrypted:
                raise IngestionError("ENCRYPTED", "Encrypted or password-protected PDFs cannot be read.")
            if pdf.page_count == 0:
                raise IngestionError("CORRUPT", "The PDF has no pages.")
            if pdf.page_count > limits.SI_MAX_PAGES:
                raise IngestionError("PAGE_LIMIT", f"The PDF has {pdf.page_count} pages. The limit is {limits.SI_MAX_PAGES}.")
            staged = [_stage_page(pdf, i, backend, limits, doc) for i in range(pdf.page_count)]
        finally:
            pdf.close()
    for number, text_page, picture, size in staged:
        result = text_page
        if picture is not None:
            scanned = ocr_image(picture, number, backend, limits)
            if text_page is None or scanned.confidence >= limits.SI_MIN_PAGE_CONF:
                result = scanned
        if result is None:
            result = PageResult(number, "ocr_unavailable", [], 0.0, size[0], size[1],
                                warnings=["ocr_unavailable_for_scanned_page"])
        doc.pages.append(result)


def _stage_page(pdf, index: int, backend, limits: Limits, doc: RawDocument):
    """Under the PDF lock: pull the text layer and, if the page needs OCR, rasterise it."""
    number = index + 1
    try:
        page = pdf[index]
        size = (page.rect.width, page.rect.height)
        rects, findings = _hidden_rects(page)
        doc.hidden_text.extend(findings)
        words = [w for w in page.get_text("words")
                 if not any(r.contains(pymupdf.Point((w[0] + w[2]) / 2, (w[1] + w[3]) / 2)) for r in rects)]
        sound = _text_is_sound(words, limits)
        text_page = None
        if sound:
            text_page = PageResult(number, "pdf_text", rows_from_words(
                [Word(w[4], (w[0], w[1], w[2], w[3]), 1.0) for w in words], number, size[0], size[1]), 1.0, *size)
        picture = None
        if (not sound or _image_coverage(page) >= 0.6) and backend is not None:
            dpi = int(min(limits.SI_OCR_DPI, sqrt(limits.SI_MAX_PIXELS / (size[0] * size[1])) * 72))
            pix = page.get_pixmap(dpi=max(dpi, 72), alpha=False)
            picture = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        return number, text_page, picture, size
    except Exception as exc:
        broken = PageResult(number, "ocr", [], 0.0, warnings=[f"page_unreadable:{type(exc).__name__}"])
        return number, broken, None, (0.0, 0.0)


def _read_image(data: bytes, backend, limits: Limits, doc: RawDocument) -> None:
    try:
        with Image.open(BytesIO(data)) as picture:
            frames = getattr(picture, "n_frames", 1)
            if frames > limits.SI_MAX_PAGES:
                raise IngestionError("PAGE_LIMIT", f"The image has {frames} frames. The limit is {limits.SI_MAX_PAGES}.")
            for number in range(1, frames + 1):
                picture.seek(number - 1)
                if picture.width * picture.height > limits.SI_MAX_PIXELS:
                    raise IngestionError("IMAGE_TOO_LARGE", "The image exceeds the pixel limit.")
                frame = picture.copy()
                frame.load()
                if backend is None:
                    doc.pages.append(PageResult(number, "ocr_unavailable", [], 0.0,
                                                warnings=["ocr_unavailable_for_scanned_page"]))
                else:
                    doc.pages.append(ocr_image(frame, number, backend, limits))
    except IngestionError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError, SyntaxError, EOFError) as exc:
        raise IngestionError("CORRUPT", "The image could not be decoded.") from exc


def read_document(data: bytes, limits: Limits = LIMITS, backend: OcrBackend | None | str = "auto") -> RawDocument:
    """Content-sniff, validate and read one document. Raises IngestionError for files that cannot be read."""
    started = perf_counter()
    if not data:
        raise IngestionError("EMPTY", "The file is empty.")
    if len(data) > limits.SI_MAX_FILE_BYTES:
        raise IngestionError("FILE_TOO_LARGE", f"The file exceeds the {limits.SI_MAX_FILE_BYTES // (1024 * 1024)} MiB limit.")
    kind = sniff(data)
    backend = get_backend() if backend == "auto" else backend
    doc = RawDocument(sha256(data).hexdigest(), len(data), kind, ocr_backend=backend.name if backend else None)
    (_read_pdf if kind == "pdf" else _read_image)(data, backend, limits, doc)
    for page in doc.pages:
        doc.warnings.extend(f"page {page.number}: {w}" for w in page.warnings)
    if not doc.lines:
        doc.warnings.append("no_readable_text")
    doc.elapsed_ms = round((perf_counter() - started) * 1000)
    return doc
