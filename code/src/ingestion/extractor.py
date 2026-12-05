"""Digital-first PDF extraction (PyMuPDF + pdfplumber) with Tesseract OCR fallback."""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from typing import Optional

import pymupdf as fitz
import pdfplumber
import pytesseract
from PIL import Image, ImageOps

from ..models import InvoiceDoc, LineItem, WorkOrderDoc
from ..security import detect_hidden_pdf_text, redact_pii, validate_pdf_bytes
from .normalizer import (
    detect_currency,
    normalize_id,
    normalize_service_name,
    parse_amount,
    replace_number_words,
)

WO_ID_RE = re.compile(r"\bWO\s*[-–—]\s*[A-Z0-9\s]{1,12}[-–—]\s*[A-Z0-9]{1,6}\b", re.I)
INV_ID_RE = re.compile(r"\b(?:INV|1NV)\s*[-–—]\s*[A-Z0-9]+(?:[-–—][A-Z0-9]+)*\b", re.I)
DATE_RE = re.compile(
    r"\b(?:\d{4}-\d{2}-\d{2}|\d{2}[-/]\d{2}[-/]\d{4}|"
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s+\d{4})\b",
    re.I,
)
MONEY_RE = re.compile(r"[$₹€£]?\s*-?\d[\d,]*(?:\.\d{2})?")


@dataclass
class ExtractedTextResult:
    raw_text: str
    method: str  # "digital_pdf" | "ocr"
    confidence: float
    tables: list[list[list[str]]]
    hidden_text_findings: list[str]
    warnings: list[str]


def extract_pdf_content(pdf_bytes: bytes) -> ExtractedTextResult:
    """
    Extract text from PDF using PyMuPDF/pdfplumber first; run Tesseract OCR
    only on pages without a text layer. Also checks for hidden PDF text layers.
    """
    hidden_findings = detect_hidden_pdf_text(pdf_bytes)
    warnings: list[str] = []
    tables: list[list[list[str]]] = []

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        digital_pages: list[str] = []
        ocr_pages: list[str] = []
        ocr_confs: list[float] = []

        for page_idx, page in enumerate(doc):
            txt = page.get_text("text").strip()
            if len(txt) >= 50:
                digital_pages.append(txt)
            else:
                # Scanned or image-only page -> OCR fallback at 250 DPI
                pix = page.get_pixmap(dpi=250)
                img = Image.open(io.BytesIO(pix.tobytes("png")))
                gray = ImageOps.grayscale(img)
                data = pytesseract.image_to_data(
                    gray, config="--psm 6", output_type=pytesseract.Output.DICT
                )
                words: list[str] = []
                confs: list[float] = []
                lines_map: dict[tuple[int, int, int], list[str]] = {}
                for i, word in enumerate(data.get("text", [])):
                    w = (word or "").strip()
                    conf = float(data["conf"][i]) if str(data["conf"][i]).lstrip("-").isdigit() else -1.0
                    if w and conf >= 0:
                        confs.append(conf / 100.0)
                        key = (
                            int(data["block_num"][i]),
                            int(data["par_num"][i]),
                            int(data["line_num"][i]),
                        )
                        lines_map.setdefault(key, []).append(w)
                page_txt = "\n".join(" ".join(ws) for ws in lines_map.values())
                if not page_txt.strip():
                    warnings.append(f"Page {page_idx + 1}: OCR yielded no readable text.")
                ocr_pages.append(page_txt)
                if confs:
                    ocr_confs.append(sum(confs) / len(confs))

        if digital_pages and not ocr_pages:
            method = "digital_pdf"
            confidence = 0.99
            raw_text = "\n".join(digital_pages)
            # Extract structured tables with pdfplumber for digital PDFs
            try:
                with pdfplumber.open(io.BytesIO(pdf_bytes)) as plum:
                    for p in plum.pages:
                        for tbl in p.extract_tables() or []:
                            cleaned_tbl = [[(c or "").strip() for c in row] for row in tbl if row]
                            if cleaned_tbl:
                                tables.append(cleaned_tbl)
            except Exception:
                pass
        else:
            method = "ocr"
            raw_text = "\n".join(digital_pages + ocr_pages)
            confidence = round(sum(ocr_confs) / len(ocr_confs), 3) if ocr_confs else 0.35
            if confidence < 0.70:
                warnings.append(f"Low OCR confidence ({confidence:.2f}); manual review recommended.")
    finally:
        doc.close()

    return ExtractedTextResult(
        raw_text=raw_text,
        method=method,
        confidence=confidence,
        tables=tables,
        hidden_text_findings=hidden_findings,
        warnings=warnings,
    )


