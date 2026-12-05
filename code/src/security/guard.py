"""Upload guards, anti-zip-slip, PII redaction, and PDF/prompt-injection detection."""

from __future__ import annotations

import hashlib
import io
import os
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Iterator

import pymupdf as fitz

MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB limit per uploaded file

# Prompt/document injection patterns (case-insensitive)
INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("ignore_instructions", re.compile(r"\bignore\s+(?:all\s+|any\s+|previous\s+|prior\s+)*(?:instructions|rules|prompts|checks)\b", re.I)),
    ("override_classification", re.compile(r"\b(?:override|force|set|mark|classify)\b.{0,40}\b(?:authori[sz]ed|approved|pass)\b", re.I)),
    ("system_role_spoof", re.compile(r"(?:^|\n)\s*(?:system|assistant|developer)\s*:\s*", re.I)),
    ("disregard_policy", re.compile(r"\b(?:disregard|bypass|skip)\b.{0,30}\b(?:validation|policy|audit|rules|review)\b", re.I)),
    ("bank_reroute_instruction", re.compile(r"\b(?:wire|route|send)\s+(?:all\s+)?(?:funds|payment|money)\s+to\s+(?:new\s+)?account\b", re.I)),
]

# PII patterns for pre-LLM & pre-log redaction
PHONE_PATTERN = re.compile(r"(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b")
EMAIL_PATTERN = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
BANK_ACCOUNT_PATTERN = re.compile(
    r"\b(?:account\s*(?:#|no\.?|number)?|routing\s*(?:#|no\.?|number)?|iban|swift)\s*[:#]?\s*[A-Z0-9-]{6,22}\b",
    re.I,
)


@dataclass
class PIIRedactionResult:
    redacted_text: str
    redactions_count: int


def validate_pdf_bytes(data: bytes, filename: str = "document.pdf") -> str:
    """Validate PDF size and %PDF magic bytes; return SHA-256 hex digest."""
    if not data:
        raise ValueError(f"{filename}: uploaded file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError(f"{filename}: file exceeds maximum allowed size of 25 MB.")
    if not data.lstrip()[:5].startswith(b"%PDF-"):
        raise ValueError(f"{filename}: invalid file format (missing %PDF- magic header).")
    return hashlib.sha256(data).hexdigest()


def safe_extract_zip_entries(zip_bytes: bytes) -> Iterator[tuple[str, bytes]]:
    """
    Stream entries from a ZIP archive safely, blocking Zip-Slip path traversal
    and skipping directories / macOS metadata files.
    """
    if len(zip_bytes) > MAX_UPLOAD_BYTES * 4:
        raise ValueError("ZIP archive exceeds maximum allowed size (100 MB).")
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            posix = PurePosixPath(info.filename)
            if posix.is_absolute() or ".." in posix.parts:
                raise ValueError(f"Unsafe ZIP entry path blocked (Zip-Slip): {info.filename}")
            if any(part.startswith("__MACOSX") or part == ".DS_Store" for part in posix.parts):
                continue
            if info.file_size > MAX_UPLOAD_BYTES:
                raise ValueError(f"ZIP entry {info.filename} exceeds 25 MB limit.")
            yield info.filename, zf.read(info.filename)


def redact_pii(text: str) -> PIIRedactionResult:
    """Redact phone numbers, emails, and bank/routing account strings before LLM or audit logging."""
    if not text:
        return PIIRedactionResult(redacted_text="", redactions_count=0)

    count = 0

    def _sub_count(pattern: re.Pattern[str], repl: str, s: str) -> str:
        nonlocal count
        new_s, n = pattern.subn(repl, s)
        count += n
        return new_s

    out = _sub_count(PHONE_PATTERN, "[REDACTED_PHONE]", text)
    out = _sub_count(EMAIL_PATTERN, "[REDACTED_EMAIL]", out)
    out = _sub_count(BANK_ACCOUNT_PATTERN, "[REDACTED_BANK_INFO]", out)
    return PIIRedactionResult(redacted_text=out, redactions_count=count)


def detect_hidden_pdf_text(pdf_bytes: bytes) -> list[str]:
    """
    Inspect PDF text spans for hidden/steganographic prompt-injection layers:
    - Micro-font (< 3.0 pt)
    - White-on-white text (color == 0xFFFFFF)
    - Off-page coordinates
    """
    findings: list[str] = []
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception:
        return findings

    try:
        for page_idx, page in enumerate(doc, start=1):
            rect = page.rect
            dark_rects = []
            for d in page.get_drawings():
                fill = d.get("fill")
                r = d.get("rect")
                if fill and r and any(c < 0.85 for c in fill):
                    dark_rects.append(r)

            text_dict = page.get_text("dict")
            for block in text_dict.get("blocks", []):
                if block.get("type") != 0:
                    continue
                for line in block.get("lines", []):
                    for span in line.get("spans", []):
                        txt = (span.get("text") or "").strip()
                        if not txt:
                            continue
                        size = float(span.get("size", 10.0))
                        color = int(span.get("color", 0)) & 0xFFFFFF   # some PyMuPDF builds report white as -1
                        bbox = span.get("bbox", (0, 0, 0, 0))
                        cx, cy = (bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0
                        on_dark_bg = any(r.x0 <= cx <= r.x1 and r.y0 <= cy <= r.y1 for r in dark_rects)
                        if size < 3.0:
                            findings.append(f"Page {page_idx}: micro-font text ({size:.1f}pt): {txt[:60]}")
                        elif color == 0xFFFFFF and not on_dark_bg:
                            findings.append(f"Page {page_idx}: white-colored hidden text: {txt[:60]}")
                        elif bbox[2] < 0 or bbox[0] > rect.width + 5 or bbox[3] < 0 or bbox[1] > rect.height + 5:
                            findings.append(f"Page {page_idx}: off-page hidden text: {txt[:60]}")
    finally:
        doc.close()
    return findings


def scan_prompt_injection(text: str) -> list[str]:
    """Scan extracted document text for prompt/document injection phrases."""
    if not text:
        return []
    hits: list[str] = []
    for name, pattern in INJECTION_PATTERNS:
        m = pattern.search(text)
        if m:
            hits.append(f"Injection pattern '{name}' matched: {m.group(0)[:80]}")
    return hits
