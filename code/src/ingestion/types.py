"""Intermediate (pre-extraction) document representation shared by readers, OCR and extractors."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


class IngestionError(Exception):
    """A document cannot be ingested. `code` is stable and machine readable."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Word:
    text: str
    box: tuple[float, float, float, float]  # x0, y0, x1, y1 in the page's own units
    conf: float                              # 0..1


@dataclass(frozen=True)
class Line:
    text: str
    page: int
    index: int
    confidence: float
    box: Optional[tuple[float, float, float, float]] = None  # normalised 0..1 (x0, y0, x1, y1)
    spans: tuple = ()                                         # (start, end, confidence) per word

    def selected(self, start: int, end: int) -> "Line":
        """The same line with confidence limited to the words overlapping text[start:end]."""
        scores = [c for a, b, c in self.spans if a < end and start < b]
        if not scores:
            return self
        return Line(self.text, self.page, self.index, round(sum(scores) / len(scores), 3), self.box, self.spans)


@dataclass
class PageResult:
    number: int
    method: str                      # "pdf_text" | "ocr" | "ocr_unavailable"
    lines: list[Line]
    confidence: float
    width: float = 0.0
    height: float = 0.0
    rotation: int = 0                # degrees applied to read the page upright
    variant: str = "native"          # preprocessing variant that won
    warnings: list[str] = field(default_factory=list)


@dataclass
class RawDocument:
    sha256: str
    size: int
    kind: str                        # pdf | png | jpeg | tiff | webp | bmp | gif
    pages: list[PageResult] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    hidden_text: list[str] = field(default_factory=list)   # excerpts of text a human reader cannot see
    ocr_backend: Optional[str] = None
    elapsed_ms: int = 0

    @property
    def lines(self) -> list[Line]:
        return [line for page in self.pages for line in page.lines]

    @property
    def text(self) -> str:
        return "\n".join(line.text for line in self.lines)

    @property
    def method(self) -> str:
        return "digital_pdf" if self.pages and all(p.method == "pdf_text" for p in self.pages) else "ocr"

    @property
    def confidence(self) -> float:
        scores = [p.confidence for p in self.pages if p.lines]
        return round(min(scores), 3) if scores else 0.0
