"""Built-in document reader (fallback): PDF text layer first, Tesseract OCR for scanned pages.

The ingestion owners' module replaces this automatically when it lands (see pipeline.plugins).
"""
from __future__ import annotations

import hashlib
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import pdfplumber

MIN_TEXT_CHARS = 50          # below this the page is treated as a scan
OCR_SCALE = 3                # render at ~216 dpi


@dataclass
class DocText:
    file: str
    sha256: str
    method: str                       # "digital_pdf" | "ocr" | "unavailable"
    text: str = ""
    confidence: float = 0.0
    warnings: list[str] = field(default_factory=list)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tesseract() -> bool:
    try:
        import pytesseract
    except ImportError:
        return False
    cmd = os.getenv("SMARTINVOICE_TESSERACT_CMD", "")
    if not cmd:
        win = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")
        cmd = str(win) if win.exists() else ""
    if cmd:
        pytesseract.pytesseract.tesseract_cmd = cmd
        return Path(cmd).exists()
    return shutil.which("tesseract") is not None


def _ocr(path: Path) -> tuple[str, float]:
    import pypdfium2 as pdfium
    import pytesseract
    from PIL import ImageOps

    pages, confs = [], []
    doc = pdfium.PdfDocument(str(path))
    try:
        for i in range(len(doc)):
            img = doc[i].render(scale=OCR_SCALE).to_pil().convert("L")
            img = ImageOps.autocontrast(img, cutoff=1)
            data = pytesseract.image_to_data(img, config="--psm 3", output_type=pytesseract.Output.DICT)
            lines: dict[tuple, list[str]] = {}
            for j, word in enumerate(data["text"]):
                if not word.strip():
                    continue
                key = (data["block_num"][j], data["par_num"][j], data["line_num"][j])
                lines.setdefault(key, []).append(word)
                c = float(data["conf"][j])
                if c >= 0:
                    confs.append(c)
            pages.append("\n".join(" ".join(w) for w in lines.values()))
    finally:
        doc.close()
    conf = (sum(confs) / len(confs) / 100.0) if confs else 0.0
    return "\n".join(pages), round(conf, 3)


def read_pdf(path: str | Path) -> DocText:
    path = Path(path)
    digest = sha256_file(path)
    with pdfplumber.open(path) as pdf:
        text = "\n".join(page.extract_text() or "" for page in pdf.pages)
    if len(text.strip()) >= MIN_TEXT_CHARS:
        return DocText(path.name, digest, "digital_pdf", text, 0.99)
    if not _tesseract():
        return DocText(path.name, digest, "unavailable", text, 0.0,
                       ["Scanned PDF but the OCR engine (Tesseract) is not installed"])
    text, conf = _ocr(path)
    warnings = [] if conf >= 0.6 else [f"Low OCR confidence ({conf:.2f})"]
    return DocText(path.name, digest, "ocr", text, conf, warnings)
