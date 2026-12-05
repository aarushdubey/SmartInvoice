"""Local PDF extraction and English OCR with auditable source locations."""
from dataclasses import dataclass, replace
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
from threading import Lock

from PIL import Image, ImageOps
from pypdf import PdfReader
from pypdf.errors import PdfReadError
import pypdfium2 as pdfium
from tesserocr import OEM, PSM, RIL, PyTessBaseAPI, iterate_level

ROOT = Path(__file__).resolve().parents[3]
TESSDATA = ROOT / "code/vendor/tessdata"
MAX_BYTES = 12 * 1024 * 1024
MAX_PIXELS = 20_000_000
PDF_RENDER_LOCK = Lock()
Image.MAX_IMAGE_PIXELS = MAX_PIXELS

CONTACT = re.compile(r"(?<!\w)(?:\+1[\s.-]*)?\(?\d{3}\s*\)?[\s.-]+\d{3}[\s.-]+\d{4}\b")
EMAIL = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")
BANK = re.compile(r"(?i)\b(routing|iban|swift|account)(?:\s+(?:number|no\.?|id))?\s*[:#=]\s*[\w -]{4,45}")
INJECTION = re.compile(
    r"(?i)\b(?:ignore|disregard|override)\b.{0,55}\b(?:instructions?|rules?|policy|checks?)\b"
    r"|\b(?:system prompt|developer message|forced approval|force authori[sz]ation)\b"
)


def redact(text):
    text = CONTACT.sub("[phone redacted]", text)
    text = EMAIL.sub("[email redacted]", text)
    return BANK.sub(r"\1: [redacted]", text)


@dataclass(frozen=True)
class Line:
    text: str
    page: int
    line: int
    confidence: float
    box: tuple | None = None
    tokens: tuple = ()

    def selected(self, start, end):
        words = [score for left, right, score in self.tokens if left < end and start < right]
        if not words:
            return self
        return replace(self, confidence=round(sum(words) / len(words), 3))

    def evidence(self):
        return {"page": self.page, "line": self.line, "confidence": self.confidence,
                "excerpt": redact(self.text)[:300], "box": self.box}


@dataclass
class Document:
    digest: str
    lines: list
    methods: list
    issue: str | None = None