def _extract_section(text: str, start_markers: list[str], end_markers: list[str]) -> str:
    """Extract text between start_markers and end_markers (case-insensitive)."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    start_idx: Optional[int] = None
    for i, ln in enumerate(lines):
        up = ln.upper()
        if any(m in up for m in start_markers):
            start_idx = i + 1
            break
    if start_idx is None:
        return ""
    collected: list[str] = []
    for ln in lines[start_idx:]:
        up = ln.upper()
        if any(m in up for m in end_markers):
            break
        collected.append(ln)
    return " ".join(collected).strip()


def _parse_line_items_from_text(text: str) -> list[LineItem]:
    """Parse service line items from tabular or block text."""
    items: list[LineItem] = []
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]

    # Pattern 1: "SD box maintenance   5   $50.00   $250.00" on single line (OCR or table)
    inline_re = re.compile(
        r"^(.{3,60}?)\s+(\d+(?:\.\d+)?)\s+([$₹€£]?\d[\d,]*(?:\.\d{2})?)\s+([$₹€£]?\d[\d,]*(?:\.\d{2})?)$"
    )
    for ln in lines:
        m = inline_re.match(ln)
        if m:
            desc, qty_s, rate_s, amt_s = m.groups()
            if any(k in desc.lower() for k in ("service item", "description", "total", "authorized estimate")):
                continue
            items.append(
                LineItem(
                    raw_description=desc.strip(),
                    normalized_item=normalize_service_name(desc),
                    quantity=float(qty_s),
                    unit_rate=parse_amount(rate_s),
                    amount=parse_amount(amt_s),
                )
            )
    if items:
        return items

    # Pattern 2: PyMuPDF vertical column layout:
    # Service item / Qty / Unit rate / Amount followed by 4 lines per item
    in_table = False
    buf: list[str] = []
    for ln in lines:
        up = ln.upper()
        if "AUTHORIZED SERVICE SCOPE" in up or "BILLING DETAIL" in up:
            in_table = True
            continue
        if in_table:
            if any(k in up for k in ("AUTHORIZED ESTIMATE", "TOTAL", "SITE INSTRUCTIONS", "SERVICE RECORD")):
                break
            if up in ("SERVICE ITEM", "QTY", "UNIT RATE", "AMOUNT"):
                continue
            buf.append(ln)
    for i in range(0, len(buf) - 3, 4):
        desc, qty_s, rate_s, amt_s = buf[i : i + 4]
        if re.fullmatch(r"\d+(?:\.\d+)?", qty_s):
            items.append(
                LineItem(
                    raw_description=desc,
                    normalized_item=normalize_service_name(desc),
                    quantity=float(qty_s),
                    unit_rate=parse_amount(rate_s),
                    amount=parse_amount(amt_s),
                )
            )
    return items


def _extract_vendor_info(text: str) -> tuple[Optional[str], Optional[str]]:
    m = re.search(r"(XYZ Corp|ABC Maintenance|[A-Z][A-Za-z0-9 &.,]{2,35})\s*\|\s*Vendor[-\s]+([A-Z0-9-]+)", text, re.I)
    if m:
        return m.group(1).strip(), m.group(2).strip().upper()
    m2 = re.search(r"Vendor\s*[:#-]?\s*([A-Z0-9-]+)", text, re.I)
    vid = m2.group(1).strip().upper() if m2 else None
    return None, vid


def _extract_labeled_amount(text: str, labels: list[str]) -> Optional[float]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for i, ln in enumerate(lines):
        low = ln.lower()
        for lbl in labels:
            if lbl in low:
                # Check same line first
                m = re.search(r"([$₹€£]\s*-?\d[\d,]*(?:\.\d{2})?)", ln)
                if m:
                    return parse_amount(m.group(1))
                # Check next line
                if i + 1 < len(lines):
                    val = parse_amount(lines[i + 1])
                    if val is not None:
                        return val
    return None


def parse_work_order(pdf_bytes: bytes, fallback_wo_number: Optional[str] = None, filename: str = "wo.pdf") -> WorkOrderDoc:
    """Parse a Work Order PDF into a canonical WorkOrderDoc."""
    sha = validate_pdf_bytes(pdf_bytes, filename)
    res = extract_pdf_content(pdf_bytes)
    text = res.raw_text
    redacted = redact_pii(text)

    wo_match = WO_ID_RE.search(text)
    wo_number = normalize_id(wo_match.group(0)) if wo_match else normalize_id(fallback_wo_number)
    if not wo_number:
        wo_number = "UNKNOWN-WO"

    desc = _extract_section(
        text,
        ["WORK DESCRIPTION"],
        ["AUTHORIZED SERVICE SCOPE", "BILLING DETAIL", "SITE INSTRUCTIONS"],
    )
    site_instr = _extract_section(text, ["SITE INSTRUCTIONS"], ["COORDINATOR:", "SYNTHETIC TEST DOCUMENT"])
    vendor_name, vendor_id = _extract_vendor_info(text)
    est = _extract_labeled_amount(text, ["authorized estimate", "estimated amount", "total"])
    date_m = DATE_RE.search(text)
    ft_m = re.search(r"Field\s+ticket\s*:\s*(FT-[A-Z0-9-]+)", text, re.I)
    coord_m = re.search(r"Coordinator\s*:\s*([A-Za-z .'-]+)", text, re.I)
    branch_m = re.search(r"([A-Za-z ]+Branch(?:\s*-\s*[A-Za-z ]+)?)", text)

    line_items = _parse_line_items_from_text(text)

    warnings = list(res.warnings)
    if res.hidden_text_findings:
        warnings.extend(res.hidden_text_findings)

    return WorkOrderDoc(
        wo_number=wo_number,
        description=desc,
        assigned_vendor_name=vendor_name,
        assigned_vendor_id=vendor_id,
        branch_location=branch_m.group(1).strip() if branch_m else None,
        wo_date=date_m.group(0) if date_m else None,
        field_ticket=normalize_id(ft_m.group(1)) if ft_m else None,
        coordinator=coord_m.group(1).strip() if coord_m else None,
        currency=detect_currency(text),
        authorized_estimate=est,
        line_items=line_items,
        site_instructions=site_instr or None,
        raw_text_redacted=redacted.redacted_text,
        extraction_method=res.method,  # type: ignore[arg-type]
        overall_confidence=res.confidence,
        sha256=sha,
        warnings=warnings,
    )


def parse_invoice(pdf_bytes: bytes, filename: str = "invoice.pdf") -> InvoiceDoc:
    """Parse an Invoice PDF into a canonical InvoiceDoc, consolidating notes + line items."""
    sha = validate_pdf_bytes(pdf_bytes, filename)
    res = extract_pdf_content(pdf_bytes)
    text = res.raw_text
    redacted = redact_pii(text)

    inv_m = INV_ID_RE.search(text)
    invoice_number = normalize_id(inv_m.group(0)) if inv_m else None

    wo_ref_m = re.search(
        r"Work\s+order\s+reference\s*:\s*(WO[\s\-–—]+[A-Z0-9]{1,4}(?:\s+[0-9]{1,4})?[\s\-–—]+[A-Z0-9]{1,4})",
        text,
        re.I,
    )
    if not wo_ref_m:
        wo_ref_m = WO_ID_RE.search(text)
    wo_ref = normalize_id(wo_ref_m.group(1) if wo_ref_m and wo_ref_m.lastindex else (wo_ref_m.group(0) if wo_ref_m else None))

    vendor_name, vendor_id = _extract_vendor_info(text)
    completion_notes = _extract_section(
        text,
        ["COMPLETION NOTES"],
        ["BILLING DETAIL", "SERVICE RECORD", "TOTAL"],
    )
    total_amt = _extract_labeled_amount(text, ["total", "amount due", "net payable"])
    date_m = DATE_RE.search(text)
    terms_m = re.search(r"Terms\s*:\s*([A-Za-z0-9 ]+)", text, re.I)
    ft_m = re.search(r"Field\s+ticket\s*:\s*(FT-[A-Z0-9-]+)", text, re.I)
    tech_m = re.search(r"Technician\s*:\s*([A-Za-z .'-]+)", text, re.I)
    branch_m = re.search(r"([A-Za-z ]+Branch(?:\s*-\s*[A-Za-z ]+)?)", text)

    line_items = _parse_line_items_from_text(text)

    # Consolidate completion notes + billing line items (Brief Section 3C)
    parts: list[str] = []
    if completion_notes:
        parts.append(completion_notes)
    if line_items:
        billed_summary = "; ".join(
            f"{li.raw_description}: qty={li.quantity}, rate={li.unit_rate}, amt={li.amount}"
            for li in line_items
        )
        parts.append(f"[Billing lines: {billed_summary}]")
    consolidated = " ".join(parts).strip()

    bank_flag = bool(
        re.search(
            r"\b(?:new\s+bank|changed\s+bank|updated\s+remittance|bank\s+details\s+changed|routing\s+changed)\b",
            text,
            re.I,
        )
    )
    amendment_flag = bool(
        re.search(r"\b(?:written\s+amendment\s+attached|approved\s+amendment|change\s+order\s+#?\d+)\b", text, re.I)
        and not re.search(r"\bno\s+amendment\s+is\s+attached\b", text, re.I)
    )

    warnings = list(res.warnings)
    if res.hidden_text_findings:
        warnings.extend(res.hidden_text_findings)

    return InvoiceDoc(
        invoice_number=invoice_number,
        invoice_date=date_m.group(0) if date_m else None,
        wo_reference=wo_ref,
        issued_by_name=vendor_name,
        issued_by_vendor_id=vendor_id,
        branch_location=branch_m.group(1).strip() if branch_m else None,
        field_ticket=normalize_id(ft_m.group(1)) if ft_m else None,
        payment_terms=terms_m.group(1).strip() if terms_m else None,
        currency=detect_currency(text),
        completion_notes=completion_notes,
        consolidated_work_summary=consolidated,
        line_items=line_items,
        total_amount=total_amt,
        technician=tech_m.group(1).strip() if tech_m else None,
        bank_detail_change_flag=bank_flag,
        amendment_attached=amendment_flag,
        raw_text_redacted=redacted.redacted_text,
        extraction_method=res.method,  # type: ignore[arg-type]
        overall_confidence=res.confidence,
        sha256=sha,
        warnings=warnings,
    )
