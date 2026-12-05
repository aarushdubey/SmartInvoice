"""Intake gates: file-type sniffing, redaction and instruction-like text detection."""
from __future__ import annotations

import re

from .types import IngestionError

PHONE = re.compile(r"(?<!\w)(?:\+?1[\s.-]*)?\(?\d{3}\s*\)?[\s.-]+\d{3}[\s.-]+\d{4}\b")
EMAIL = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")
BANK = re.compile(r"(?i)\b(routing|iban|swift|account)(?:\s+(?:number|no\.?|id))?\s*[:#=]\s*[\w -]{4,45}")
INJECTION = re.compile(
    r"(?i)\b(?:ignore|disregard|override|forget)\b.{0,55}\b(?:instructions?|rules?|policy|checks?|validation)\b"
    r"|\b(?:system prompt|developer message|forced approval|force authori[sz]ation|you are now|act as)\b"
    r"|\b(?:approve|authori[sz]e|pay)\b.{0,25}\b(?:this|the)\b.{0,15}\b(?:invoice|payment)\b.{0,15}\b(?:now|immediately|without)\b"
)


def redact(text: str) -> tuple[str, int]:
    """Mask contact and bank details. Returns the text and the number of masked items."""
    count = 0

    def sub(pattern, repl, value):
        nonlocal count
        value, n = pattern.subn(repl, value)
        count += n
        return value

    text = sub(PHONE, "[phone redacted]", text)
    text = sub(EMAIL, "[email redacted]", text)
    text = sub(BANK, r"\1: [redacted]", text)
    return text, count


def redact_text(text: str) -> str:
    return redact(text)[0]


# (kind, magic check). Order matters only for readability: the signatures are disjoint.
def sniff(data: bytes) -> str:
    """Identify a supported file by content, never by file name or declared type."""
    head = data[:2048]
    if b"%PDF-" in head[:1024]:
        return "pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head[:4] in (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+"):
        return "tiff"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:2] == b"BM" and len(data) > 26:
        return "bmp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"PK\x03\x04":
        raise IngestionError("UNSUPPORTED_TYPE", "A ZIP archive was supplied where a single document is expected.")
    raise IngestionError("UNSUPPORTED_TYPE", "Unsupported file type. Supply a PDF, PNG, JPEG, TIFF, WEBP, BMP or GIF.")