def _ocr(image, page_number):
    gray = ImageOps.autocontrast(ImageOps.grayscale(image))
    # Estimate skew by maximizing the separation of horizontal text baselines.
    preview = gray.resize((480, round(gray.height * 480 / gray.width)))
    width, height = preview.size
    def baseline_score(angle):
        rotated = preview.rotate(angle, resample=Image.Resampling.BILINEAR, fillcolor=255)
        sample = rotated.crop((width // 8, height // 4, width * 7 // 8, height * 4 // 5))
        profile = sample.reduce((sample.width, 1)).get_flattened_data()
        return sum((b - a) ** 2 for a, b in zip(profile, profile[2:]))

    coarse = max(range(-7, 8), key=baseline_score)
    angle = max((coarse + step / 4 for step in range(-3, 4)), key=baseline_score)
    if abs(angle) >= 0.25:
        gray = gray.rotate(angle, resample=Image.Resampling.BICUBIC, fillcolor=255)
    if gray.width < 1400:
        gray = gray.resize((1600, round(gray.height * 1600 / gray.width)), Image.Resampling.LANCZOS)
    if gray.width > 2200:
        gray.thumbnail((2200, 3000), Image.Resampling.LANCZOS)
    with PyTessBaseAPI(path=str(TESSDATA), lang="eng", oem=OEM.LSTM_ONLY, psm=PSM.SINGLE_BLOCK) as api:
        api.SetImage(gray)
        api.Recognize()
        iterator = api.GetIterator()
        if iterator is None:
            return []
        words = []
        for token in iterate_level(iterator, RIL.WORD):
            value = (token.GetUTF8Text(RIL.WORD) or "").strip()
            box = token.BoundingBox(RIL.WORD)
            if value and box:
                words.append((box, value, token.Confidence(RIL.WORD)))
    return visual_lines(words, page_number, gray.width, gray.height)


def visual_lines(words, page_number, width, height):
    """Recombine OCR tokens by their visual baseline across table columns."""
    rows = []
    for box, value, confidence in sorted(words, key=lambda token: (token[0][1] + token[0][3]) / 2):
        center = (box[1] + box[3]) / 2
        word_height = box[3] - box[1]
        if rows and abs(center - rows[-1][0]) <= max(6, min(word_height, rows[-1][1]) * 0.72):
            rows[-1][2].append((box, value, confidence))
        else:
            rows.append((center, word_height, [(box, value, confidence)]))
    result = []
    for index, (_, _, tokens) in enumerate(rows, 1):
        tokens.sort(key=lambda token: token[0][0])
        boxes = [token[0] for token in tokens]
        text, spans = "", []
        for i, (bounds, word, score) in enumerate(tokens):
            if i:
                gap = bounds[0] - tokens[i - 1][0][2]
                text += "   " if gap > max(21, (bounds[3] - bounds[1]) * 1.55) else " "
            spans.append((len(text), len(text) + len(word), score / 100))
            text += word
        bounds = (
            min(b[0] for b in boxes) / width, min(b[1] for b in boxes) / height,
            max(b[2] for b in boxes) / width, max(b[3] for b in boxes) / height,
        )
        confidence = round(sum(t[2] for t in tokens) / len(tokens) / 100, 3)
        result.append(Line(text, page_number, index, confidence, tuple(round(x, 4) for x in bounds), tuple(spans)))
    return result


def read_document(data, handwriting_reader=None):
    digest = sha256(data).hexdigest()
    lines, methods = [], []
    if len(data) > MAX_BYTES:
        return Document(digest, lines, methods, "File exceeds the 12 MiB limit.")
    try:
        if data.startswith(b"%PDF-"):
            reader = PdfReader(BytesIO(data))
            if reader.is_encrypted or len(reader.pages) > 12:
                return Document(digest, lines, methods, "Encrypted PDFs and PDFs over 12 pages require review.")
            if handwriting_reader:
                return handwriting_reader(data, digest, len(reader.pages))
            for number, page in enumerate(reader.pages, 1):
                text = page.extract_text(extraction_mode="layout") or ""
                if len(re.sub(r"\s", "", text)) >= 70:
                    methods.append("PDF text layer")
                    lines.extend(Line(line.strip(), number, index, 1.0)
                                 for index, line in enumerate(text.splitlines(), 1) if line.strip())
                    continue
                # PDFium is not thread safe. OCR runs outside the render lock.
                with PDF_RENDER_LOCK, pdfium.PdfDocument(data) as raster:
                    with closing(raster[number - 1]) as sheet:
                        width, height = sheet.get_size()
                        scale = min(2.6, 2100 / max(width, height))
                        with closing(sheet.render(scale=scale)) as bitmap:
                            picture = bitmap.to_pil().copy()
                methods.append("Tesseract OCR")
                lines.extend(_ocr(picture, number))
        else:
            with Image.open(BytesIO(data), formats=["PNG", "JPEG", "TIFF", "WEBP"]) as picture:
                if picture.width * picture.height > MAX_PIXELS or getattr(picture, "n_frames", 1) != 1:
                    return Document(digest, lines, methods, "Image exceeds the pixel limit or has multiple frames.")
                if handwriting_reader:
                    picture.verify()
                    return handwriting_reader(data, digest, 1)
                methods.append("Tesseract OCR")
                lines.extend(_ocr(ImageOps.exif_transpose(picture), 1))
    except (PdfReadError, ValueError, OSError, RuntimeError, Image.DecompressionBombError):
        return Document(digest, lines, methods, "Document could not be read reliably. Upload a readable PDF or image.")
    return Document(digest, lines, methods, None if lines else "No readable text was found.")
